#!/usr/bin/env python3
"""clean_client_dbs.py — еженедельная чистка файловой шары БД клиентов.

Удаляет файлы старше N календарных месяцев (по умолчанию 3, как
PowerShell AddMonths(-3)) с маской расширений:
  .bak .zip .rar .7z .backup .mdf .ldf

Корень по умолчанию: \\\\aisql\\share\\БД клиентов

Безопасность:
  по умолчанию --dry-run (только подсчёт, ничего не удаляет);
  боевое удаление только с флагом --commit.

Отчёт: через notify.notify_all (B24 + Telegram, получатели по умолчанию),
сводка + топ-10 крупнейших удалённых. Логи и CSV-инвентарь — в logs/.

Оптимизация: один проход os.scandir стеком, stat один раз на файл.
Отказоустойчивость: пропуск недоступных каталогов, ретраи удаления,
идемпотентность (FileNotFound = OK), lock-файл, отчёт в finally.

Запуск:
  .venv\\Scripts\\python.exe clean_client_dbs.py --dry-run
  .venv\\Scripts\\python.exe clean_client_dbs.py --commit
  .venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""

from __future__ import annotations

import argparse
import calendar
import csv
import logging
import os
import sys
import time
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

from notify import notify_all, render_plain

BASE_DIR = Path(__file__).resolve().parent
LOG_DIR = BASE_DIR / "logs"
LOCK_FILE = LOG_DIR / "clean_client_dbs.lock"
STALE_LOCK_SEC = 7200

DEFAULT_ROOT = r"\\aisql\share\БД клиентов"
DEFAULT_MASK = frozenset({".bak", ".zip", ".rar", ".7z", ".backup", ".mdf", ".ldf"})
DEFAULT_RETENTION_MONTHS = 3
DELETE_RETRIES = 3
RETRY_BACKOFF_SEC = (1, 2, 4)
GB = 1024 ** 3
MB = 1024 ** 2

RU_MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня",
             "июля", "августа", "сентября", "октября", "ноября", "декабря")


def plural_months(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} месяц"
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return f"{n} месяца"
    return f"{n} месяцев"


def rule_text(cutoff: datetime, retention_months: int) -> str:
    return (f"Удаляем файлы старше {plural_months(retention_months)} "
            f"(созданные до {cutoff.day} "
            f"{RU_MONTHS[cutoff.month - 1]} {cutoff.year})")


def add_months(moment: datetime, months: int) -> datetime:
    """Календарный сдвиг на N месяцев назад (аналог AddMonths(-N))."""
    total = moment.year * 12 + (moment.month - 1) + months
    year, month = divmod(total, 12)
    month += 1
    day = min(moment.day, calendar.monthrange(year, month)[1])
    return moment.replace(year=year, month=month, day=day)


def setup_logger(run_id: str) -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    # консоль Windows часто cp1251 — не падаем на эмодзи/кириллице
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass
    logger = logging.getLogger("clean_client_dbs")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s",
                            datefmt="%Y-%m-%d %H:%M:%S")
    fh = RotatingFileHandler(LOG_DIR / f"clean_client_dbs_{run_id}.log",
                             maxBytes=5 * MB, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(fmt)
    logger.addHandler(ch)
    return logger


def acquire_lock() -> bool:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    if LOCK_FILE.exists():
        age = time.time() - LOCK_FILE.stat().st_mtime
        if age < STALE_LOCK_SEC:
            return False
        LOCK_FILE.unlink(missing_ok=True)
    try:
        fd = os.open(LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    os.write(fd, str(time.time()).encode("ascii"))
    os.close(fd)
    return True


def release_lock() -> None:
    LOCK_FILE.unlink(missing_ok=True)


def scan_candidates(root: Path, cutoff_ts: float, mask: frozenset,
                    logger: logging.Logger) -> tuple[list[tuple[str, int, float]], int]:
    """Один проход по дереву стеком: кандидаты на удаление + число пропущенных
    каталогов. Недоступные каталоги/файлы не роняют прогон."""
    candidates: list[tuple[str, int, float]] = []
    skipped_dirs = 0
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                batch = list(entries)
        except OSError as e:
            skipped_dirs += 1
            logger.warning("skip dir %s: %s", current, e)
            continue
        for entry in batch:
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False):
                    try:
                        stat = entry.stat(follow_symlinks=False)
                    except OSError as e:
                        logger.warning("skip file stat %s: %s", entry.path, e)
                        continue
                    ext = os.path.splitext(entry.name)[1]
                    if is_candidate(ext, stat.st_mtime, cutoff_ts, mask):
                        candidates.append(
                            (entry.path, stat.st_size, stat.st_mtime))
            except OSError as e:
                logger.warning("skip entry %s: %s", entry.path, e)
                continue
    return candidates, skipped_dirs


def is_candidate(ext: str, mtime: float, cutoff_ts: float, mask: frozenset) -> bool:
    return ext.lower() in mask and mtime < cutoff_ts


def delete_with_retry(path: str, logger: logging.Logger) -> tuple[bool, str]:
    """Удаление с ретраями; отсутствующий файл = уже удалён = OK."""
    last_err = ""
    for attempt in range(DELETE_RETRIES):
        try:
            os.remove(path)
            return True, ""
        except FileNotFoundError:
            return True, "already-gone"
        except OSError as e:
            last_err = str(e)
            logger.warning("delete retry %d/%d %s: %s",
                           attempt + 1, DELETE_RETRIES, path, e)
            if attempt < DELETE_RETRIES - 1:
                time.sleep(RETRY_BACKOFF_SEC[attempt]
                           if attempt < len(RETRY_BACKOFF_SEC) else 4)
    return False, last_err


def fmt_size(num_bytes: int) -> str:
    """Компактно: 312.4 ГБ / 88 ГБ (без хвостовых нулей)."""
    if num_bytes >= GB:
        value = f"{num_bytes / GB:.1f}"
    else:
        value = f"{num_bytes / MB:.1f}"
        return f"{value} МБ" if value != "0.0" else "<0.1 МБ"
    return f"{value.removesuffix('.0')} ГБ"


def fmt_duration(seconds: float) -> str:
    """12 с / 1 мин / 1 ч 5 мин."""
    total = int(round(seconds))
    if total < 60:
        return f"{total} с"
    minutes = total // 60
    if minutes < 60:
        return f"{minutes} мин"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} ч {minutes} мин" if minutes else f"{hours} ч"


def short_name(path: str) -> str:
    """Базовое имя для отчёта; для UNC-корня name пуст — тогда полный путь."""
    name = Path(path).name
    return name if name else path


def client_of(path: str, root: str) -> str:
    """Имя клиента = первый каталог под корнем шары; '' если путь вне корня."""
    try:
        first = os.path.relpath(path, root).split(os.sep)[0]
    except ValueError:
        return ""
    return "" if first in ("..", ".") else first


def sized_entry(size: int, path: str, root: str) -> str:
    """Строка топа: размер · клиент · файл (жирный — размер и клиент)."""
    client = client_of(path, root)
    if client:
        return f" **{fmt_size(size)}** · **{client}** · {short_name(path)}"
    return f" **{fmt_size(size)}** · {short_name(path)}"


def plural_files(count: int) -> str:
    if count % 10 == 1 and count % 100 != 11:
        return f"{count} файл"
    if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14):
        return f"{count} файла"
    return f"{count} файлов"


def plural_dirs(count: int) -> str:
    if count % 10 == 1 and count % 100 != 11:
        return f"{count} папка"
    if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14):
        return f"{count} папки"
    return f"{count} папок"


def plural_errors(count: int) -> str:
    if count % 10 == 1 and count % 100 != 11:
        return f"{count} ошибка"
    if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14):
        return f"{count} ошибки"
    return f"{count} ошибок"


MAX_REPORT = 3000


def build_report(*, dry_run: bool, cutoff: datetime, candidates: int,
                 deleted: int, deleted_bytes: int, failed: list,
                 skipped_dirs: int, top10: list, seconds: float,
                 root: str, removed_dirs: int = 0,
                 retention_months: int = 3) -> str:
    """Компактный отчёт: первая строка — весь смысл, детали ниже по мере надобности."""
    if dry_run:
        if candidates == 0 and not removed_dirs:
            head = "✅ БД клиентов · **чисто** · удалять нечего"
        else:
            head = (f"🔍 **DRY-RUN** · БД клиентов · было бы удалено "
                    f"**{plural_files(candidates)}** ({fmt_size(deleted_bytes)})")
            if removed_dirs:
                head += f" · **{plural_dirs(removed_dirs)}**"
    elif deleted == 0 and not failed and not removed_dirs:
        head = "✅ БД клиентов · **чисто** · 0 файлов · 0 папок"
    else:
        icon = "⚠️" if failed else "🧹"
        head = f"{icon} БД клиентов · удалено **{plural_files(deleted)}**"
        if deleted:
            head += f" (**{fmt_size(deleted_bytes)}**)"
        if removed_dirs:
            head += f" · **{plural_dirs(removed_dirs)}**"
        if failed:
            head += f" · **{plural_errors(len(failed))}**"
        head += f" · {fmt_duration(seconds)}"

    lines = [head]
    empty_run = (deleted == 0 and not failed and not removed_dirs
                 and (not dry_run or candidates == 0))
    if not empty_run:
        lines.append("")
        lines.append(f"{rule_text(cutoff, retention_months)}")
        lines.append("Маска: bak zip rar 7z backup mdf ldf")
    if skipped_dirs:
        lines.append(f"Пропущено недоступных каталогов: {skipped_dirs}")
    if top10:
        lines.append("")
        lines.append("**Топ:**")
        for size, path in top10[:5]:
            lines.append(sized_entry(size, path, root))
    if failed:
        lines.append("")
        lines.append("**Ошибки:**")
        for path, err in failed[:5]:
            client = client_of(path, root)
            label = (f"**{client}** · {short_name(path)}" if client
                     else short_name(path))
            lines.append(f" {label} — {err[:80]}")
        if len(failed) > 5:
            lines.append(f" … и ещё {len(failed) - 5}")
    text = "\n".join(lines)
    if len(text) > MAX_REPORT:
        text = text[:MAX_REPORT - 20].rstrip() + "\n… (обрезано)"
    return text


def delete_candidates(candidates: list[tuple[str, int, float]], *,
                      dry_run: bool, logger: logging.Logger,
                      csv_path: Path) -> tuple[int, int, list, list]:
    """Удаляет кандидатов от мелких к крупным, пишет CSV-инвентарь.

    Возвращает (удалено_шт, удалено_байт, ошибки, [(размер, путь)] удалённых).
    """
    deleted = 0
    deleted_bytes = 0
    failed: list[tuple[str, str]] = []
    removed: list[tuple[int, str]] = []
    with csv_path.open("w", newline="", encoding="utf-8") as csv_fh:
        writer = csv.writer(csv_fh)
        writer.writerow(["path", "size_bytes", "mtime", "status", "error"])
        for path, size, mtime in candidates:
            mtime_s = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d")
            if dry_run:
                writer.writerow([path, size, mtime_s, "dry-run", ""])
                continue
            ok, err = delete_with_retry(path, logger)
            if ok:
                deleted += 1
                deleted_bytes += size
                removed.append((size, path))
                writer.writerow([path, size, mtime_s, "deleted", err])
                logger.info("OK %s | %s", fmt_size(size), path)
            else:
                failed.append((path, err))
                writer.writerow([path, size, mtime_s, "fail", err])
                logger.error("FAIL %s: %s", path, err)
    return deleted, deleted_bytes, failed, removed


def remove_empty_dirs(root: Path, *, dry_run: bool,
                      logger: logging.Logger) -> tuple[list[str], list[tuple[str, str]]]:
    """Проход снизу вверх: удаляет пустые каталоги под root (сам root не трогаем).

    Пусто = нет вообще ничего (файлы, подкаталоги, скрытые/системные).
    Возвращает (удалённые_или_кандидаты, ошибки).
    """
    done: list[str] = []
    failed: list[tuple[str, str]] = []
    for current, subdirs, files in os.walk(root, topdown=False, followlinks=False):
        if Path(current) == root:
            continue
        try:
            if os.listdir(current):
                continue
        except FileNotFoundError:
            continue
        except OSError as e:
            logger.warning("skip listdir %s: %s", current, e)
            continue
        if dry_run:
            done.append(current)
            continue
        try:
            os.rmdir(current)
            done.append(current)
            logger.info("RMDIR %s", current)
        except FileNotFoundError:
            done.append(current)
        except OSError as e:
            # непустая (гонка) — тихо пропускаем, прочие ошибки — в отчёт
            if isinstance(e, (PermissionError,)) or "not empty" in str(e).lower() \
                    or getattr(e, "winerror", None) == 145:
                logger.warning("rmdir skip (непустая) %s", current)
            else:
                failed.append((current, str(e)))
                logger.error("RMDIR FAIL %s: %s", current, e)
    return done, failed


def main() -> int:
    ap = argparse.ArgumentParser(description="Чистка шары БД клиентов.")
    ap.add_argument("--root", default=DEFAULT_ROOT)
    ap.add_argument("--retention-months", type=int, default=DEFAULT_RETENTION_MONTHS)
    ap.add_argument("--commit", action="store_true",
                    help="боевое удаление (без флага — dry-run)")
    ap.add_argument("--no-notify", action="store_true",
                    help="не отправлять отчёт в B24/Telegram")
    ap.add_argument("--mask", default=",".join(sorted(DEFAULT_MASK)),
                    help="расширения через запятую")
    args = ap.parse_args()

    dry_run = not args.commit
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    logger = setup_logger(run_id)
    mask = frozenset(e.strip().lower() if e.strip().startswith(".")
                     else "." + e.strip().lower()
                     for e in args.mask.split(",") if e.strip())

    if not acquire_lock():
        logger.warning("пропуск: другой запуск уже работает")
        return 0

    now = datetime.now()
    cutoff = add_months(now, -args.retention_months)
    cutoff_ts = cutoff.timestamp()
    root = args.root
    logger.info("старт dry_run=%s root=%s cutoff=%s mask=%s",
                dry_run, root, cutoff.date(), sorted(mask))

    t0 = time.time()
    try:
        # --- скан (один проход) ---
        t_scan = time.time()
        candidates, skipped_dirs = scan_candidates(
            Path(root), cutoff_ts, mask, logger)
        logger.info("скан: %d кандидатов за %.0f с (пропущено каталогов: %d)",
                    len(candidates), time.time() - t_scan, skipped_dirs)

        # удаление от мелких к крупным — прогресс виден сразу
        candidates.sort(key=lambda c: c[1])
        csv_path = LOG_DIR / f"clean_client_dbs_{run_id}.csv"
        deleted, deleted_bytes, failed, removed_for_top = delete_candidates(
            candidates, dry_run=dry_run, logger=logger, csv_path=csv_path)

        # --- пустые папки (снизу вверх, корень не трогаем) ---
        t_dirs = time.time()
        dirs_done, dirs_failed = remove_empty_dirs(
            Path(root), dry_run=dry_run, logger=logger)
        logger.info("папки: %s=%d ошибок=%d за %.0f с",
                    "кандидатов" if dry_run else "удалено",
                    len(dirs_done), len(dirs_failed), time.time() - t_dirs)
        with csv_path.open("a", newline="", encoding="utf-8") as csv_fh:
            writer = csv.writer(csv_fh)
            for d in dirs_done:
                writer.writerow([d, 0, "",
                                 "rmdir-dry-run" if dry_run else "rmdir", ""])
            for d, err in dirs_failed:
                writer.writerow([d, 0, "", "rmdir-fail", err])
        failed.extend(dirs_failed)

        if dry_run:
            total_bytes = sum(c[1] for c in candidates)
            top10 = sorted(((s, p) for p, s, _ in candidates), reverse=True)
        else:
            total_bytes = deleted_bytes
            top10 = sorted(removed_for_top, reverse=True)
        report = build_report(
            dry_run=dry_run, cutoff=cutoff, candidates=len(candidates),
            deleted=len(candidates) if dry_run else deleted,
            deleted_bytes=total_bytes, failed=failed,
            skipped_dirs=skipped_dirs, top10=top10,
            seconds=time.time() - t0, root=root,
            removed_dirs=len(dirs_done),
            retention_months=args.retention_months)

        logger.info("итог: кандидатов=%d удалено=%d папок=%d ошибок=%d\n%s",
                    len(candidates), deleted if not dry_run else 0,
                    len(dirs_done),
                    len(failed) if not dry_run else 0,
                    render_plain(report))

        if not args.no_notify:
            try:
                for channel, status in notify_all("чистка БД", report).items():
                    logger.info("notify %s: %s", channel, status)
            except Exception as e:
                logger.error("notify failed: %s", e)
                print(f"notify failed: {e}", file=sys.stderr)

        if not dry_run and failed:
            return 1
        return 0
    finally:
        release_lock()


if __name__ == "__main__":
    sys.exit(main())

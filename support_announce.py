#!/usr/bin/env python3
"""support_announce.py — общая память объявленных серверов сканов поддержки.

`tg_support_alert.py` и `b24_support_alert.py` опрашивают разные чаты
(Telegram ts-support и B24 chat598), но алерты оба шлют в одни и те же каналы
(B24 chat123028 и Telegram-тема «алерты»). Один и тот же инцидент обычно
приходит в оба чата, поэтому без общей памяти он объявлялся бы дважды.

Файл `logs/support_announce.json` хранит открытые объявления:

    {"servers": {"p7ru1": {"since": "2026-10-19 20:54:49",
                           "source": "ts-support",
                           "message_id": "6160",
                           "channels": {"b24": "...", "telegram": "..."}}}}

`reserve()` под общим lock-файлом резервирует сервер и недостающие каналы,
`close()` закрывает объявление при восстановлении (и возвращает серверы,
которые реально были открыты — по ним решается, слать ли ✅). Закрытое
объявление не удаляется, а помечается меткой `closed`: второй скан, увидевший
то же восстановление позже, не пришлёт своё ✅. Новый инцидент по этому
серверу снова открывает запись.

Записи старше `announce.window_minutes` (по умолчанию 720, как у цепочки)
вычищаются при сохранении. Запись атомарная (temp + os.replace), так что
параллельный запуск обоих сканов не оставит полуфайл.

Модуль без сети и секретов, проверяется tests/test_support_announce.py.
"""

from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable, Iterator

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_FILE = BASE_DIR / "logs" / "support_announce.json"
CHANNELS = ("b24", "telegram")
FMT = "%Y-%m-%d %H:%M:%S"
LOCK_STALE_SEC = 120.0
LOCK_WAIT_SEC = 5.0


def load(path: str | Path | None = None) -> dict:
    """Прочитать память объявлений.

    Отсутствующий файл — пустая память (так и начинаем). Битый JSON — тоже
    пустая память: файл перезапишется при следующем объявлении. А вот
    недоступный по OSError файл (файл занят другим процессом, том не
    смонтирован) — исключение: молча счесть память пустой значило бы
    перезаписать чужие объявления и продублировать алерты.
    """
    target = Path(path) if path else DEFAULT_FILE
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"servers": {}}
    except OSError:
        raise
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {"servers": {}}
    if not isinstance(data, dict):
        return {"servers": {}}
    servers = data.get("servers")
    if not isinstance(servers, dict):
        servers = {}
    data["servers"] = {
        name: entry for name, entry in servers.items()
        if isinstance(name, str) and isinstance(entry, dict)
    }
    return data


def save(data: dict, path: str | Path | None = None) -> None:
    """Атомарная запись (temp + os.replace)."""
    target = Path(path) if path else DEFAULT_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, target)


def _lock_path(path: Path) -> Path:
    return path.with_suffix(".lock")


@contextmanager
def _locked(lock_path: Path) -> Iterator[None]:
    """Короткий эксклюзивный lock между процессами (O_EXCL-файл).

    Гонка за протухший lock: два процесса могут одновременно решить, что
    lock «завис», и снести его. Поэтому снимаем только тот файл, который
    увидели протухшим (тот же inode и mtime), а после создания проверяем,
    что по пути лежит именно наш файл.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + LOCK_WAIT_SEC
    token = f"{os.getpid()}-{time.time():.6f}"
    fd = None
    while fd is None:
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"{lock_path.name}: не удалось взять lock за "
                f"{LOCK_WAIT_SEC:.0f} с")
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                st = lock_path.stat()
            except OSError:
                st = None
            age = time.time() - st.st_mtime if st else 0.0
            if age > LOCK_STALE_SEC:
                # Снимаем только тот файл, который увидели протухшим:
                # иначе можно снести свежий lock другого процесса.
                try:
                    now_st = lock_path.stat()
                except OSError:
                    now_st = None
                if now_st is not None and st is not None \
                        and now_st.st_ino == st.st_ino \
                        and now_st.st_mtime == st.st_mtime:
                    try:
                        lock_path.unlink(missing_ok=True)
                    except OSError:
                        # Файл держит живой процесс — подождём, пока отпустит.
                        pass
                continue
            time.sleep(0.1)
            continue
        # Проверяем, что по пути лежит наш файл: другой процесс мог снести
        # наш lock как протухший.
        try:
            own = os.fstat(fd).st_ino == lock_path.stat().st_ino
        except OSError:
            own = False
        if not own:
            os.close(fd)
            fd = None
            continue
        break
    try:
        os.write(fd, token.encode("ascii"))
        os.close(fd)
        yield
    finally:
        # Снимаем lock, только если он всё ещё наш: за это время могли
        # снять протухший lock и забрать его другой процесс.
        try:
            current = lock_path.read_text(encoding="utf-8",
                                         errors="ignore").strip()
        except OSError:
            current = ""
        if current == token:
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass


def _expired(stamp: object, cutoff: datetime) -> bool:
    try:
        return datetime.strptime(str(stamp), FMT) < cutoff
    except (TypeError, ValueError):
        return True


def _prune(data: dict, ttl_minutes: int, now: datetime) -> dict:
    cutoff = now - timedelta(minutes=ttl_minutes)
    servers = data.get("servers")
    if not isinstance(servers, dict):
        servers = {}
        data["servers"] = servers
    for server, entry in list(servers.items()):
        if not isinstance(entry, dict) or _expired(entry.get("since"), cutoff):
            servers.pop(server, None)
    return data


def _apply(data: dict, servers: Iterable[str], source: str, message_id: object,
           wanted: list[str], stamp: str) -> tuple[list[str], list[str]]:
    """Зарезервировать серверы и недостающие каналы в уже загруженной памяти."""
    entries = data.setdefault("servers", {})
    fresh: list[str] = []
    pending: list[str] = []
    for server in servers:
        if not server:
            continue
        entry = entries.get(server)
        if not isinstance(entry, dict) or entry.get("closed"):
            # Объявление закрыто (по нему уже приходило восстановление) —
            # новый инцидент по этому серверу объявляем заново.
            entry = {"channels": {}}
            entries[server] = entry
        have = entry.get("channels")
        if not isinstance(have, dict):
            have = {}
            entry["channels"] = have
        missing = [ch for ch in wanted if ch not in have]
        if not missing:
            continue
        if not entry.get("since"):
            entry["since"] = stamp
            entry["source"] = source
            entry["message_id"] = str(message_id or "")
        for channel in missing:
            have[channel] = stamp
            if channel not in pending:
                pending.append(channel)
        fresh.append(server)
    return fresh, pending


def reserve(servers: Iterable[str], source: str = "",
            message_id: object = "", channels: Iterable[str] = CHANNELS,
            ttl_minutes: int = 720, path: str | Path | None = None,
            dry_run: bool = False, now: datetime | None = None
            ) -> tuple[list[str], list[str]]:
    """Зарезервировать серверы под объявление.

    Возвращает (fresh, channels): fresh — серверы, которые ещё не объявлены
    (полностью или в части каналов), channels — каналы, куда алерт ещё не
    уходил. Пустые списки означают «сервер уже объявлен, слать нечего».
    В dry_run память не меняется — возвращается только предположение.
    """
    target = Path(path) if path else DEFAULT_FILE
    now = now or datetime.now()
    stamp = now.strftime(FMT)
    wanted = list(dict.fromkeys(str(ch) for ch in channels if ch))
    if dry_run:
        data = _prune(load(target), ttl_minutes, now)
        return _apply(data, servers, source, message_id, wanted, stamp)
    with _locked(_lock_path(target)):
        data = _prune(load(target), ttl_minutes, now)
        fresh, pending = _apply(data, servers, source, message_id, wanted, stamp)
        if fresh:
            save(data, target)
        return fresh, pending


def close(servers: Iterable[str], path: str | Path | None = None,
          ttl_minutes: int = 720, dry_run: bool = False,
          now: datetime | None = None) -> list[str]:
    """Закрыть объявления (восстановление); вернуть реально закрытые серверы.

    Закрытое объявление не удаляется, а помечается меткой `closed` (до
    истечения TTL): так второй скан, увидевший восстановление позже, не
    пришлёт своё ✅. Новый инцидент по этому серверу снова открывает запись
    (см. _apply).

    Пустой результат — восстановление пришло по серверу без открытого
    объявления (дубль из второго чата или пропущенный инцидент).
    """
    target = Path(path) if path else DEFAULT_FILE
    now = now or datetime.now()
    stamp = now.strftime(FMT)
    wanted = [s for s in servers if s]
    if dry_run:
        data = _prune(load(target), ttl_minutes, now)
        entries = data.get("servers") or {}
        return [s for s in wanted
                if isinstance(entries.get(s), dict)
                and not entries[s].get("closed")]
    with _locked(_lock_path(target)):
        data = _prune(load(target), ttl_minutes, now)
        entries = data.setdefault("servers", {})
        closed = []
        for server in wanted:
            entry = entries.get(server)
            if not isinstance(entry, dict) or entry.get("closed"):
                continue
            entry["closed"] = stamp
            closed.append(server)
        if closed:
            save(data, target)
        return closed


def states(servers: Iterable[str], path: str | Path | None = None,
           ttl_minutes: int = 720, now: datetime | None = None) -> dict[str, str]:
    """Состояние объявлений по серверам: 'open' | 'closed' | 'absent'.

    'closed' — восстановление уже обработано (кто-то закрыл объявление),
    значит второй скан не должен слать своё ✅.
    """
    target = Path(path) if path else DEFAULT_FILE
    now = now or datetime.now()
    data = _prune(load(target), ttl_minutes, now)
    entries = data.get("servers") or {}
    out: dict[str, str] = {}
    for server in servers:
        if not server:
            continue
        entry = entries.get(server)
        if not isinstance(entry, dict):
            out[server] = "absent"
        elif entry.get("closed"):
            out[server] = "closed"
        else:
            out[server] = "open"
    return out

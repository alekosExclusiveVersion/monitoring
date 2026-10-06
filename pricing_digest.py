#!/usr/bin/env python3
"""pricing_digest.py — сводка по проценке 3×/сутки (09:00, 15:00, 21:00 МСК).

Заменяет спам одиночными/эскалациями: коллектор pricing_alert.py
(--collect-only, каждые 15 мин) пишет все решения в
logs/pricing_alert_events.jsonl, а этот скрипт агрегирует период со времени
прошлой сводки и шлёт одно сообщение в B24 + Telegram через notify_all.

Ноль запросов в ClickHouse: только локальный журнал + state. Поэтому задача
в Планировщике лёгкая (ExecutionTimeLimit 10 мин с запасом).

Окно по умолчанию: с logs/pricing_digest_state.json:last_sent до now;
если состояния нет — последние 8 ч. Переопределения: --hours N, --since
"YYYY-MM-DD HH:MM:SS". --dry-run печатает и не шлёт/не двигает state.

Формат:
  📊 Проценка · сводка 15:00–21:00 (тихо | инциденты | одиночные | объёмы)
  Пустой период — короткое «✅ Тихо» (видно что дайджест жив).

Запуск Windows (см. windows/tasks-windows.ps1):
  .venv\\Scripts\\python.exe pricing_digest.py
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))
import pricing_alert as pa
from notify import send_b24, send_telegram

DIGEST_STATE = REPO / "logs" / "pricing_digest_state.json"
FMT = "%Y-%m-%d %H:%M:%S"
DEFAULT_HOURS = 8
MAX_PROVIDERS = 6


def _ts_now() -> str:
    return datetime.now().strftime(FMT)


def _load_digest_state() -> dict:
    try:
        data = json.loads(DIGEST_STATE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _save_digest_state(last_sent: str) -> None:
    DIGEST_STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = DIGEST_STATE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"last_sent": last_sent}, ensure_ascii=False,
                              indent=2), encoding="utf-8")
    import os
    os.replace(tmp, DIGEST_STATE)


def _parse_ts(s: str) -> datetime | None:
    try:
        return datetime.strptime(s, FMT)
    except (ValueError, TypeError):
        return None


def _load_events() -> list[dict]:
    try:
        lines = pa.EVENTS_LOG.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict) and rec.get("ts"):
            out.append(rec)
    return out


def _window_bounds(args, state: dict) -> tuple[datetime, datetime]:
    now = datetime.now()
    if args.since:
        start = _parse_ts(args.since)
        if start is None:
            raise RuntimeError(f"--since не распознан: {args.since!r}")
        return start, now
    if args.hours:
        return now - timedelta(hours=float(args.hours)), now
    last = _parse_ts(state.get("last_sent") or "")
    if last is not None:
        return last, now
    return now - timedelta(hours=DEFAULT_HOURS), now


def _aggregate(events: list[dict],
               start: datetime) -> dict:
    """Считает период [start, now): инциденты, одиночные, объёмы, тишина."""
    agg: dict = {
        "total": 0,
        "quiet": 0,
        "incidents": 0,       # decision == incident (старты)
        "escalations": 0,     # escalation + ongoing при active
        "recoveries": 0,      # recovery (+recovery+single_*)
        "single_events": 0,   # single_provider (+silent/recovery отдельно)
        "single_silent": 0,
        "single_recoveries": 0,
        "volume_drops": 0,
        "providers_runtime": {},  # provider -> max ratio
        "providers_errors": {},   # provider -> max pct
        "single_providers": {},   # provider -> hits (suppressed упоминания)
        "windows": [],
        "watchdog_errors": 0,   # сбои лёгкого замера (не инциденты проценки)
        "watchdog_last": "",    # ts последнего сбоя замера
    }
    for rec in events:
        ts = _parse_ts(rec.get("ts") or "")
        if ts is None or ts < start:
            continue
        agg["total"] += 1
        dec = str(rec.get("decision") or "")
        if dec == "watchdog_error":
            agg["watchdog_errors"] += 1
            agg["watchdog_last"] = str(rec.get("ts") or "")
        sig = rec.get("signals") or {}
        sup = rec.get("suppressed") or {}
        if dec in ("normal", "watchdog_ok"):
            # normal тоже может нести suppressed (одиночные ниже порога):
            # тишиной считаем только совсем пустые.
            if not sup or not (sup.get("runtime") or sup.get("errors")):
                agg["quiet"] += 1
        if dec == "incident":
            agg["incidents"] += 1
            agg["windows"].append(rec.get("window") or "")
        if dec in ("escalation", "ongoing"):
            agg["escalations"] += 1
        if "recovery" in dec and "single" not in dec:
            agg["recoveries"] += 1
        if "single_provider" in dec:
            if "recovery" in dec:
                agg["single_recoveries"] += 1
            elif "silent" in dec:
                agg["single_silent"] += 1
            else:
                agg["single_events"] += 1
        vol = sig.get("volume") or {}
        if isinstance(vol, dict) and vol.get("fired"):
            agg["volume_drops"] += 1
        elif dec == "incident" and isinstance(vol, dict) and vol.get("ratio") is not None:
            try:
                if float(vol["ratio"]) < 1.0:
                    agg["volume_drops"] += 1
            except (TypeError, ValueError):
                pass
        for r in (sig.get("runtime") or []):
            if isinstance(r, dict) and r.get("provider"):
                prev = agg["providers_runtime"].get(r["provider"], 0)
                try:
                    agg["providers_runtime"][r["provider"]] = max(
                        prev, float(r.get("ratio") or 0))
                except (TypeError, ValueError):
                    pass
        for e in (sig.get("errors") or []):
            if isinstance(e, dict) and e.get("provider"):
                prev = agg["providers_errors"].get(e["provider"], 0)
                try:
                    agg["providers_errors"][e["provider"]] = max(
                        prev, float(e.get("pct") or 0))
                except (TypeError, ValueError):
                    pass
        for key in ("runtime", "errors"):
            entries = ((sup.get(key) or {}).get("entries")
                       or (sup.get(key) or {}).get("providers") or [])
            for item in entries:
                name = item.get("provider") if isinstance(item, dict) else item
                if name:
                    agg["single_providers"][name] = \
                        agg["single_providers"].get(name, 0) + 1
    return agg


def _format_period(start: datetime, end: datetime) -> str:
    f, t = start, end
    if f.date() == t.date():
        return (f"{f.day} {pa.RU_MONTHS_GEN[f.month - 1]} "
                f"{f:%H:%M}–{t:%H:%M} МСК")
    return (f"{f.day} {pa.RU_MONTHS_GEN[f.month - 1]} {f:%H:%M} – "
            f"{t.day} {pa.RU_MONTHS_GEN[t.month - 1]} {t:%H:%M} МСК")


def build_digest(agg: dict, start: datetime, end: datetime,
                 verbose: bool = True) -> str:
    """Текст сводки. verbose=False — прод-вариант для B24/Telegram: только
    суть (были инциденты или нет), без диагностики мониторинга
    (пропущенные замеры). verbose=True — полный текст для macOS-баннера
    и лога/консоли."""
    period = _format_period(start, end)
    noisy = (agg["incidents"] + agg["escalations"] + agg["single_events"] +
             agg["single_recoveries"] + agg["recoveries"] + agg["volume_drops"])
    if not noisy and not agg["single_providers"]:
        lines = [f"✅ Проценка · тихо · {period}",
                 "",
                 "  • глобальных инцидентов и одиночных сбоев не было."]
        if verbose and agg["watchdog_errors"]:
            tail = (f" (последний {agg['watchdog_last'][11:16]})"
                    if len(agg["watchdog_last"]) >= 16 else "")
            lines.append(f"  • пропущенных замеров: "
                         f"{agg['watchdog_errors']}{tail} — единичные сбои "
                         f"опроса Grafana, не инциденты проценки")
        lines += ["",
                  *_dashboard_links_period(start, end)]
        return "\n".join(lines)

    lines = [f"📊 Проценка · сводка · {period}", "", "Итог"]
    if agg["incidents"]:
        lines.append(f"  • глобальных инцидентов: {agg['incidents']}")
    if agg["escalations"]:
        lines.append(f"  • продлений/активных окон: {agg['escalations']}")
    if agg["recoveries"]:
        lines.append(f"  • восстановлений: {agg['recoveries']}")
    if agg["single_events"] or agg["single_providers"]:
        n = len(agg["single_providers"])
        lines.append(f"  • одиночных сбоев: событий {agg['single_events']} "
                     f"(тихих повторов {agg['single_silent']}, "
                     f"восстановлений {agg['single_recoveries']}, "
                     f"поставщиков {n})")
    if agg["volume_drops"]:
        lines.append(f"  • обвалов объёма: {agg['volume_drops']}")
    if verbose and agg["watchdog_errors"]:
        tail = (f" (последний {agg['watchdog_last'][11:16]})"
                if len(agg["watchdog_last"]) >= 16 else "")
        lines.append(f"  • пропущенных замеров: "
                     f"{agg['watchdog_errors']}{tail}")

    if agg["providers_runtime"] or agg["providers_errors"]:
        lines += ["", "Глобальные поставщики (макс. за период):"]
        for name, ratio in sorted(agg["providers_runtime"].items(),
                                  key=lambda kv: -kv[1])[:MAX_PROVIDERS]:
            lines.append(f"  • {name}: замедление до ×{ratio:.0f} к норме")
        for name, pct in sorted(agg["providers_errors"].items(),
                                 key=lambda kv: -kv[1])[:MAX_PROVIDERS]:
            lines.append(f"  • {name}: ошибки 500+ до {pct:.0f}%")

    if agg["single_providers"]:
        lines += ["", "Одиночные поставщики (ниже порога глобальности):"]
        for name, hits in sorted(agg["single_providers"].items(),
                                  key=lambda kv: -kv[1])[:MAX_PROVIDERS]:
            lines.append(f"  • {name}: упоминаний в журнале {hits}")

    lines += ["", *_dashboard_links_period(start, end)]
    return "\n".join(lines)


def _dashboard_links_period(start: datetime, end: datetime) -> list[str]:
    t_from = int(start.timestamp())
    t_to = int(end.timestamp())
    return pa._dashboard_links(t_from, t_to)


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    ap = argparse.ArgumentParser(description="Сводка проценки 3×/сутки.")
    ap.add_argument("--hours", type=float, default=0,
                    help="окно в часах назад (по умолчанию — с прошлой сводки)")
    ap.add_argument("--since", default="",
                    help='начало окна "YYYY-MM-DD HH:MM:SS"')
    ap.add_argument("--dry-run", action="store_true",
                    help="напечатать и не отправлять/не двигать state")
    ap.add_argument("--no-state", action="store_true",
                    help="не обновлять last_sent")
    args = ap.parse_args(argv if argv is not None else sys.argv[1:])

    state = _load_digest_state()
    try:
        start, end = _window_bounds(args, state)
    except RuntimeError as e:
        print(str(e))
        return 2
    agg = _aggregate(_load_events(), start)
    # B24/Telegram — прод-вариант: только были инциденты или нет.
    # Локально (Windows-тост, macOS-баннер, лог) — полный текст с диагностикой.
    prod_text = build_digest(agg, start, end, verbose=False)
    full_text = build_digest(agg, start, end, verbose=True)
    print(full_text)
    if args.dry_run:
        print(f"\n[dry-run] событий: {agg['total']}, state не изменён")
        print("--- прод-вариант (B24/Telegram) ---")
        print(prod_text)
        return 0
    errors = []
    for name, fn in (("b24", lambda: send_b24(prod_text)),
                     ("telegram", lambda: send_telegram(prod_text))):
        try:
            fn()
            print(f"{_ts_now()} delivered via {name}")
        except Exception as e:
            errors.append(f"{name}: {str(e)[:120]}")
            print(f"{_ts_now()} channel {name} failed: {e}")
    if sys.platform == "darwin":
        from notify import send_macos
        try:
            send_macos("проценка-сводка", full_text)
            print(f"{_ts_now()} delivered via macos")
        except Exception as e:
            errors.append(f"macos: {str(e)[:120]}")
            print(f"{_ts_now()} channel macos failed: {e}")
    elif os.name == "nt":
        from notify import send_windows_toast
        try:
            send_windows_toast("проценка-сводка", full_text)
            print(f"{_ts_now()} delivered via windows")
        except Exception as e:
            errors.append(f"windows: {str(e)[:120]}")
            print(f"{_ts_now()} channel windows failed: {e}")
    if errors:
        print(f"{_ts_now()} digest not saved due to send errors")
        return 1
    if not args.no_state:
        _save_digest_state(end.strftime(FMT))
    return 0


if __name__ == "__main__":
    sys.exit(main())

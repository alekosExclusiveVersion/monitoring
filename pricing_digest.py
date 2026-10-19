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
  📊 Проценка · сводка 15:00–21:00: Итог одной строкой (счётчики), затем
  детализация по поставщикам языком техспеца (текущее vs норма, p95,
  кратность, % ошибок 500+, число замеров, эпизоды, время первого/последнего
  сигнала), просадки объёма, хроника событий периода, ссылки на графики.
  Заголовки секций и имена поставщиков выделены **жирным**: notify.py
  рендерит его как [b]…[/b] в B24 и <b>…</b> в Telegram, а в баннере/тосте/
  логе снимает маркеры.
  Пустой период — короткое «✅ Проценка · тихо» (видно, что дайджест жив).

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
from notify import chunk_text, render_plain, send_b24, send_telegram

DIGEST_STATE = REPO / "logs" / "pricing_digest_state.json"
FMT = "%Y-%m-%d %H:%M:%S"
DEFAULT_HOURS = 8
MAX_PROVIDERS = 6
MAX_TIMELINE = 10
MAX_TIMELINE_PROD = 5  # в B24/Telegram хроника короче: полная — в локальном тексте

# Чанкинг с балансировкой жирного общий с другими уведомлениями.
_split_chunks = chunk_text


DECISION_RU = {
    "incident": "инцидент",
    "escalation": "продление инцидента",
    "ongoing": "инцидент активен",
    "recovery": "восстановление",
    "single_provider": "одиночный сбой",
    "single_provider_recovery": "одиночный восстановился",
    "single_provider_silent": "одиночный (тихий повтор)",
    "volume_drop": "обвал объёма",
}


def _ru_decision(dec: str) -> str:
    return DECISION_RU.get(dec, dec)


def _fmt_int(n) -> str:
    """Целое с разделителем тысяч (1356211 → '1 356 211'); общий с pricing_alert."""
    return pa._fmt_int(n)


def _fmt_num(x):
    """Число без лишних нулей: 25.6 → '25.6', 50.0 → '50' (общий с pricing_alert)."""
    return pa._num(x)


def _plural(n, one: str, few: str, many: str) -> str:
    """Склонение по количеству (1 эпизод, 2 эпизода, 5 эпизодов)."""
    return pa._plural(n, one, few, many)


def _fmt_rt_line(name: str, d: dict) -> str:
    """Строка техспецу: времена/кратность, затем служебное (замеры, эпизоды)."""
    bit = f"**{name}** — "
    if d.get("cur") is not None and d.get("base") is not None:
        bit += (f"{_fmt_num(d['cur'])} с, норма {_fmt_num(d['base'])} с")
        if d.get("p95") is not None:
            bit += f", p95 {_fmt_num(d['p95'])} с"
        bit += f", **×{_fmt_num(d.get('ratio', 0))}**"
    elif d.get("ratio"):
        bit += f"замедление до **×{_fmt_num(d['ratio'])}** к норме"
    else:
        bit += "сигнал без метрик"
    return bit + _fmt_extra(d)


def _fmt_err_line(name: str, d: dict) -> str:
    bit = f"**{name}** — "
    if d.get("pct") is not None:
        bit += f"**{_fmt_num(d['pct'])}%** ошибочных"
        if d.get("base_pct") is not None:
            bit += f", норма {_fmt_num(d['base_pct'])}%"
    else:
        bit += "сигнал без метрик"
    return bit + _fmt_extra(d)


def _fmt_extra(d: dict) -> str:
    """Хвост строки: замеры, эпизоды, время первого/последнего сигнала."""
    parts = []
    if d.get("n") is not None:
        parts.append(f"замеров {_fmt_int(d['n'])}")
    hits = d.get("hits", 1)
    if hits:
        parts.append(f"{hits} {_plural(hits, 'эпизод', 'эпизода', 'эпизодов')}")
    if d.get("first"):
        first = _short_ts(d["first"])
        last = _short_ts(d["last"]) if d.get("last") else ""
        parts.append(f"с {first} до {last}" if last and last != first
                     else f"в {first}")
    return (" · " + ", ".join(parts)) if parts else ""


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


def _sig_entries(block) -> list[dict]:
    """Entries сигналов в любом формате: dict{entries|providers} или список."""
    if isinstance(block, dict):
        entries = block.get("entries")
        if isinstance(entries, list):
            return [e for e in entries if isinstance(e, dict)]
        return [{"provider": p} for p in block.get("providers") or []
                if p]
    if isinstance(block, list):
        return [e for e in block if isinstance(e, dict)]
    return []


def _bump_rt(store: dict, entry: dict, ts: str) -> None:
    name = entry.get("provider")
    if not name:
        return
    try:
        ratio = float(entry.get("ratio") or 0)
    except (TypeError, ValueError):
        ratio = 0
    cur = store.get(name)
    if cur is None:
        store[name] = {
            "ratio": ratio, "cur": entry.get("cur"),
            "base": entry.get("base"), "p95": entry.get("p95"),
            "n": entry.get("n"), "hits": 1, "first": ts, "last": ts,
        }
        return
    cur["hits"] += 1
    cur["last"] = ts
    if ratio > cur["ratio"]:
        cur.update({"ratio": ratio, "cur": entry.get("cur"),
                    "base": entry.get("base"), "p95": entry.get("p95"),
                    "n": entry.get("n")})


def _bump_err(store: dict, entry: dict, ts: str) -> None:
    name = entry.get("provider")
    if not name:
        return
    try:
        pct = float(entry.get("pct") or 0)
    except (TypeError, ValueError):
        pct = 0
    cur = store.get(name)
    if cur is None:
        store[name] = {
            "pct": pct, "base_pct": entry.get("base_pct"),
            "n": entry.get("n"), "hits": 1, "first": ts, "last": ts,
        }
        return
    cur["hits"] += 1
    cur["last"] = ts
    if pct > cur["pct"]:
        cur.update({"pct": pct, "base_pct": entry.get("base_pct"),
                    "n": entry.get("n")})


def _short_ts(ts: str) -> str:
    return ts[11:16] if len(ts) >= 16 else ts


def _short_window(win: str, ts: str) -> str:
    """'18 октября 19:00–20:00 МСК' → '19:00–20:00', если дата совпадает с ts.

    В хронике события идут подряд: полная дата в каждом окне только шумит.
    Окно другого дня остаётся как есть (без «МСК» — она и так в заголовке).
    """
    if not win:
        return ""
    day = ts[:10]
    try:
        d = datetime.strptime(day, "%Y-%m-%d")
    except (ValueError, TypeError):
        return win.removesuffix(" МСК")
    prefix = f"{d.day} {pa.RU_MONTHS_GEN[d.month - 1]} "
    return win[len(prefix):].removesuffix(" МСК") if win.startswith(prefix) \
        else win.removesuffix(" МСК")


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
        "rt_detail": {},        # provider -> {ratio,cur,base,p95,n,hits,first,last}
        "err_detail": {},       # provider -> {pct,base_pct,n,hits,first,last}
        "single_rt": {},        # то же по suppressed (одиночные, ниже порога)
        "single_err": {},
        "incident_providers": {},  # provider -> эпизодов в глобальных сигналах
        "volume_events": [],    # [{ts, ratio, cur, base}]
        "timeline": [],         # [{ts, dec, window, note}] — хроника периода
        "eligible_max": {"runtime": 0, "errors": 0},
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
        ts_s = str(rec.get("ts") or "")
        for r in _sig_entries(sig.get("runtime")):
            name = r.get("provider")
            if not name:
                continue
            try:
                ratio = float(r.get("ratio") or 0)
            except (TypeError, ValueError):
                ratio = 0
            prev = agg["providers_runtime"].get(name, 0)
            agg["providers_runtime"][name] = max(prev, ratio)
            _bump_rt(agg["rt_detail"], r, ts_s)
            agg["incident_providers"][name] = \
                agg["incident_providers"].get(name, 0) + 1
        for e in _sig_entries(sig.get("errors")):
            name = e.get("provider")
            if not name:
                continue
            try:
                pct = float(e.get("pct") or 0)
            except (TypeError, ValueError):
                pct = 0
            prev = agg["providers_errors"].get(name, 0)
            agg["providers_errors"][name] = max(prev, pct)
            _bump_err(agg["err_detail"], e, ts_s)
            agg["incident_providers"][name] = \
                agg["incident_providers"].get(name, 0) + 1
        for key, store, bumper in (("runtime", agg["single_rt"], _bump_rt),
                                   ("errors", agg["single_err"], _bump_err)):
            entries = _sig_entries((sup.get(key) or {}).get("entries")
                                   if isinstance(sup.get(key), dict)
                                   else sup.get(key))
            if not entries and isinstance(sup.get(key), dict):
                entries = _sig_entries(sup.get(key))
            for item in entries:
                name = item.get("provider") if isinstance(item, dict) \
                    else item
                if not name:
                    continue
                agg["single_providers"][name] = \
                    agg["single_providers"].get(name, 0) + 1
                if isinstance(item, dict):
                    bumper(store, item, ts_s)
        vol = sig.get("volume") or {}
        if isinstance(vol, dict) and (vol.get("fired") or vol.get("ratio")):
            try:
                ratio_v = float(vol.get("ratio") or 0)
            except (TypeError, ValueError):
                ratio_v = 0
            if vol.get("fired") or ratio_v < 1.0:
                agg["volume_events"].append(
                    {"ts": ts_s, "ratio": vol.get("ratio"),
                     "cur": vol.get("cur"), "base": vol.get("base")})
        elig = rec.get("eligible") or {}
        try:
            agg["eligible_max"]["runtime"] = max(
                agg["eligible_max"]["runtime"],
                int(elig.get("runtime") or 0))
            agg["eligible_max"]["errors"] = max(
                agg["eligible_max"]["errors"],
                int(elig.get("errors") or 0))
        except (TypeError, ValueError):
            pass
        if dec not in ("normal", "watchdog_ok", "watchdog_error"):
            names: list[str] = []
            for block in (sig.get("runtime"), sig.get("errors")):
                names += [e.get("provider", "")
                          for e in _sig_entries(block)]
            for block in (sup.get("runtime"), sup.get("errors")):
                sub = block if isinstance(block, dict) else {}
                names += [e.get("provider", "")
                          for e in _sig_entries(sub.get("entries")
                                                if isinstance(sub, dict)
                                                else sub)]
            names = [n for n in dict.fromkeys(names) if n]
            note = ", ".join(names[:4]) + ("…" if len(names) > 4 else "")
            agg["timeline"].append(
                {"ts": ts_s, "dec": dec,
                 "window": rec.get("window") or "", "note": note})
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
    (пропущенные замеры, число поставщиков под наблюдением) и с короткой
    хроникой. verbose=True — полный текст для macOS-баннера и лога/консоли."""
    period = _format_period(start, end)
    noisy = (agg["incidents"] + agg["escalations"] + agg["single_events"] +
             agg["single_recoveries"] + agg["recoveries"] + agg["volume_drops"])
    if not noisy and not agg["single_providers"]:
        lines = [f"✅ **Проценка · тихо** · {period}",
                 "",
                 "Глобальных инцидентов и одиночных сбоев не было."]
        if verbose and agg["watchdog_errors"]:
            tail = (f" (последний {agg['watchdog_last'][11:16]})"
                    if len(agg["watchdog_last"]) >= 16 else "")
            lines.append(f"Пропущенных замеров: "
                         f"{agg['watchdog_errors']}{tail} — единичные сбои "
                         f"опроса Grafana, не инциденты проценки")
        lines += ["",
                  *_dashboard_links_period(start, end)]
        return "\n".join(lines)

    lines = [f"📊 **Проценка · сводка** · {period}"]
    summary = []
    if agg["incidents"]:
        summary.append(f"инцидентов **{agg['incidents']}**")
    if agg["escalations"]:
        summary.append(f"продлений/активных окон **{agg['escalations']}**")
    if agg["recoveries"]:
        summary.append(f"восстановлений **{agg['recoveries']}**")
    if agg["single_events"] or agg["single_providers"]:
        n = len(agg["single_providers"])
        extra = []
        if agg["single_silent"]:
            extra.append(f"тихих {agg['single_silent']}")
        if agg["single_recoveries"]:
            extra.append(f"восстановлений {agg['single_recoveries']}")
        extra.append(f"поставщиков {n}")
        summary.append(f"одиночных сбоев **{agg['single_events']}** "
                       f"({', '.join(extra)})")
    if agg["volume_drops"]:
        summary.append(f"обвалов объёма **{agg['volume_drops']}**")
    if summary:
        lines += ["", "**Итог:** " + ", ".join(summary)]
    if verbose and agg["watchdog_errors"]:
        tail = (f" (последний {agg['watchdog_last'][11:16]})"
                if len(agg["watchdog_last"]) >= 16 else "")
        lines.append(f"Пропущенных замеров: "
                     f"{agg['watchdog_errors']}{tail}")

    elig = agg.get("eligible_max") or {}
    if verbose and (elig.get("runtime") or elig.get("errors")):
        lines.append(f"Под наблюдением (макс. за период): "
                     f"{elig.get('runtime', 0)} по времени ответа / "
                     f"{elig.get('errors', 0)} по ошибкам")

    if agg["rt_detail"]:
        lines += ["", "**Замедления** · худшее за период"]
        for name, d in sorted(agg["rt_detail"].items(),
                              key=lambda kv: -kv[1]["ratio"])[:MAX_PROVIDERS]:
            lines.append("• " + _fmt_rt_line(name, d))
    elif agg["providers_runtime"]:
        lines += ["", "**Замедления** · метрик в журнале нет "
                      "(записи до детализации)"]
        for name, ratio in sorted(agg["providers_runtime"].items(),
                                  key=lambda kv: -kv[1])[:MAX_PROVIDERS]:
            hits = agg["incident_providers"].get(name, 0)
            lines.append(f"• **{name}** — до **×{ratio:.0f}** к норме, "
                         f"эпизодов {hits}")

    if agg["err_detail"]:
        lines += ["", "**Ошибки 500+** · худшее за период"]
        for name, d in sorted(agg["err_detail"].items(),
                              key=lambda kv: -kv[1]["pct"])[:MAX_PROVIDERS]:
            lines.append("• " + _fmt_err_line(name, d))
    elif agg["providers_errors"]:
        lines += ["", "**Ошибки 500+** · метрик в журнале нет "
                      "(записи до детализации)"]
        for name, pct in sorted(agg["providers_errors"].items(),
                                key=lambda kv: -kv[1])[:MAX_PROVIDERS]:
            hits = agg["incident_providers"].get(name, 0)
            lines.append(f"• **{name}** — до **{pct:.0f}%**, "
                         f"эпизодов {hits}")

    single_names = [n for n in dict.fromkeys(
        list(agg["single_rt"]) + list(agg["single_err"]))]
    if single_names or agg["single_providers"]:
        lines += ["", "**Одиночные** · ниже порога глобальности"]
        shown = 0
        for name in sorted(
                single_names,
                key=lambda n: -(agg["single_rt"].get(n, {}).get("ratio", 0)
                                + agg["single_err"].get(n, {}).get("pct", 0))):
            if shown >= MAX_PROVIDERS:
                break
            shown += 1
            parts = []
            if name in agg["single_rt"]:
                parts.append(_fmt_rt_line(name, agg["single_rt"][name]))
            if name in agg["single_err"]:
                parts.append(_fmt_err_line(name, agg["single_err"][name]))
            lines.append("• " + "; ".join(parts))
        rest = [n for n in agg["single_providers"] if n not in single_names]
        for name in sorted(rest,
                           key=lambda n: -agg["single_providers"][n]
                           )[:max(0, MAX_PROVIDERS - shown)]:
            lines.append(f"• **{name}** — упоминаний в журнале "
                         f"{agg['single_providers'][name]} (без метрик)")

    if agg["volume_events"]:
        lines += ["", "**Объём запросов**"]
        for ev in agg["volume_events"][:MAX_PROVIDERS]:
            bit = f"**×{ev['ratio']}**" if ev.get("ratio") is not None else "просадка"
            wrap = ""
            if ev.get("cur") is not None and ev.get("base") is not None:
                wrap = (f" ({_fmt_int(ev['cur'])} вместо "
                        f"{_fmt_int(ev['base'])})")
            lines.append(f"• {_short_ts(ev['ts'])} — {bit}{wrap}")

    if agg["timeline"]:
        limit = MAX_TIMELINE if verbose else MAX_TIMELINE_PROD
        shown = min(limit, len(agg["timeline"]))
        lines += ["", f"**Хроника** · последние {shown} "
                      f"из {len(agg['timeline'])}"]
        for ev in agg["timeline"][-limit:]:
            tail = f" — {ev['note']}" if ev["note"] else ""
            win = _short_window(ev["window"], ev["ts"])
            win_txt = f" [{win}]" if win else ""
            lines.append(f"• {_short_ts(ev['ts'])} "
                         f"{_ru_decision(ev['dec'])}{tail}{win_txt}")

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
    print(render_plain(full_text))
    if args.dry_run:
        print(f"\n[dry-run] событий: {agg['total']}, state не изменён")
        print("--- прод-вариант (B24/Telegram) ---")
        print(render_plain(prod_text))
        return 0
    chunks = _split_chunks(prod_text)
    if len(chunks) > 1:
        print(f"{_ts_now()} digest split into {len(chunks)} chunks "
              f"({len(prod_text)} chars)")
    errors = []
    for name, fn in (("b24", send_b24), ("telegram", send_telegram)):
        try:
            for i, chunk in enumerate(chunks):
                if i:
                    chunk = f"(продолжение {i + 1})\n{chunk}"
                fn(chunk)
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

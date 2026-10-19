"""
pricing_alert.py

Мониторинг веб-проценки: опрашивает Grafana (ClickHouse provider_logs /
provider_runtime_logs), сравнивает последний час с тем же часом сутки
назад и при аномалии уведомляет во все каналы (macOS-баннер, B24,
Telegram) с гиперссылками на дашборд Grafana за окно сбоя.

Триггеры (пороги в pricing_alert_config.json):
  runtime  — среднее время проценки на поставщике >= runtime_abs_sec
             и в increase_factor раз больше нормы; затронуто не менее
             min_runtime_providers поставщиков;
  errors   — доля ответов поставщиков с кодом >=500 >= errors_abs_pct
             и в increase_factor раз больше нормы; затронуто не менее
             min_error_providers поставщиков;
  volume   — запросов проценки упало ниже (1 - volume_drop) от нормы.

График (гибрид, нагрузка на ClickHouse снижена ~5×):
  каждые 15 мин — лёгкий watchdog (1 запрос без GROUP BY/квантилей);
  полный разбор провайдеров — 1 раз в завершённый ровный час, base-окно
  из файлового кэша (вчерашний cur), дедуп по метке часа в state.
  При обвале объёма watchdog запускает досрочный скользящий разбор.
  Открытый инцидент разбирается каждые 15 мин (свежесть эскалации).

Реестр providers_registry.json: ядро (>90% часов) — стабильный знаменатель
«N из M» вместо плавающего max(); refresh ночью (2 лёгких запроса за 24ч),
сид из providers_active.csv. Каждый запрос ClickHouse замеряется (q_ms).

Пороги числа поставщиков (min_runtime_providers, min_error_providers) отсекают
локальные сбои отдельных поставщиков: уведомление только о глобальной деградации.
Каждое решение детектора пишется в logs/pricing_alert_events.jsonl.

Тихий ярус (single_provider_*, по умолчанию включён): сбой ровно одного
поставщика, не дотянувший до глобальных порогов, — отдельное уведомление не
чаще одного раза в single_provider_every_hours (по умолчанию 3 ч) СКВОЗЬ
эпизоды, общий троттлинг на все поставщики. Порог входа: доля ошибок >=
single_provider_error_pct либо среднее время >= single_provider_runtime_sec.
Число поставщиков, попавших в ярус, не должно превышать single_provider_max_n;
при превышении ярус не срабатывает вовсе (это не восстановление).
О восстановлении приходит одно сообщение на эпизод. Выключается ключом
single_provider_notify: false. Решения в журнале: single_provider,
single_provider_silent, single_provider_recovery.

Дедупликация: уведомляем при старте инцидента, затем раз в escalate_every
часов («продолжается N ч»), при восстановлении — «всё нормально».

При инциденте (один раз) дополнительно запускается detect_pricing_degradation.py
(MySQL-скан) ради списка сайтов с «Превышено время ожидания». Тихий ярус
при уведомлении запускает тот же скан с --provider: секция «Влияние на поиск»
показывает сайты, где таймауты именно этого поставщика (wl_provider).

Формат сообщений (общий стиль для всех каналов):
  заголовок «эмодзи + суть · окно МСК», затем «**Итог:**» одной строкой
  (счётчики и худшие значения), затем короткие секции-ярлыки жирным
  (Медленные поставщики, Ошибки 500+, Объём запросов, Таймауты на БД,
  Влияние на поиск) со строками «• имя — метрика, метрика» и ссылками
  на дашборд одной строкой в конце.
  Жирным выделяются только заголовки, имена поставщиков/сайтов/БД и худшие
  числа (×N, %). Разметка **…** нейтральная: notify.py рендерит её как
  [b]…[/b] в B24 и <b>…</b> в Telegram, а в баннере/тосте/логе снимает.

Секреты: Grafana-логин/пароль, Telegram-токен/чат — через secret_get()
(macOS Keychain / Windows Credential Manager / SEC_* env).

Запуск macOS: /opt/homebrew/bin/python3 ~/Work/scripts/monitoring/pricing_alert.py
Запуск Windows: см. windows/ (Task Scheduler + win_secrets.py).
"""

from __future__ import annotations

import json
import os
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parent
CONFIG = REPO / "pricing_alert_config.json"
STATE = REPO / "logs" / "pricing_alert_state.json"
EVENTS_LOG = REPO / "logs" / "pricing_alert_events.jsonl"

sys.path.insert(0, str(REPO))
from notify import secret_get, notify_all, render_plain  # noqa: E402

GRAFANA = "https://grafana.tradesoft.ru"
DASH_UID = "000000020"
DS_UID = "000000003"
CH_LOGIN = "opencode.grafana.login"
CH_PASSWORD = "opencode.grafana.password"

WINDOW_SEC = 3600
SHIFT_SEC = 86400
MIN_PROVIDER_N = 50
MAX_PROVIDERS_IN_MSG = 5
MAX_SITES_IN_MSG = 6
TREND_MAX_PROVIDERS = 3
WATCHDOG_SEC = 900
MAX_SNAPSHOT_HOURS = 72
EVENTS_MAX_LINES = 20000  # ротация журнала: сверх — режем до половины
EVENTS_KEEP_LINES = 10000
PHASE2 = REPO / "detect_pricing_degradation.py"

# Замеры длительности запросов ClickHouse за текущий запуск (для q_ms в журнале).
_QMS: list[float] = []
# Кэш трендов за запуск: (t_from, t_to, provider, metric) -> buckets.
_TREND_CACHE: dict[tuple[int, int, str, str], list] = {}

# Единственный источник значений по умолчанию. pricing_alert_config.json может
# переопределять любое из них; _load_config() добавляет отсутствующие ключи.
CONFIG_DEFAULTS = {
    "increase_factor": 3.0,
    "runtime_abs_sec": 15.0,
    "min_runtime_providers": 3,
    "errors_abs_pct": 5.0,
    "min_error_providers": 3,
    "volume_drop": 0.7,
    "escalate_every_hours": 1.0,
    "window_seconds": WINDOW_SEC,
    "single_provider_notify": True,
    "single_provider_every_hours": 3.0,
    "single_provider_error_pct": 20.0,
    "single_provider_runtime_sec": 20.0,
    "single_provider_max_n": 1,
    "single_provider_sites": True,
    "watchdog_floor": 100,
    "registry_refresh_hour": 3,
    # Дайджест 3×/сутки: коллектор пишет журнал, сводку шлёт pricing_digest.py.
    # Критические старты глобальных инцидентов уходят сразу даже в
    # --collect-only (digest_critical_immediate), остальное — только в сводку.
    "digest_enabled": True,
    "digest_times": ["09:00", "15:00", "21:00"],
    "digest_critical_immediate": True,
}


def _ts():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _load_config() -> dict:
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    for k, v in CONFIG_DEFAULTS.items():
        cfg.setdefault(k, v)
    return cfg


def _single_defaults() -> dict:
    """Состояние тихого яруса: одиночные сбои ниже порога числа поставщиков."""
    return {"single_active": False, "single_since": "", "single_last_notify": "",
            "single_providers": []}


def _state_defaults() -> dict:
    return {
        "active": False,
        "active_since": "",
        "last_notify": "",
        "alerted_hours": 0,
        "last_full_hour": "",
        **_single_defaults(),
    }


def _load_state() -> dict:
    normalized = _state_defaults()
    if STATE.exists():
        try:
            state = json.loads(STATE.read_text(encoding="utf-8"))
            if isinstance(state, dict):
                # Сохраняем неизвестные будущие ключи, но текущие ключи всегда есть.
                normalized.update(state)
        except (OSError, json.JSONDecodeError):
            pass
    return normalized


def _save_state(state: dict) -> None:
    # Пишет только переданное состояние. Вызывающий код обязан явно переносить
    # нужные ключи через **state: здесь нет скрытого слияния с файлом на диске.
    payload = _state_defaults()
    payload.update(state)
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, STATE)


def _log_event(decision: str, cur: dict, base: dict, det: dict,
               cfg: dict, t_from: int, t_to: int) -> None:
    """Безусловная запись решения детектора в logs/pricing_alert_events.jsonl.

    Пишется на каждом запуске, включая «норма», в отличие от alerts.log,
    который создаётся только при сбое доставки уведомления.
    """
    fired = [k for k in ("runtime", "errors", "volume") if det.get(k)]
    record = {
        "ts": _ts(),
        "window": _format_window(t_from, t_to),
        "t_from": t_from,
        "t_to": t_to,
        "eligible": {
            "runtime": len(cur.get("runtime", {})),
            "errors": len(cur.get("errors", {})),
        },
        "thresholds": {
            "runtime_abs_sec": cfg["runtime_abs_sec"],
            "min_runtime_providers": int(cfg["min_runtime_providers"]),
            "errors_abs_pct": cfg["errors_abs_pct"],
            "min_error_providers": int(cfg["min_error_providers"]),
            "increase_factor": cfg["increase_factor"],
            "volume_drop": cfg["volume_drop"],
            "single_notify": cfg["single_provider_notify"],
            "single_every_hours": cfg["single_provider_every_hours"],
            "single_error_pct": cfg["single_provider_error_pct"],
            "single_runtime_sec": cfg["single_provider_runtime_sec"],
            "single_max_n": int(cfg["single_provider_max_n"]),
        },
        "signals": {
            "runtime": {
                "n": len(det.get("runtime", [])),
                "providers": [r["provider"] for r in det.get("runtime", [])],
                "entries": [
                    {k: r.get(k) for k in
                     ("provider", "cur", "base", "p95", "ratio", "n")
                     if r.get(k) is not None}
                    for r in det.get("runtime", [])
                    if isinstance(r, dict) and r.get("provider")
                ],
            },
            "errors": {
                "n": len(det.get("errors", [])),
                "providers": [e["provider"] for e in det.get("errors", [])],
                "entries": [
                    {k: e.get(k) for k in
                     ("provider", "pct", "base_pct", "n")
                     if e.get(k) is not None}
                    for e in det.get("errors", [])
                    if isinstance(e, dict) and e.get("provider")
                ],
            },
            "volume": {"fired": bool(det.get("volume")),
                       "ratio": (det.get("volume") or {}).get("ratio"),
                       "cur": (det.get("volume") or {}).get("cur"),
                       "base": (det.get("volume") or {}).get("base")},
        },
        "suppressed": det.get("suppressed", {}),
        "fired": fired,
        "decision": decision,
        "q_ms": {"n": len(_QMS),
                 "total": round(sum(_QMS), 1) if _QMS else 0.0,
                 "max": max(_QMS) if _QMS else 0.0},
    }
    try:
        EVENTS_LOG.parent.mkdir(parents=True, exist_ok=True)
        with EVENTS_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as e:
        print(f"{_ts()} не удалось записать журнал событий: {e}")
        return
    _rotate_events()


def _rotate_events() -> None:
    """Не даём журналу расти бесконечно: сверх лимита оставляем хвост."""
    try:
        lines = EVENTS_LOG.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    if len(lines) <= EVENTS_MAX_LINES:
        return
    try:
        EVENTS_LOG.write_text(
            "\n".join(lines[-EVENTS_KEEP_LINES:]) + "\n", encoding="utf-8")
        print(f"{_ts()} журнал событий обрезан до {EVENTS_KEEP_LINES} строк")
    except OSError as e:
        print(f"{_ts()} не удалось обрезать журнал событий: {e}")


def _grafana_query(cfg: dict, raw_query: str, t_from: int, t_to: int) -> list[tuple[str, list]]:
    payload = json.dumps({
        "from": str(t_from * 1000), "to": str(t_to * 1000),
        "queries": [{
            "refId": "A",
            "datasource": {"type": "vertamedia-clickhouse-datasource", "uid": DS_UID},
            "rawQuery": raw_query,
            "format": "table",
        }],
    }).encode("utf-8")
    req = urllib.request.Request(
        GRAFANA + "/api/ds/query", data=payload,
        headers={"Content-Type": "application/json"},
    )
    login = secret_get(CH_LOGIN)
    password = secret_get(CH_PASSWORD)
    import base64
    req.add_header(
        "Authorization",
        "Basic " + base64.b64encode(f"{login}:{password}".encode()).decode(),
    )
    ctx = ssl.create_default_context()
    last_err = None
    for attempt in range(3):
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=90, context=ctx) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            _QMS.append(round((time.monotonic() - t0) * 1000, 1))
            break
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last_err = e
            time.sleep(2 * (attempt + 1))
    else:
        raise RuntimeError(f"Grafana request failed: {last_err}")
    frames: list[tuple[str, list]] = []
    for frame in body["results"]["A"]["frames"]:
        fields = [f["name"] for f in frame["schema"]["fields"]]
        values = frame["data"]["values"]
        for i, name in enumerate(fields):
            if i < len(values) and values[i]:
                frames.append((name, values[i]))
    return frames


def _rows(frames: list[tuple[str, list]]) -> list[dict]:
    by_name: dict[str, list] = {}
    for name, values in frames:
        by_name[name] = values
    if not by_name:
        return []
    n = max(len(v) for v in by_name.values())
    out = []
    for i in range(n):
        row = {}
        for name, values in by_name.items():
            row[name] = values[i] if i < len(values) else None
        out.append(row)
    return out


def _window_cur(t_from: int, t_to: int, cfg: dict) -> dict:
    """Текущее окно: 2 запроса по провайдерам + 1 объёмный (только cur).

    Base-окно берётся из файлового кэша (_load_snapshot), а не перезапросом:
    полный разбор = 3 запроса вместо 6. Интервалы полуоткрытые [from, to),
    чтобы граничная секунда не учитывалась в двух соседних часах дважды.
    """
    q_rt = (
        "SELECT provider, count() n, avg(runtime) avg_r, max(runtime) max_r, "
        f"quantile(0.95)(runtime) p95 FROM provider.provider_runtime_logs "
        f"WHERE timestamp>=toDateTime({t_from}) AND timestamp<toDateTime({t_to}) "
        "AND area='price' GROUP BY provider HAVING n>=%d" % MIN_PROVIDER_N
    )
    q_err = (
        "SELECT provider, count() n, countIf(statusCode>=500) e FROM provider.provider_logs "
        f"WHERE timestamp>=toDateTime({t_from}) AND timestamp<toDateTime({t_to}) "
        "AND area='price' GROUP BY provider HAVING n>=%d" % MIN_PROVIDER_N
    )
    q_vol = (
        "SELECT count() n, countIf(totalTime>10) slow, "
        "avg(totalTime) avg_t, quantile(0.99)(totalTime) p99 "
        "FROM provider.provider_logs "
        f"WHERE timestamp>=toDateTime({t_from}) AND timestamp<toDateTime({t_to}) "
        "AND area='price'"
    )
    rt = {r["provider"]: r for r in _rows(_grafana_query(cfg, q_rt, t_from, t_to))}
    err = {r["provider"]: r for r in _rows(_grafana_query(cfg, q_err, t_from, t_to))}
    vol = _rows(_grafana_query(cfg, q_vol, t_from, t_to))
    vol = vol[0] if vol else {}
    return {"runtime": rt, "errors": err, "volume": vol}


# Для обратной совместимости: _window(cur)+_window(base) больше не используется
# в main (base берётся из кэша), но оставлена для тестов/диагностики.
def _window(t_from: int, t_to: int, cfg: dict) -> dict:
    return _window_cur(t_from, t_to, cfg)


def _hour_label(ts: int) -> str:
    """Метка ровного часа: '2026-10-01 05:00' (для дедупа почасового разбора)."""
    return datetime.fromtimestamp(ts - ts % 3600).strftime("%Y-%m-%d %H:00")


def _snap_dir() -> Path:
    # Рядом с STATE: в тестах STATE подменён на tmp — снапшоты тоже уйдут в tmp.
    d = STATE.parent / "hourly"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _snapshot_label(ts: int) -> str:
    return datetime.fromtimestamp(ts - ts % 3600).strftime("%Y%m%d-%H")


def _snapshot_path(label: str) -> Path:
    return _snap_dir() / f"{label}.json"


def _save_snapshot(label: str, cur: dict) -> None:
    try:
        _snapshot_path(label).write_text(
            json.dumps(cur, ensure_ascii=False), encoding="utf-8")
        # Чистим старше MAX_SNAPSHOT_HOURS.
        cutoff = time.time() - MAX_SNAPSHOT_HOURS * 3600
        for p in _snap_dir().glob("*.json"):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
            except OSError:
                pass
    except OSError as e:
        print(f"{_ts()} не удалось сохранить снапшот {label}: {e}")


def _load_snapshot(label: str) -> dict | None:
    p = _snapshot_path(label)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict) and "runtime" in data and "errors" in data:
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return None


def _volume_from_matrix(err: dict) -> dict:
    """Объём base-окна без запроса: SUM(n) err-матрицы кэша (slow/avg/p99 нет)."""
    return {"n": sum(int(r.get("n") or 0) for r in err.values()),
            "slow": 0, "avg_t": 0.0, "p99": 0.0}


def _base_for(t_from: int, cfg: dict) -> dict:
    """Base = тот же час сутки назад: из кэша, при промахе — живой запрос."""
    label = _snapshot_label(t_from - SHIFT_SEC)
    snap = _load_snapshot(label)
    if snap is not None:
        vol = snap.get("volume") or _volume_from_matrix(snap.get("errors") or {})
        return {"runtime": snap.get("runtime") or {},
                "errors": snap.get("errors") or {}, "volume": vol}
    cur = _window_cur(t_from - SHIFT_SEC, t_from - SHIFT_SEC + WINDOW_SEC, cfg)
    _save_snapshot(label, cur)
    return cur


def _watchdog_counts(cfg: dict, t_from: int, t_to: int) -> dict:
    """Лёгкий watchdog: 1 запрос без GROUP BY и квантилей (каждые 15 мин)."""
    q = (
        "SELECT count() n, avg(totalTime) avg_t FROM provider.provider_logs "
        f"WHERE timestamp>=toDateTime({t_from}) AND timestamp<toDateTime({t_to}) "
        "AND area='price'"
    )
    rows = _rows(_grafana_query(cfg, q, t_from, t_to))
    return rows[0] if rows else {}


def _watchdog_fires(cur15: dict, base_vol_n: int, cfg: dict) -> bool:
    """Обвал за 15 мин vs¼ часовой нормы сутки назад (с защитой от ночного шума).

    Нет данных (n отсутствует) — не стреляем: отсутствие замера ≠ обвал.
    """
    if not isinstance(cur15, dict) or cur15.get("n") is None:
        return False
    try:
        n = int(cur15.get("n") or 0)
    except (TypeError, ValueError):
        return False
    expected15 = float(base_vol_n or 0) / 4.0
    if expected15 < float(cfg.get("watchdog_floor", 100)):
        return False
    return n < (1.0 - float(cfg.get("volume_drop", 0.7))) * expected15


def _registry_path() -> Path:
    return STATE.parent / "providers_registry.json"


def _load_registry() -> dict:
    p = _registry_path()
    reg: dict = {"updated_day": "", "hours_total": 0, "providers": {}}
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                reg.update(data)
        except (OSError, json.JSONDecodeError):
            pass
    if not isinstance(reg.get("providers"), dict):
        reg["providers"] = {}
    return reg


def _save_registry(reg: dict) -> None:
    try:
        tmp = _registry_path().with_suffix(".json.tmp")
        tmp.write_text(json.dumps(reg, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, _registry_path())
    except OSError as e:
        print(f"{_ts()} не удалось сохранить реестр: {e}")


def _registry_core(reg: dict) -> list[str]:
    """Ядро реестра: присутствие >90% почасовых разборов (стабильный знаменатель)."""
    total = int(reg.get("hours_total") or 0)
    if total <= 0:
        return []
    return sorted(p for p, v in (reg.get("providers") or {}).items()
                  if isinstance(v, dict) and v.get("hours_seen", 0) / total >= 0.9)


def _update_registry_presence(reg: dict, cur: dict, now_s: str) -> dict:
    union = set(cur.get("runtime") or {}) | set(cur.get("errors") or {})
    reg["hours_total"] = int(reg.get("hours_total") or 0) + 1
    prov = reg.setdefault("providers", {})
    for p in union:
        e = prov.setdefault(p, {"first_seen": now_s, "last_seen": now_s,
                                "hours_seen": 0})
        e["last_seen"] = now_s
        e["hours_seen"] = int(e.get("hours_seen") or 0) + 1
    # Выбытие: не видели 30 суток — вычёркиваем (реестр актуализируется сам).
    try:
        cutoff = (datetime.strptime(now_s, "%Y-%m-%d %H:%M:%S")
                  - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
        for p in [k for k, v in prov.items()
                  if isinstance(v, dict) and v.get("last_seen", "") < cutoff]:
            del prov[p]
    except ValueError:
        pass
    return reg


def _seed_registry_from_csv(reg: dict, now_s: str) -> dict:
    """Первичный сид ядра из providers_active.csv (если файл доступен)."""
    csv_path = Path.home() / "providers_active.csv"
    if not csv_path.exists():
        return reg
    try:
        import csv as _csv
        rows = None
        for enc in ("utf-16", "utf-8-sig", "utf-8"):
            try:
                with csv_path.open(encoding=enc) as f:
                    rows = list(_csv.DictReader(f))
                break
            except (UnicodeError, UnicodeDecodeError):
                continue
        if not rows:
            return reg
        prov = reg.setdefault("providers", {})
        for r in rows:
            name = (r.get("name") or "").strip()
            if name and name not in prov:
                prov[name] = {"first_seen": now_s, "last_seen": now_s,
                              "hours_seen": 0}
        print(f"{_ts()} реестр: сид из CSV, всего {len(prov)}")
    except OSError as e:
        print(f"{_ts()} реестр: CSV не прочитан: {e}")
    return reg


def _refresh_registry_if_due(reg: dict, cfg: dict, now_s: str) -> dict:
    """Ночной refresh (по умолчанию 03:00): 2 лёгких GROUP BY за 24ч, без часовой
    размерности — тяжёлые toStartOfHour-запросы на недели рвут SSL/таймауты."""
    try:
        today = now_s[:10]
        if reg.get("updated_day") == today:
            return reg
        if datetime.now().hour != int(cfg.get("registry_refresh_hour", 3)):
            return reg
        now = int(time.time())
        r_from, r_to = now - 86400, now
        seen: set[str] = set()
        for table in ("provider.provider_logs", "provider.provider_runtime_logs"):
            q = (f"SELECT provider FROM {table} "
                 f"WHERE timestamp>=toDateTime({r_from}) AND timestamp<toDateTime({r_to}) "
                 "AND area='price' GROUP BY provider")
            for r in _rows(_grafana_query(cfg, q, r_from, r_to)):
                seen.add(str(r["provider"]))
        if not seen:
            return reg
        prov = reg.setdefault("providers", {})
        for p in seen:
            e = prov.setdefault(p, {"first_seen": now_s, "last_seen": now_s,
                                    "hours_seen": 0})
            e["last_seen"] = now_s
        reg["updated_day"] = today
        print(f"{_ts()} реестр: refresh, активных за сутки {len(seen)}, "
              f"всего {len(prov)}")
    except Exception as e:
        print(f"{_ts()} реестр: refresh пропущен: {str(e)[:120]}")
    return reg


def _provider_trend(cfg: dict, t_from: int, t_to: int, provider: str, metric: str) -> list:
    """Значения по 10-мин бакетам окна для одного провайдера.

    metric='runtime' — среднее время проценки (provider_runtime_logs);
    metric='errors'  — доля ответов 500+ в % (provider_logs).
    Точечный запрос по конкретному провайдеру — не грузит весь пул.
    """
    esc = provider.replace("'", "''")
    if metric == "errors":
        q = (
            "SELECT intDiv(toUInt32(timestamp) - %d, 600) b, "
            "count() n, countIf(statusCode>=500) e "
            "FROM provider.provider_logs "
            f"WHERE timestamp>=toDateTime({t_from}) AND timestamp<toDateTime({t_to}) "
            f"AND area='price' AND provider='{esc}' "
            "GROUP BY b ORDER BY b" % (t_from)
        )
    else:
        q = (
            "SELECT intDiv(toUInt32(timestamp) - %d, 600) b, avg(runtime) avg_r "
            "FROM provider.provider_runtime_logs "
            f"WHERE timestamp>=toDateTime({t_from}) AND timestamp<toDateTime({t_to}) "
            f"AND area='price' AND provider='{esc}' "
            "GROUP BY b ORDER BY b" % (t_from)
        )
    n_buckets = max((t_to - t_from) // 600, 1)
    buckets: list = [None] * n_buckets
    for row in _rows(_grafana_query(cfg, q, t_from, t_to)):
        b = int(row["b"])
        if 0 <= b < n_buckets:
            if metric == "errors":
                n = int(row["n"]) or 0
                e = int(row["e"]) or 0
                buckets[b] = round(100.0 * e / n, 1) if n else None
            else:
                buckets[b] = round(float(row["avg_r"]), 1)
    return buckets


def _attach_trends(cfg: dict, det: dict, t_from: int, t_to: int) -> None:
    """Загружает 10-мин тренды для аномальных провайдеров (для sparkline).

    Точечные запросы, по одному на провайдера, не более TREND_MAX_PROVIDERS
    на метрику; сбои Grafana не ломают инцидент — тренды просто не выводятся.
    Кэш за запуск: эскалация того же окна запросы не повторяет.
    """
    for r in det.get("runtime", [])[:TREND_MAX_PROVIDERS]:
        key = (t_from, t_to, r["provider"], "runtime")
        if key in _TREND_CACHE:
            r["trend"] = _TREND_CACHE[key]
            continue
        try:
            r["trend"] = _TREND_CACHE[key] = _provider_trend(
                cfg, t_from, t_to, r["provider"], "runtime")
        except Exception:
            r["trend"] = []
    for e in det.get("errors", [])[:TREND_MAX_PROVIDERS]:
        key = (t_from, t_to, e["provider"], "errors")
        if key in _TREND_CACHE:
            e["trend"] = _TREND_CACHE[key]
            continue
        try:
            e["trend"] = _TREND_CACHE[key] = _provider_trend(
                cfg, t_from, t_to, e["provider"], "errors")
        except Exception:
            e["trend"] = []


def _sparkline(avg_list: list) -> str:
    """Текстовая полоска 8 уровней (▁▂▃▅▆█) по средним бакетам (None→пропуск)."""
    bars = "\u2581\u2582\u2583\u2585\u2586\u2587\u2588"
    vals = [v for v in avg_list if v is not None]
    if not vals:
        return "\u00b7"  # ·
    lo, hi = min(vals), max(vals)
    span = hi - lo
    out = []
    for v in avg_list:
        if v is None:
            out.append("\u00a0")  # NBSP — пропуск бакета
            continue
        if span == 0:
            out.append(bars[3])
        else:
            out.append(bars[int((v - lo) / span * (len(bars) - 1))])
    return "".join(out)


def _detect(cur: dict, base: dict, cfg: dict) -> dict:
    factor = cfg["increase_factor"]
    res = {"runtime": [], "errors": [], "volume": {}, "suppressed": {}}

    for provider, r in sorted(cur["runtime"].items(), key=lambda kv: -kv[1]["avg_r"]):
        b = base["runtime"].get(provider)
        if not b or b["avg_r"] <= 0:
            continue
        if r["avg_r"] >= cfg["runtime_abs_sec"] and r["avg_r"] >= b["avg_r"] * factor:
            res["runtime"].append({
                "provider": provider,
                "cur": round(float(r["avg_r"]), 1),
                "base": round(float(b["avg_r"]), 1),
                "p95": round(float(r.get("p95") or 0), 1),
                "ratio": round(float(r["avg_r"]) / float(b["avg_r"]), 1),
                "n": int(r["n"]),
            })

    for provider, r in sorted(cur["errors"].items(), key=lambda kv: -kv[1]["e"]):
        base_n = base["errors"].get(provider, {}).get("n", 0)
        base_e = base["errors"].get(provider, {}).get("e", 0)
        if not base_n or base_e / base_n <= 0:
            continue
        cur_pct = 100.0 * int(r["e"]) / int(r["n"])
        base_pct = 100.0 * int(base_e) / int(base_n)
        if cur_pct >= cfg["errors_abs_pct"] and cur_pct >= base_pct * factor:
            res["errors"].append({
                "provider": provider,
                "pct": round(cur_pct, 1),
                "base_pct": round(base_pct, 1),
                "n": int(r["n"]),
            })

    cv, bv = cur["volume"], base["volume"]
    if cv and bv and bv.get("n"):
        drop_ratio = float(cv["n"]) / float(bv["n"])
        if drop_ratio < (1.0 - cfg["volume_drop"]):
            res["volume"] = {
                "cur": int(cv["n"]),
                "base": int(bv["n"]),
                "ratio": round(drop_ratio, 2),
                "slow": int(cv.get("slow") or 0),
                "avg": round(float(cv.get("avg_t") or 0), 2),
                "p99": round(float(cv.get("p99") or 0), 2),
            }

    # Пороги числа поставщиков: локальный сбой одного поставщика — не инцидент.
    # Подавленные сигналы сохраняем целиком, чтобы решение было видно в журнале
    # событий, а тихий ярус мог построить текст и применить порог тяжести.
    for key, cfg_key in (("runtime", "min_runtime_providers"),
                            ("errors", "min_error_providers")):
        minimum = int(cfg[cfg_key])
        if len(res[key]) < minimum:
            if res[key]:
                res["suppressed"][key] = {
                    "n": len(res[key]),
                    "min": minimum,
                    "providers": [r["provider"] for r in res[key]],
                    "entries": [dict(r) for r in res[key]],
                }
            res[key] = []
    return res


RU_MONTHS_GEN = ("января", "февраля", "марта", "апреля", "мая", "июня",
                  "июля", "августа", "сентября", "октября", "ноября", "декабря")


def _format_dt(dt: datetime) -> str:
    """Человеческая дата: '1 октября 05:03 МСК' (год — только если не текущий)."""
    if dt.year != datetime.now().year:
        return f"{dt.day} {RU_MONTHS_GEN[dt.month - 1]} {dt.year} {dt:%H:%M} МСК"
    return f"{dt.day} {RU_MONTHS_GEN[dt.month - 1]} {dt:%H:%M} МСК"


def _timepoint(ts: int) -> str:
    return _format_dt(datetime.fromtimestamp(ts))


def _format_window(t_from: int, t_to: int) -> str:
    """Период одной строкой, дата один раз если день общий.

    Один день:   '1 октября 05:03–06:03 МСК'
    Разные дни:  '30 сентября 23:00 – 1 октября 00:00 МСК'
    Год добавляется, если окно не в текущем году.
    """
    f = datetime.fromtimestamp(t_from)
    t = datetime.fromtimestamp(t_to)
    now_y = datetime.now().year
    need_year = f.year != now_y or t.year != now_y or f.year != t.year

    def _d(dt: datetime) -> str:
        if need_year:
            return f"{dt.day} {RU_MONTHS_GEN[dt.month - 1]} {dt.year} {dt:%H:%M}"
        return f"{dt.day} {RU_MONTHS_GEN[dt.month - 1]} {dt:%H:%M}"

    if f.date() == t.date():
        return f"{_d(f)}–{t:%H:%M} МСК"
    return f"{_d(f)} – {_d(t)} МСК"


def _format_since(s: str) -> str:
    """'2026-09-30 08:00:00' → '30 сентября 08:00 МСК'; при ошибке — как есть."""
    try:
        return _format_dt(datetime.strptime(s, "%Y-%m-%d %H:%M:%S"))
    except (ValueError, TypeError):
        return s


def _fmt_int(n) -> str:
    """Форматирует целое с разделителем тысяч (1356211 → '1 356 211')."""
    try:
        return f"{int(n):,}".replace(",", " ")
    except (TypeError, ValueError):
        return str(n)


def _plural(n, one: str, few: str, many: str) -> str:
    """Склонение существительного по количеству (1 поставщик, 2 поставщика, 5 поставщиков)."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return few
    return many


def _num(x) -> str:
    """Число без лишних нулей: 25.6 → '25.6', 50.0 → '50', 47.0 → '47'."""
    try:
        f = float(x)
    except (TypeError, ValueError):
        return str(x)
    return str(int(f)) if f == int(f) else str(round(f, 1))


def _grafana_link(t_from: int, t_to: int, panel: int) -> str:
    return (f"{GRAFANA}/d/{DASH_UID}/provider-logs?"
            f"orgId=1&from={t_from * 1000}&to={t_to * 1000}&viewPanel={panel}")


def _link(label: str, url: str) -> str:
    """Ссылка-анкор нейтральной разметкой [[текст|url]] (рендер — в notify)."""
    return f"[[{label}|{url}]]"


def _dashboard_links(t_from: int, t_to: int) -> list[str]:
    """Одна строка со ссылками (компактнее двух отдельных строк)."""
    return [" · ".join([
        _link("График времени", _grafana_link(t_from, t_to, 25)),
        _link("График ошибок", _grafana_link(t_from, t_to, 27)),
    ])]


def _notify(text: str, title: str) -> None:
    errors = []
    for name, res in notify_all(title, text).items():
        if res == "ok":
            print(f"{_ts()} delivered via {name}")
        else:
            errors.append(f"{name}: {res[:120]}")
            print(f"{_ts()} channel {name} failed: {res}")
    if errors:
        _write_fallback(f"{text}\n(channels: {'; '.join(errors)})")


def _write_fallback(text: str) -> None:
    log_path = Path(os.environ.get(
        "ALERTS_LOG",
        str(Path.home() / "Work/ts-b24/data/alerts.log"),
    ))
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as f:
        f.write(f"{_ts()} pricing-alert: {render_plain(text)}\n")


def _runs_phase2(cur_from: int, cur_to: int,
                 provider: str | None = None) -> tuple[list[str], float]:
    """MySQL-скан сайтов. provider — только таймауты этого поставщика
    (wl_provider) с доменом сайта; без provider — общий формат по БД."""
    try:
        out = Path(tempfile.gettempdir()) / f"pricing_degradation_{int(time.time())}.csv"
        cmd = [sys.executable or "python3", str(PHASE2),
               "--cur-from", datetime.fromtimestamp(cur_from).strftime("%Y-%m-%d %H:%M:%S"),
               "--cur-to", datetime.fromtimestamp(cur_to).strftime("%Y-%m-%d %H:%M:%S"),
               "--out", str(out)]
        if provider is not None:
            cmd += ["--provider", provider]
        subprocess.run(
            cmd,
            capture_output=True, text=True, timeout=600,
            cwd=str(REPO),
        )
        import csv as _csv
        if not out.exists():
            return [], 0.0
        lines = []
        with out.open(newline="", encoding="utf-8") as f:
            reader = _csv.DictReader(f)
            timeouts = [r for r in reader if r["METRIC"] == "timeouts"]
            for r in sorted(timeouts, key=lambda r: -float(r["DELTA"]))[:MAX_SITES_IN_MSG]:
                if provider is not None:
                    site = (r.get("SITE") or "").strip() or r["DATABASE"]
                    lines.append(f"• **{site}** ({r['DATABASE']}) — "
                                 f"×{float(r['DELTA']):.0f} к норме, "
                                 f"{float(r['CURRENT']):.0f}/ч")
                else:
                    lines.append(f"• **{r['DATABASE']}** — "
                                 f"×{float(r['DELTA']):.0f} к норме, "
                                 f"{float(r['CURRENT']):.0f}/ч")
            if timeouts:
                top_to = float(max(timeouts, key=lambda r: float(r["DELTA"]))["DELTA"])
            else:
                top_to = 0.0
    except Exception as e:
        lines = [f"• MySQL-скан не отработал: {str(e)[:100]}"]
        top_to = 0.0
    return lines, top_to


def _single_site_sections(names: list[str], cfg: dict,
                          t_from: int, t_to: int) -> list[str]:
    """Секции 'Влияние на поиск' по первым двум поставщикам (cap ради нагрузки).

    Основной путь — ClickHouse service.provider_requests (2 лёгких запроса
    на поставщика: текущий час + тот же час вчера, GROUP BY projectId).
    Запасной — MySQL-скан --provider (только если ClickHouse упал, не если пуст).
    """
    out: list[str] = []
    for p in names[:2]:
        try:
            rows = _ch_provider_sites(cfg, p, t_from, t_to)
        except Exception as e:
            print(f"{_ts()} сайты {p}: ClickHouse недоступен "
                  f"({str(e)[:100]}), fallback MySQL")
            rows = []
            lines, _ = _runs_phase2(t_from, t_to, provider=p)
            if lines:
                out.append(f"**Влияние на поиск** · {p}")
                out.extend(lines)
            continue
        if not rows:
            continue
        out.append(f"**Влияние на поиск** · {p}")
        out.extend(rows)
    return out


def _project_sites() -> dict[str, str]:
    """projectId → домен из admin-кэша портала Projects (без сети, файл уже есть)."""
    try:
        data = json.loads((REPO / "logs" / "prj_admin_projects.json")
                          .read_text(encoding="utf-8"))
        projects = data.get("projects") if isinstance(data, dict) else []
        return {str(x["id"]): str(x.get("name") or "") for x in projects
                if isinstance(x, dict) and x.get("id") is not None
                and x.get("name")}
    except (OSError, json.JSONDecodeError, AttributeError):
        return {}


def _ch_provider_sites(cfg: dict, provider: str,
                       t_from: int, t_to: int) -> list[str]:
    """Сайты поставщика из service.provider_requests: ошибки + секунды.

    2 лёгких запроса (cur + base, GROUP BY projectId, с фильтром партиции
    Date — без него таблица сканируется минутами). projectId → домен через
    admin-кэш; неизвестные — как #id.
    """
    esc = provider.replace("'", "''")
    b_from, b_to = t_from - SHIFT_SEC, t_to - SHIFT_SEC

    def _q(a: int, b: int) -> dict[str, dict]:
        q = ("SELECT projectId, count() n, countIf(error!='') e, "
             "avg(runtime) avg_r FROM service.provider_requests "
             f"WHERE Date>=toDate({a}) AND Date<=toDate({b}) "
             f"AND timestamp>=toDateTime({a}) AND timestamp<toDateTime({b}) "
             f"AND provider='{esc}' GROUP BY projectId")
        return {str(r["projectId"]): {"n": int(r["n"]),
                                      "e": int(r["e"] or 0),
                                      "avg": float(r["avg_r"] or 0)}
                for r in _rows(_grafana_query(cfg, q, a, b))}

    cur, base = _q(t_from, t_to), _q(b_from, b_to)
    hours = max((t_to - t_from) / 3600, 0.001)
    sites = _project_sites()
    hits = []
    for pid, c in cur.items():
        if int(c["n"]) < MIN_PROVIDER_N:
            continue
        b = base.get(pid, {})
        cur_rate = float(c["e"]) / hours
        base_rate = float(b.get("e", 0)) / hours
        err_delta = (cur_rate / base_rate) if base_rate > 0 else (
            float("inf") if cur_rate >= 3 else 0.0)
        avg_delta = float(c["avg"]) - float(b.get("avg", 0) or 0)
        if not (cur_rate >= 3 and err_delta >= 2.0) and avg_delta < 5.0:
            continue
        name = sites.get(pid, f"#{pid}")
        if base_rate > 0:
            err_txt = (f"ошибок {_fmt_int(cur_rate)}/ч "
                       f"(норма {_fmt_int(base_rate)}/ч)")
        else:
            err_txt = f"ошибок {_fmt_int(cur_rate)}/ч (новое)"
        hits.append((err_delta if err_delta != float("inf") else 1e9,
                     avg_delta,
                     f"• **{name}** — {err_txt}, среднее {_num(c['avg'])} с "
                     f"(норма {_num(b.get('avg') or 0)} с)"))
    hits.sort(key=lambda h: (-h[0], -h[1]))
    return [h[2] for h in hits[:MAX_SITES_IN_MSG]]


def _build_message(det: dict, cfg: dict, t_from: int, t_to: int,
                   top_timeouts: float = 0.0, headline: str | None = None,
                   site_lines: list[str] | None = None) -> str:
    """Текст глобального инцидента: заголовок → итог → секции → ссылки.

    site_lines — строки таймаутов на БД (идут последней секцией перед ссылками).
    """
    if headline is None:
        headline = (f"\U000026a0\ufe0f **Веб-проценка замедлилась** · "
                    f"{_format_window(t_from, t_to)}")
    lines = [headline]
    summary = []
    if det["runtime"]:
        n = len(det["runtime"])
        worst = max(det["runtime"], key=lambda r: r["ratio"])
        summary.append(f"{n} {_plural(n, 'поставщик', 'поставщика', 'поставщиков')} "
                       f"медленнее нормы до **×{_num(worst['ratio'])}** "
                       f"({_num(worst['cur'])} с вместо {_num(worst['base'])} с)")
    if det["errors"]:
        n = len(det["errors"])
        worst_e = max(det["errors"], key=lambda e: e["pct"])
        summary.append(f"у {n} {_plural(n, 'поставщика', 'поставщиков', 'поставщиков')} "
                       f"ошибки 500+ до **{_num(worst_e['pct'])}%** "
                       f"(норма {_num(worst_e['base_pct'])}%)")
    if det["volume"]:
        v = det["volume"]
        summary.append(f"объём запросов упал до **×{_num(v['ratio'])}**")
    if top_timeouts > 0:
        summary.append(f"на БД до {top_timeouts:.0f} таймаутов/ч")
    if summary:
        lines += ["", "**Итог:** " + ", ".join(summary)]

    if det["runtime"]:
        lines += ["", "**Медленные поставщики** (норма — сутки назад)"]
        for r in det["runtime"][:MAX_PROVIDERS_IN_MSG]:
            sp = _sparkline(r.get("trend") or []) if r.get("trend") else ""
            sp_txt = f" {sp}" if sp else ""
            lines.append(f"• **{r['provider']}** — {_num(r['cur'])} с, "
                         f"норма {_num(r['base'])} с, p95 {_num(r['p95'])} с, "
                         f"**×{_num(r['ratio'])}**{sp_txt}")
    if det["errors"]:
        lines += ["", "**Ошибки 500+**"]
        for e in det["errors"][:MAX_PROVIDERS_IN_MSG]:
            err_sp = _sparkline(e.get("trend") or []) if e.get("trend") else ""
            err_sp_txt = f" {err_sp}" if err_sp else ""
            lines.append(f"• **{e['provider']}** — **{_num(e['pct'])}%** ошибочных, "
                         f"норма {_num(e['base_pct'])}%{err_sp_txt}")
    if det["volume"]:
        v = det["volume"]
        lines += ["", "**Объём запросов**",
                  f"{_fmt_int(v['cur'])}/ч против {_fmt_int(v['base'])} "
                  f"(×{_num(v['ratio'])}); среднее {_num(v['avg'])} с, "
                  f"p99 {_num(v['p99'])} с, дольше 10 с: {_fmt_int(v['slow'])}"]
    if site_lines:
        lines += ["", "**Таймауты на БД** (× к норме)", *site_lines]
    lines += ["", *_dashboard_links(t_from, t_to)]
    return "\n".join(lines)


def _build_recovery_message(cur: dict, base: dict, cfg: dict,
                            t_from: int, t_to: int) -> str:
    """Краткая сводка за восстановившееся (текущее, нормальное) окно.

    Период выводится как «с норм. проценкой» — читается как подтверждение,
    что возврат к норме произошёл и метрики в порядке.
    """
    lines = [f"\U00002705 **Веб-проценка восстановлена** · "
             f"{_format_window(t_from, t_to)}"]
    rows = []
    cv, bv = cur["volume"], base["volume"]
    if cv and bv and bv.get("n"):
        rows.append(f"{_fmt_int(cv['n'])} запросов/ч "
                    f"(эталон {_fmt_int(bv['n'])})")
        rows.append(f"среднее {_num(cv.get('avg_t'))} с "
                    f"(эталон {_num(bv.get('avg_t'))} с)")
        if cv.get("p99"):
            rows.append(f"p99 {_num(cv['p99'])} с")

    # среднее по всем runtime-провайдерам (без лимита)
    rt = cur["runtime"]
    if rt:
        avg_all = sum(float(r["avg_r"]) for r in rt.values()) / len(rt)
        base_rt = base["runtime"]
        base_avg = (sum(float(r["avg_r"]) for r in base_rt.values()) / len(base_rt)
                    if base_rt else 0.0)
        n = len(rt)
        rows.append(f"{_fmt_int(n)} {_plural(n, 'поставщик', 'поставщика', 'поставщиков')}"
                    f", среднее по ним {_num(avg_all)} с "
                    f"(эталон {_num(base_avg)} с)")

    err_cur = cur["errors"]
    if err_cur:
        tot_n = sum(int(r["n"]) for r in err_cur.values())
        tot_e = sum(int(r["e"]) for r in err_cur.values())
        if tot_n:
            rows.append(f"ошибки 500+ **{_num(100.0 * tot_e / tot_n)}%**")

    if rows:
        lines += ["", "**Итог:** " + " · ".join(rows)]
    lines += ["", *_dashboard_links(t_from, t_to)]
    return "\n".join(lines)


def _build_single_message(det: dict, cfg: dict, t_from: int, t_to: int,
                          providers: list[str], eligible: int,
                          headline: str | None = None,
                          active_now: int | None = None,
                          site_sections: list[str] | None = None) -> str:
    """Сообщение тихого яруса: один поставщик деградировал, глобальной деградации нет.

    Заголовок намеренно не похож на глобальный «Веб-проценка замедлилась»,
    иначе получатель не отличит локальный сбой от инцидента.
    eligible — число поставщиков под наблюдением (стабильный знаменатель); active_now —
    активных в текущем часе (честный срез). Без реестра — старый текст.
    site_sections — строки «Влияние на поиск» (None = без секции).
    """
    if headline is None:
        if len(providers) == 1:
            subject = "Отдельный поставщик деградировал"
        else:
            subject = "Поставщики деградировали"
        headline = (f"\U000026a0\ufe0f **{subject}** · "
                    f"{_format_window(t_from, t_to)}")
    lines = [headline, ""]
    sup = det.get("suppressed") or {}

    for e in (sup.get("errors", {}).get("entries") or []):
        if e["provider"] not in providers:
            continue
        lines.append(f"• **{e['provider']}** — **{_num(e['pct'])}%** ошибочных, "
                     f"норма {_num(e['base_pct'])}%")
    for r in (sup.get("runtime", {}).get("entries") or []):
        if r["provider"] not in providers:
            continue
        lines.append(f"• **{r['provider']}** — {_num(r['cur'])} с, "
                     f"норма {_num(r['base'])} с, p95 {_num(r['p95'])} с, "
                     f"**×{_num(r['ratio'])}**")

    lines.append("")
    if active_now is None:
        lines.append(f"**Не глобальная деградация:** {len(providers)} из "
                     f"{_fmt_int(eligible)} поставщиков на грани.")
    else:
        lines.append(f"**Не глобальная деградация:** {len(providers)} из "
                     f"{_fmt_int(eligible)} поставщиков под наблюдением, "
                     f"активных в этом часе — {_fmt_int(active_now)}.")
    if site_sections is not None:
        lines.append("")
        if site_sections:
            lines.extend(site_sections)
        else:
            names = ", ".join(providers) if providers else "—"
            lines.append(f"**Влияние на поиск** · следов {names} на сайтах "
                         f"не найдено.")
    lines += ["", *_dashboard_links(t_from, t_to)]
    return "\n".join(lines)


def _build_single_recovery_message(t_from: int, t_to: int,
                                   providers: list[str]) -> str:
    names = ", ".join(f"**{p}**" for p in providers) if providers else "—"
    return "\n".join([
        f"\U00002705 **Поставщик восстановлен** · {_format_window(t_from, t_to)}",
        "",
        f"Вернулся к норме: {names}",
        "",
        *_dashboard_links(t_from, t_to),
    ])


def _single_hits(det: dict, cfg: dict) -> list[str]:
    """Имена поставщиков, прошедших порог тяжести для тихого яруса.

    Порог строже базового: поставщик уже прошёл increase_factor и абсолютный
    порог (errors_abs_pct / runtime_abs_sec), здесь добавляется свой уровень.
    """
    err_bar = float(cfg["single_provider_error_pct"])
    rt_bar = float(cfg["single_provider_runtime_sec"])
    names: list[str] = []
    sup = det.get("suppressed") or {}
    for e in (sup.get("errors", {}).get("entries") or []):
        if float(e.get("pct") or 0) >= err_bar and e["provider"] not in names:
            names.append(e["provider"])
    for r in (sup.get("runtime", {}).get("entries") or []):
        if float(r.get("cur") or 0) >= rt_bar and r["provider"] not in names:
            names.append(r["provider"])
    return names


def _handle_single(cur: dict, base: dict, det: dict, cfg: dict,
                   t_from: int, t_to: int, state: dict,
                   now_s: str, reg: dict | None = None,
                   quiet: bool = False) -> tuple[str | None, dict]:
    """Тихий ярус: сбои ниже порога числа поставщиков (по умолчанию один).

    Троттлинг общий на все одиночные сбои: молчим single_provider_every_hours
    с последнего сообщения, затем присылаем одно накопленное. Восстановление
    присылаем ровно один раз на эпизод.

    quiet=True (режим --collect-only для дайджеста 3×/сутки): решение и патч
    состояния вычисляются как обычно (троттлинг-часы тикают), но _notify не
    вызывается — текст уйдёт в ближайшей сводке pricing_digest.py.

    Возвращает (решение для журнала, патч состояния). Пустое решение означает,
    что одиночных сбоев не было и сообщать не о чем.
    """
    names = _single_hits(det, cfg)
    max_n = int(cfg["single_provider_max_n"])
    if max_n > 0 and len(names) > max_n:
        # Поставщиков больше, чем допускает тихий ярус. Это не восстановление:
        # состояние открытого эпизода не трогаем, просто выходим.
        return None, {}
    if not names:
        if state.get("single_active"):
            if not quiet:
                _notify(_build_single_recovery_message(
                    t_from, t_to, state.get("single_providers") or []),
                    "pricing-alert: поставщик восстановлен")
            print(f"{_ts()} одиночный сбой закрыт: "
                  f"{', '.join(state.get('single_providers') or []) or '-'}")
            return "single_provider_recovery", {
                "single_active": False, "single_since": "",
                "single_providers": []}
        return None, {}

    last = state.get("single_last_notify") or ""
    elapsed = None
    if last:
        try:
            elapsed = (datetime.now() - datetime.strptime(
                last, "%Y-%m-%d %H:%M:%S")).total_seconds()
        except ValueError:
            elapsed = None
    every = float(cfg["single_provider_every_hours"])
    if elapsed is not None and elapsed < every * 3600:
        # Троттлинг сквозной: считаем от последнего СООБЩЕНИЯ, независимо от
        # того, был ли эпизод к этому моменту закрыт. Иначе чередование
        # «упал → восстановился» даёт уведомление в каждом коротком эпизоде.
        print(f"{_ts()} одиночный сбой, тишина: {', '.join(names)}")
        return "single_provider_silent", {}

    eligible = max(len(cur.get("errors") or {}), len(cur.get("runtime") or {}))
    active_now: int | None = None
    if reg is not None:
        core = _registry_core(reg)
        if core:
            eligible = len(core)
            active_now = len(set(cur.get("runtime") or {})
                             | set(cur.get("errors") or {}))
    headline = None
    if state.get("single_active"):
        hours = int(elapsed // 3600) if elapsed is not None else 0
        headline = (f"\U000026a0\ufe0f **Отдельный поставщик деградирует уже {hours} ч** "
                    f"· {_format_window(t_from, t_to)}")
    if quiet:
        # Дорогие site-секции (ClickHouse/MySQL) для несентого сообщения не
        # нужны: дайджест агрегирует журнал без них. Троттлинг-патч ниже тот же.
        print(f"{_ts()} одиночный сбой, в дайджест: {', '.join(names)}")
    else:
        site_sections = (_single_site_sections(names, cfg, t_from, t_to)
                         if cfg.get("single_provider_sites", True) else None)
        _notify(_build_single_message(det, cfg, t_from, t_to, names, eligible,
                                      headline, active_now, site_sections),
                "pricing-alert: поставщик деградировал")
    print(f"{_ts()} ОДИНОЧНЫЙ СБОЙ: {', '.join(names)}")
    return "single_provider", {
        "single_active": True,
        "single_since": state.get("single_since") or now_s,
        "single_last_notify": now_s,
        "single_providers": names,
    }


def _analyze(cur_from: int, cur_to: int, cfg: dict, state: dict,
             now_s: str, reg: dict, full_label: str | None,
             snap_label: str | None, quiet: bool = False) -> int:
    """Полный разбор окна: base из кэша, детект, single/incident/escalation.

    full_label — метка ровного часа для дедупа (None = скользящий разбор,
    метку не трогаем); snap_label — сохранить cur-снапшот + presence реестра.
    quiet=True (--collect-only): журнал/state как обычно, но отправляется
    только старт глобального инцидента (если digest_critical_immediate);
    эскалации, single и восстановления уходят в дайджест без _notify.
    """
    print(f"{_ts()} окно {_format_window(cur_from, cur_to)} "
          f"(эталон {_format_dt(datetime.fromtimestamp(cur_from - SHIFT_SEC))})")
    cur = _window_cur(cur_from, cur_to, cfg)
    base = _base_for(cur_from, cfg)
    det = _detect(cur, base, cfg)
    is_abnormal = bool(det["runtime"] or det["errors"] or det["volume"])

    if snap_label is not None:
        _save_snapshot(snap_label, cur)
        _save_registry(_update_registry_presence(reg, cur, now_s))

    if not is_abnormal:
        single_decision, single_patch = None, {}
        if cfg["single_provider_notify"]:
            single_decision, single_patch = _handle_single(
                cur, base, det, cfg, cur_from, cur_to, state, now_s, reg,
                quiet=quiet)
        if state.get("active"):
            if not quiet:
                body = _build_recovery_message(cur, base, cfg, cur_from, cur_to)
                _notify(body, "pricing-alert: восстановлено")
            else:
                print(f"{_ts()} восстановление, в дайджест")
        patch = {"active": False, "active_since": "", "last_notify": "",
                 "alerted_hours": 0, **single_patch}
        if full_label is not None:
            patch["last_full_hour"] = full_label
        _save_state({**state, **patch})
        decision = "recovery" if state.get("active") else "normal"
        if single_decision:
            decision = (single_decision if decision == "normal"
                        else f"{decision}+{single_decision}")
        _log_event(decision, cur, base, det, cfg, cur_from, cur_to)
        print(f"{_ts()} норма")
        return 0

    if not state.get("active"):
        # В режиме коллектора старт инцидента шлётся только если включён
        # digest_critical_immediate; иначе он уходит в сводку (журнал) и
        # дорогие запросы (MySQL-скан, тренды) не выполняются.
        send_now = (not quiet) or bool(cfg["digest_critical_immediate"])
        if send_now and (det["runtime"] or det["errors"]):
            site_lines, top_to = _runs_phase2(cur_from, cur_to)
        else:
            site_lines, top_to = [], 0.0
        if send_now:
            _attach_trends(cfg, det, cur_from, cur_to)
            lines = _build_message(det, cfg, cur_from, cur_to, top_to,
                                   site_lines=site_lines)
            _notify(lines, "pricing-alert: проценка замедлилась")
        else:
            print(f"{_ts()} инцидент стартовал, в дайджест")
        patch = {"active": True, "active_since": now_s, "last_notify": now_s,
                 "alerted_hours": 0}
        if full_label is not None:
            patch["last_full_hour"] = full_label
        _save_state({**state, **patch})
        _log_event("incident", cur, base, det, cfg, cur_from, cur_to)
        print(f"{_ts()} ИНЦИДЕНТ: {len(det['runtime'])} runtime, "
              f"{len(det['errors'])} errors, volume={bool(det['volume'])}")
        return 0

    hours = int((datetime.now() - datetime.strptime(
        state["active_since"], "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600)
    escalate_every = float(cfg["escalate_every_hours"])
    last = datetime.strptime(state["last_notify"], "%Y-%m-%d %H:%M:%S")
    escalated = False
    if quiet:
        # Дайджест-режим: эскалации не шлём, last_notify не двигаем (иначе
        # троттлинг съест свежесть для ручного режима). Решение для журнала —
        # ongoing, детали уже в signals/suppressed записи.
        _log_event("ongoing", cur, base, det, cfg, cur_from, cur_to)
        print(f"{_ts()} продолжается (часов: {hours}), в дайджест")
        return 0
    if hours >= 1 and (datetime.now() - last).total_seconds() >= escalate_every * 3600:
        _attach_trends(cfg, det, cur_from, cur_to)
        headline = (f"\U000026a0\ufe0f **Веб-проценка замедлена уже {hours} ч** "
                    f"· с {_format_since(state['active_since'])}")
        body = _build_message(det, cfg, cur_from, cur_to,
                              top_timeouts=0.0, headline=headline)
        _notify(body, "pricing-alert: инцидент продолжается")
        _save_state({**state, "last_notify": now_s, "alerted_hours": hours})
        escalated = True
    _log_event("escalation" if escalated else "ongoing",
               cur, base, det, cfg, cur_from, cur_to)
    print(f"{_ts()} продолжается (часов: {hours})")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Гибридный график (нагрузка на ClickHouse снижена ~5×):

    - открытый инцидент → полный скользящий разбор каждые 15 мин (свежесть
      эскалации важнее экономии; инциденты редки);
    - новый завершённый ровный час → полный разбор [H-1ч, H], base из файлового
      кэша (вчерашний cur), дедуп по метке часа в state;
    - иначе → watchdog: 1 лёгкий запрос без GROUP BY/квантилей; при обвале —
      досрочный полный разбор скользящего часа.

    --collect-only: режим коллектора для дайджеста 3×/сутки (09/15/21 МСК):
    журнал/state пишутся как обычно, но отправляется только старт глобального
    инцидента (если digest_critical_immediate); эскалации, single и
    восстановления копятся в events.jsonl для pricing_digest.py.
    """
    import argparse
    ap = argparse.ArgumentParser(description="Мониторинг веб-проценки.")
    ap.add_argument("--collect-only", action="store_true",
                    help="только сбор журнала/state, без спама (для дайджеста)")
    args, _ = ap.parse_known_args(argv if argv is not None else sys.argv[1:])
    quiet = bool(args.collect_only)
    _QMS.clear()
    _TREND_CACHE.clear()
    cfg = _load_config()
    now = int(time.time())
    state = _load_state()
    now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    reg = _load_registry()
    if not reg.get("providers"):
        reg = _seed_registry_from_csv(reg, now_s)
    reg = _refresh_registry_if_due(reg, cfg, now_s)
    _save_registry(reg)

    window = int(cfg["window_seconds"])
    h_to = now - now % 3600
    label = _hour_label(h_to)

    if state.get("active"):
        return _analyze(now - window, now, cfg, state, now_s, reg, None, None,
                        quiet=quiet)

    if state.get("last_full_hour") != label:
        return _analyze(h_to - window, h_to, cfg, state, now_s, reg,
                        label, _snapshot_label(h_to), quiet=quiet)

    w_to, w_from = now, now - WATCHDOG_SEC
    try:
        cur15 = _watchdog_counts(cfg, w_from, w_to)
    except Exception as e:
        print(f"{_ts()} watchdog: запрос не удался: {str(e)[:120]}")
        _log_event("watchdog_error", {}, {},
                   {"runtime": [], "errors": [], "volume": {}, "suppressed": {}},
                   cfg, w_from, w_to)
        return 0
    base_snap = _load_snapshot(_snapshot_label(h_to - SHIFT_SEC))
    base_n = 0
    if base_snap is not None:
        base_n = int((base_snap.get("volume") or {}).get("n") or 0)
        if not base_n:
            base_n = _volume_from_matrix(base_snap.get("errors") or {})["n"]
    if _watchdog_fires(cur15, base_n, cfg):
        print(f"{_ts()} watchdog: обвал объёма, досрочный разбор "
              f"{_format_window(now - window, now)}")
        return _analyze(now - window, now, cfg, state, now_s, reg, None, None,
                        quiet=quiet)
    _log_event("watchdog_ok", {"volume": cur15}, {"volume": {"n": base_n}},
               {"runtime": [], "errors": [], "volume": {}, "suppressed": {}},
               cfg, w_from, w_to)
    print(f"{_ts()} норма (watchdog)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
#!/usr/bin/env python3
"""prj_active_projects.py — активные проекты сервера по данным портала Projects.

Источник: read-only POST http://www.projects.prj/schedule.html с Basic-аутентификацией
и фильтрами filter=active, cst_string=%, srv_srg_id[]=1|14 (поддержка/лицензия
Parts.Resource). Архивность проверяется отдельно через /admin/projects.html и
только по проектам запрошенного сервера (иначе это сотни лишних запросов).
HTTP: общий дедлайн на операцию, таймаут не больше 15 с, один повтор с jitter,
5xx/429/сетевые сбои — повтор, 4xx — сразу ошибка; gzip, без прокси,
Authorization не уходит на чужой хост при редиректе.

Секреты (notify.secret_get):
  opencode.projects.prj-login-user — логин портала;
  opencode.projects.prj-login      — пароль портала.

Кэш: logs/prj_projects_cache.json, TTL — projects_portal.cache_ttl_hours.
Кэши читаются один раз за процесс (ключ — путь+mtime), пишутся атомарно под
файловым локом. Флаги архива (TTL archive_cache_ttl_hours) старше 30 дней и
проекты вне текущего реестра вычищаются.
Системный прокси игнорируется (портал доступен только напрямую).

Режимы:
  --server p5ru3   проекты сервера в формате для уведомления;
  --scope active   (по умолчанию) только неархивные проекты с активной услугой;
  --scope live     для ручной сверки: активная услуга или пользователь в
                   System Monitor (в уведомление такие проекты не идут);
  --scope hosted   для ручной сверки: все неархивные проекты сервера;
  --json           машинный вывод;
  --refresh        обновить кэш принудительно;
  --no-extended    только группы 1/14 (по умолчанию также 53/74/75);
  --all            все проекты кэша без фильтра по серверу.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import gzip
import html as html_mod
import json
import os
import random
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime
from pathlib import Path
from typing import Iterator

from notify import secret_get

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "tg_support_config.json"
CACHE_FILE = BASE_DIR / "logs" / "prj_projects_cache.json"
ADMIN_CACHE_FILE = BASE_DIR / "logs" / "prj_admin_projects.json"
ARCHIVE_CACHE_FILE = BASE_DIR / "logs" / "prj_archive_cache.json"
FMT = "%Y-%m-%d %H:%M:%S"

LOGIN_SERVICE = "opencode.projects.prj-login-user"
PASSWORD_SERVICE = "opencode.projects.prj-login"

DEFAULT_PORTAL: dict = {
    "url": "http://www.projects.prj",
    "groups": [1, 14],
    "extended_groups": [53, 74, 75],
    "extended": True,
    "scope": "active",
    "max_projects_per_server": 30,
    "cache_ttl_hours": 6,
    "admin_cache_ttl_hours": 24,
    "archive_cache_ttl_hours": 24,
    "admin_page_size": 50000,
    "check_archive": True,
    "timeout": 15,
    "retries": 1,
    "exclude_archive_unknown": False,
}

# Больше 15 с на попытку портал не ждём: блок проектов не должен задерживать алерт.
MAX_TIMEOUT = 15.0
# Флаги архива старше этого срока выбрасываются из кэша.
ARCHIVE_FLAG_TTL_DAYS = 30
# Ожидание файлового лока кэша (секунды): дольше — считаем, что писать не нужно.
CACHE_LOCK_TIMEOUT = 5.0
ACCEPT_ENCODING = "gzip"

HEADER_RE = re.compile(r"\[(\d+)\]\s*<strong>([^<]+)</strong>")
SERVER_RE = re.compile(r"www,\s*db:\s*([A-Za-z0-9._-]+)", re.I)
SERVER_FALLBACK_RE = re.compile(r"db:\s*([A-Za-z0-9._-]+)", re.I)
LINK_RE = re.compile(r"""href=["'](https?://[^"']+)["']""", re.I)
BARE_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.I)
SERVICE_ROW_RE = re.compile(r'<tr\s+class="srv_actual_[^"]*">(.*?)</tr>', re.S | re.I)
SERVICE_NAME_RE = re.compile(r'<td[^>]*title="(\d+)"[^>]*>\s*<span[^>]*>(.*?)</span>', re.S | re.I)
SERVICE_DATE_RE = re.compile(
    r'<small title="\d{2}:\d{2}:\d{2}">\s*(\d{2}/\d{2}/\d{2})?\s*</small>'
)
PLACEMENT_RE = re.compile(r"Размещение на сервере\s*([^<·]+)", re.I)
GROUP_RE = re.compile(r'name="srg_id\[\]" value="(\d+)"', re.I)
GROUP_NAME_RE = re.compile(r"<b>([^<]+)</b>")
TAG_RE = re.compile(r"<[^>]+>")
ARCHIVE_RE = re.compile(
    r"""<select[^>]*name=["']?prj_archive["']?[^>]*>(.*?)</select>""",
    re.S | re.I,
)
ARCHIVE_ZERO_RE = re.compile(r"""<option[^>]*value=["']?0["']?[^>]*selected""", re.I)
DOMAIN_RE = re.compile(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
ADMIN_ROW_RE = re.compile(r"<tr>(.*?)</tr>", re.S | re.I)
ADMIN_ID_RE = re.compile(r"prj_name=(\d+)")
ADMIN_CELL_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.S | re.I)

_AUTH_HEADER: str | None = None


def load_config(path: str | Path | None = None) -> dict:
    target = Path(path) if path else CONFIG_FILE
    try:
        cfg = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        cfg = {}
    portal = dict(DEFAULT_PORTAL)
    section = cfg.get("projects_portal")
    if isinstance(section, dict):
        portal.update(section)
    portal["_root"] = cfg
    return portal


def auth_header() -> str:
    global _AUTH_HEADER
    if _AUTH_HEADER is None:
        raw = f"{secret_get(LOGIN_SERVICE)}:{secret_get(PASSWORD_SERVICE)}"
        encoded = base64.b64encode(raw.encode("utf-8")).decode("ascii")
        _AUTH_HEADER = f"Basic {encoded}"
    return _AUTH_HEADER


def _decode(data: bytes, charset: str | None) -> str:
    for enc in (charset, "utf-8", "cp1251"):
        if not enc:
            continue
        try:
            return data.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", "replace")


def _host(url: str) -> str:
    return (urllib.parse.urlsplit(url).hostname or "").lower()


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Редирект не должен уносить Basic-авторизацию и Cookie на чужой хост."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and _host(urllib.parse.urljoin(req.full_url, newurl)) != _host(req.full_url):
            for name in list(new.headers):
                if name.lower() in ("authorization", "cookie"):
                    del new.headers[name]
        return new


def _timeout(portal: dict) -> float:
    raw = portal.get("timeout", DEFAULT_PORTAL["timeout"])
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = float(DEFAULT_PORTAL["timeout"])
    return min(max(value, 1.0), MAX_TIMEOUT)


def _retries(portal: dict) -> int:
    raw = portal.get("retries", DEFAULT_PORTAL["retries"])
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = int(DEFAULT_PORTAL["retries"])
    return max(0, value)


def request_deadline(portal: dict) -> float:
    """Дедлайн операции в монотонном времени: все попытки укладываются в него."""
    return time.monotonic() + _timeout(portal) * (_retries(portal) + 1)


def _retry_pause(attempt: int) -> None:
    """Пауза с jitter: процессы алертов не должны бить портал синхронно."""
    time.sleep(min(2.0, 0.4 * (2 ** attempt)) * random.uniform(0.5, 1.0))


def _response_text(resp) -> str:
    data = resp.read()
    encoding = (resp.headers.get("Content-Encoding") or "").lower()
    if "gzip" in encoding or data[:2] == b"\x1f\x8b":
        try:
            data = gzip.decompress(data)
        except (OSError, EOFError, zlib.error) as e:
            raise RuntimeError(
                f"портал Projects: не удалось распаковать gzip-ответ ({e})"
            ) from e
    return _decode(data, resp.headers.get_content_charset())


def _request(req: urllib.request.Request, portal: dict,
             deadline: float | None = None) -> str:
    """Запрос с общим дедлайном; повторяем только 5xx, 429 и сетевые сбои."""
    timeout = _timeout(portal)
    retries = _retries(portal)
    deadline = request_deadline(portal) if deadline is None else deadline
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _SafeRedirectHandler()
    )
    last: Exception | None = None
    for attempt in range(retries + 1):
        left = deadline - time.monotonic()
        if left <= 0:
            raise RuntimeError("портал Projects недоступен: timeout/deadline")
        try:
            with opener.open(req, timeout=min(timeout, left)) as resp:
                return _response_text(resp)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise RuntimeError(
                    f"портал Projects: HTTP {e.code} — проверьте учётные данные"
                ) from e
            if e.code < 500 and e.code != 429:
                raise RuntimeError(f"портал Projects: HTTP {e.code}") from e
            last = e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
        if attempt < retries:
            _retry_pause(attempt)
    if time.monotonic() >= deadline:
        raise RuntimeError("портал Projects недоступен: timeout/deadline")
    raise RuntimeError(f"портал Projects недоступен: {last}")


def _headers() -> dict:
    return {
        "Authorization": auth_header(),
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Encoding": ACCEPT_ENCODING,
    }


_CACHE_MEMORY: dict[tuple[str, float], dict] = {}


def _read_json_cache(path: Path) -> dict | None:
    """Кэш читается один раз: повторные вызовы идут из памяти (path + mtime)."""
    try:
        key = (str(path), path.stat().st_mtime)
    except OSError:
        return None
    if key in _CACHE_MEMORY:
        return _CACHE_MEMORY[key]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    for stale in [k for k in _CACHE_MEMORY if k[0] == key[0] and k != key]:
        del _CACHE_MEMORY[stale]
    _CACHE_MEMORY[key] = data
    return data


def _atomic_write(path: Path, payload: dict) -> None:
    """Запись кэша через временный файл и os.replace: читатель не увидит половину."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    handle, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


@contextlib.contextmanager
def _cache_lock(path: Path, timeout: float = CACHE_LOCK_TIMEOUT) -> Iterator[bool]:
    """Межпроцессный лок рядом с кэшем; False — лок не взят, писать не нужно."""
    lock_path = path.with_name(path.name + ".lock")
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, "a+b")
    except OSError:
        yield True
        return
    locked = False
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
        yield locked
    finally:
        if locked:
            with contextlib.suppress(OSError):
                handle.seek(0)
                if os.name == "nt":
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def fetch_page(groups: list[int], portal: dict) -> str:
    base = portal["url"].rstrip("/")
    fields = [("filter_button", "1"), ("filter", "active"), ("cst_string", "%")]
    fields += [("srv_srg_id[]", str(g)) for g in groups]
    body = urllib.parse.urlencode(fields).encode("utf-8")
    req = urllib.request.Request(
        f"{base}/schedule.html",
        data=body,
        headers={**_headers(), "Content-Type": "application/x-www-form-urlencoded"},
    )
    return _request(req, portal)


def _text(raw: str) -> str:
    return re.sub(r"\s+", " ", html_mod.unescape(TAG_RE.sub(" ", raw))).strip()


def _site_url(chunk: str, portal_host: str, name: str) -> str:
    for link in LINK_RE.findall(chunk):
        candidate = html_mod.unescape(link).strip()
        host = urllib.parse.urlparse(candidate).netloc.lower()
        if host and portal_host not in host:
            return candidate
    match = BARE_URL_RE.search(_text(chunk))
    if match and portal_host not in urllib.parse.urlparse(match.group(0)).netloc.lower():
        return match.group(0)
    if name and DOMAIN_RE.fullmatch(name):
        return f"http://{name}"
    return ""


def _parse_chunk(chunk: str, portal_host: str) -> dict | None:
    header = HEADER_RE.search(chunk)
    if not header:
        return None
    name = _text(header.group(2))
    server = ""
    found = SERVER_RE.search(chunk) or SERVER_FALLBACK_RE.search(chunk)
    if found:
        server = found.group(1)
    services = []
    for row in SERVICE_ROW_RE.findall(chunk):
        service = SERVICE_NAME_RE.search(row)
        dates = SERVICE_DATE_RE.findall(row)
        placement = PLACEMENT_RE.search(_text(row))
        services.append({
            "srv_id": service.group(1) if service else "",
            "name": _text(service.group(2)) if service else "",
            "start": dates[0] if dates else None,
            "end": dates[1] if len(dates) > 1 else None,
            "placement": placement.group(1).strip() if placement else "",
        })
    groups = []
    for grp in GROUP_RE.finditer(chunk):
        label = GROUP_NAME_RE.search(chunk[grp.end():grp.end() + 400])
        groups.append({
            "id": int(grp.group(1)),
            "name": _text(label.group(1)) if label else "",
        })
    return {
        "id": int(header.group(1)),
        "name": name,
        "url": _site_url(chunk, portal_host, name),
        "server": server,
        "services": services[:10],
        "groups": groups[:10],
    }


def parse_projects(page: str, portal: dict) -> list[dict]:
    cut = page.rfind("</select>")
    region = page[cut + len("</select>"):] if cut >= 0 else page
    end = region.find("</form>")
    if end >= 0:
        region = region[:end]
    portal_host = urllib.parse.urlparse(portal["url"]).netloc.lower()
    headers = list(HEADER_RE.finditer(region))
    merged: dict[int, dict] = {}
    for index, match in enumerate(headers):
        stop = headers[index + 1].start() if index + 1 < len(headers) else len(region)
        found = _parse_chunk(region[match.start():stop], portal_host)
        if found is None:
            continue
        current = merged.get(found["id"])
        if current is None:
            merged[found["id"]] = found
            continue
        if not current["server"] and found["server"]:
            current["server"] = found["server"]
        if not current["url"] and found["url"]:
            current["url"] = found["url"]
        for service in found["services"]:
            if service not in current["services"]:
                current["services"].append(service)
        for group in found["groups"]:
            if group not in current["groups"]:
                current["groups"].append(group)
    return sorted(merged.values(), key=lambda p: p["id"])


def _archive_cache() -> dict:
    data = _read_json_cache(ARCHIVE_CACHE_FILE)
    if isinstance(data, dict) and isinstance(data.get("flags"), dict):
        return data
    return {"flags": {}}


def _save_archive_cache(data: dict) -> None:
    _atomic_write(ARCHIVE_CACHE_FILE, data)


def _flag_stale(entry: dict, days: int = ARCHIVE_FLAG_TTL_DAYS) -> bool:
    try:
        updated = datetime.strptime(entry["updated"], FMT)
    except (KeyError, ValueError, TypeError):
        return True
    return (datetime.now() - updated).total_seconds() >= days * 86400


def prune_archive_cache(known_ids: set[int]) -> None:
    """Выбросить флаги архива старше 30 дней и проектов вне текущего реестра."""
    if not known_ids:
        return
    with _cache_lock(ARCHIVE_CACHE_FILE) as locked:
        if not locked:
            return
        data = _archive_cache()
        kept: dict[str, dict] = {}
        for key, value in data["flags"].items():
            try:
                prj_id = int(key)
            except (TypeError, ValueError):
                continue
            if prj_id in known_ids and not _flag_stale(value):
                kept[key] = value
        if kept == data["flags"]:
            return
        data["flags"] = kept
        _save_archive_cache(data)


def _admin_project_ids() -> set[int]:
    data = _read_json_cache(ADMIN_CACHE_FILE) or {}
    rows = data.get("projects")
    if not isinstance(rows, list):
        return set()
    ids: set[int] = set()
    for row in rows:
        try:
            ids.add(int(row["id"]))
        except (KeyError, TypeError, ValueError):
            continue
    return ids


def _store_archive_flag(prj_id: int, flag: bool) -> None:
    with _cache_lock(ARCHIVE_CACHE_FILE) as locked:
        if not locked:
            return
        cache = _archive_cache()
        cache["flags"][str(prj_id)] = {
            "archived": flag, "updated": datetime.now().strftime(FMT),
        }
        _save_archive_cache(cache)


def _archived_or_none(prj_id: int, portal: dict, refresh: bool,
                      deadline: float) -> bool | None:
    """Архивность одного проекта: сбой проверки не роняет весь блок."""
    try:
        return check_archived(prj_id, portal, refresh=refresh, deadline=deadline)
    except (RuntimeError, OSError, ValueError):
        return None


def check_archived(prj_id: int, portal: dict, refresh: bool = False,
                   deadline: float | None = None) -> bool | None:
    ttl = float(portal.get("archive_cache_ttl_hours", portal.get(
        "admin_cache_ttl_hours", DEFAULT_PORTAL["admin_cache_ttl_hours"])))
    cached = _archive_cache()["flags"].get(str(prj_id))
    if not refresh and isinstance(cached, dict) and ttl > 0:
        try:
            updated = datetime.strptime(cached["updated"], FMT)
            if (datetime.now() - updated).total_seconds() <= ttl * 3600:
                return cached["archived"]
        except (KeyError, ValueError, TypeError):
            pass
    base = portal["url"].rstrip("/")
    req = urllib.request.Request(
        f"{base}/admin/projects.html"
        f"?subj=EditTable_Form1&fn=edit&prj_name={prj_id}&_prid=1",
        headers=_headers(),
    )
    page = _request(req, portal, deadline=deadline)
    found = ARCHIVE_RE.search(page)
    if not found:
        return None
    flag = not bool(ARCHIVE_ZERO_RE.search(found.group(1)))
    _store_archive_flag(prj_id, flag)
    return flag


def fetch_projects(groups: list[int], portal: dict, refresh: bool = False,
                   check_archive: bool = False) -> list[dict]:
    """Список проектов портала; архивность — только по явному запросу."""
    page = fetch_page(groups, portal)
    projects = parse_projects(page, portal)
    _check_parse(page, projects, groups)
    deadline = request_deadline(portal)
    for prj in projects:
        if check_archive and portal.get("check_archive", True):
            prj["archived"] = _archived_or_none(prj["id"], portal, refresh, deadline)
        else:
            prj["archived"] = None
    return projects


def _check_parse(page: str, projects: list[dict], groups: list[int]) -> None:
    """Санити-чек: пустая/поломанная страница не должна затирать кэш."""
    if not page.strip():
        raise RuntimeError("портал Projects вернул пустую страницу")
    if not projects:
        raise RuntimeError(
            "портал Projects: в ответе нет проектов — вероятно, изменилась вёрстка"
        )
    previous = _cached_projects(groups)
    if previous and len(projects) * 2 < len(previous):
        raise RuntimeError(
            f"портал Projects: резкое падение числа проектов "
            f"({len(projects)} против {len(previous)} в кэше)"
        )


def resolve_groups(portal: dict, extended: bool) -> list[int]:
    groups = [int(g) for g in portal["groups"]]
    if extended:
        groups += [int(g) for g in portal["extended_groups"] if int(g) not in groups]
    return groups


def _cached_payload() -> dict:
    return _read_json_cache(CACHE_FILE) or {}


def _cached_projects(groups: list[int]) -> list[dict]:
    data = _cached_payload()
    try:
        cached_groups = [int(g) for g in data["groups"]]
    except (KeyError, TypeError, ValueError):
        return []
    if sorted(cached_groups) != sorted(groups):
        return []
    projects = data.get("projects")
    return projects if isinstance(projects, list) else []


def _read_cache(groups: list[int], ttl_hours: float) -> list[dict] | None:
    data = _cached_payload()
    try:
        updated = datetime.strptime(data["updated"], FMT)
        cached_groups = [int(g) for g in data["groups"]]
    except (KeyError, ValueError, TypeError):
        return None
    if sorted(cached_groups) != sorted(groups):
        return None
    if ttl_hours > 0 and (datetime.now() - updated).total_seconds() > ttl_hours * 3600:
        return None
    projects = data.get("projects")
    return projects if isinstance(projects, list) else None


def _write_cache(projects: list[dict], groups: list[int]) -> None:
    payload = {
        "updated": datetime.now().strftime(FMT),
        "groups": groups,
        "projects": projects,
    }
    with _cache_lock(CACHE_FILE) as locked:
        if not locked:
            return
        _atomic_write(CACHE_FILE, payload)


def _without_archive(projects: list[dict]) -> list[dict]:
    """Архивность в общем списке не нужна: её добирают по конкретному серверу."""
    return [{**prj, "archived": None} for prj in projects]


def get_projects(portal: dict, extended: bool = False, refresh: bool = False) -> list[dict]:
    groups = resolve_groups(portal, extended)
    if not refresh:
        cached = _read_cache(groups, float(portal["cache_ttl_hours"]))
        if cached is not None:
            return _without_archive(cached)
    projects = fetch_projects(groups, portal, refresh=refresh)
    _write_cache(projects, groups)
    prune_archive_cache({prj["id"] for prj in projects} | _admin_project_ids())
    return _without_archive(projects)


def server_stem(value: str) -> str:
    return value.split(".")[0].strip().lower()


def fetch_admin_table(portal: dict) -> dict:
    base = portal["url"].rstrip("/")
    req = urllib.request.Request(
        f"{base}/admin/projects.html",
        headers={**_headers(), "Cookie": f"pg_count={int(portal['admin_page_size'])}"},
    )
    page = _request(req, portal)
    projects: dict[int, dict] = {}
    for row in ADMIN_ROW_RE.findall(page):
        found = ADMIN_ID_RE.search(row)
        if not found:
            continue
        cells = [_text(cell) for cell in ADMIN_CELL_RE.findall(row)]
        if len(cells) < 5:
            continue
        projects[int(found.group(1))] = {
            "id": int(found.group(1)),
            "name": cells[2],
            "host": cells[4],
        }
    payload = {
        "updated": datetime.now().strftime(FMT),
        "page_size": int(portal["admin_page_size"]),
        "truncated": len(projects) >= int(portal["admin_page_size"]),
        "projects": list(projects.values()),
    }
    with _cache_lock(ADMIN_CACHE_FILE) as locked:
        if locked:
            _atomic_write(ADMIN_CACHE_FILE, payload)
    return payload


def admin_table(portal: dict, refresh: bool = False) -> dict:
    data = _read_json_cache(ADMIN_CACHE_FILE)
    if not refresh and isinstance(data, dict):
        try:
            updated = datetime.strptime(data["updated"], FMT)
            ttl = float(portal["admin_cache_ttl_hours"])
            if ttl <= 0 or (datetime.now() - updated).total_seconds() <= ttl * 3600:
                return data
        except (KeyError, ValueError, TypeError):
            pass
    return fetch_admin_table(portal)


def resolve_extended(portal: dict, extended: bool | None = None) -> bool:
    if extended is not None:
        return extended
    return bool(portal.get("extended", True))


def active_projects(
    server: str,
    portal: dict | None = None,
    extended: bool | None = None,
    refresh: bool = False,
) -> list[dict]:
    portal = portal or load_config()
    stem = server_stem(server)
    projects = [
        prj for prj in get_projects(portal, extended=resolve_extended(portal, extended),
                                    refresh=refresh)
        if prj.get("server") and server_stem(prj["server"]) == stem
    ]
    # Архивность проверяем только по проектам запрошенного сервера: полный
    # список портала — это сотни запросов к /admin/projects.html.
    if portal.get("check_archive", True):
        deadline = request_deadline(portal)
        for prj in projects:
            prj["archived"] = _archived_or_none(prj["id"], portal, refresh, deadline)
    else:
        for prj in projects:
            prj["archived"] = None
    result: list[dict] = []
    for prj in projects:
        if prj.get("archived") is True:
            continue
        if prj.get("archived") is None and portal.get("exclude_archive_unknown"):
            continue
        result.append(prj)
    return sorted(result, key=lambda p: p["id"])


def hosted_projects(
    server: str,
    portal: dict | None = None,
    extended: bool | None = None,
    refresh: bool = False,
) -> list[dict]:
    portal = portal or load_config()
    stem = server_stem(server)
    active = {p["id"]: p for p in active_projects(server, portal, extended, refresh)}
    table = admin_table(portal, refresh=refresh)
    result = [dict(p) for p in active.values()]
    deadline = request_deadline(portal)
    for row in table.get("projects", []):
        prj_id = row["id"]
        if prj_id in active or not row.get("host"):
            continue
        if server_stem(row["host"]) != stem:
            continue
        flag = (_archived_or_none(prj_id, portal, refresh, deadline)
                if portal.get("check_archive", True) else None)
        if flag is True or (flag is None and portal.get("exclude_archive_unknown")):
            continue
        result.append({
            "id": prj_id,
            "name": row["name"],
            "url": f"http://{row['name']}" if DOMAIN_RE.fullmatch(row["name"]) else "",
            "server": row["host"],
            "services": [],
            "groups": [],
            "archived": flag,
            "active_service": False,
        })
    return sorted(result, key=lambda p: p["id"])


def live_projects(
    server: str,
    portal: dict | None = None,
    extended: bool | None = None,
    refresh: bool = False,
) -> list[dict]:
    portal = portal or load_config()
    hosted = hosted_projects(server, portal, extended, refresh)
    active = {p["id"] for p in active_projects(server, portal, extended, refresh)}
    sm = None
    if portal.get("sm_url"):
        import sm_projects
        sm = sm_projects.load_sm()
        sm_projects.STATS.update(ok=0, errors=0)
    result = []
    for prj in hosted:
        has_service = prj["id"] in active
        has_user = bool(sm) and sm_projects.has_users(prj["id"], sm, refresh=refresh)
        prj["active_service"] = has_service
        if has_service or has_user:
            prj["sm_user"] = has_user
            result.append(prj)
    if sm and sm_projects.STATS["ok"] == 0 and sm_projects.STATS["errors"]:
        portal["_sm_down"] = True
    return result


def projects_for_server(
    server: str,
    portal: dict | None = None,
    extended: bool | None = None,
    refresh: bool = False,
    scope: str | None = None,
) -> list[dict]:
    portal = portal or load_config()
    scope = scope or portal.get("scope", "active")
    if scope == "live":
        return live_projects(server, portal, extended, refresh)
    if scope == "hosted":
        return hosted_projects(server, portal, extended, refresh)
    return active_projects(server, portal, extended, refresh)


def project_status(prj: dict, portal: dict) -> str:
    strict = {int(g) for g in portal.get("groups") or []}
    extended_ids = {int(g) for g in portal.get("extended_groups") or []}
    gids = {int(g["id"]) for g in prj.get("groups") or []}
    if prj.get("sm_user") and not gids & (strict | extended_ids):
        return "пользователи в Parts.Resource"
    if gids & strict:
        return "поддержка Parts.Resource"
    if gids & extended_ids:
        return "аренда/синхронизатор"
    return "нет активной услуги"


def sort_projects(projects: list[dict], portal: dict) -> list[dict]:
    order = {"поддержка Parts.Resource": 0, "аренда/синхронизатор": 1,
             "пользователи в Parts.Resource": 2, "нет активной услуги": 3}
    return sorted(projects, key=lambda p: (order[project_status(p, portal)], p["id"]))


def project_domain(prj: dict) -> str:
    raw = (prj.get("url") or "").strip()
    if raw:
        raw = re.sub(r"^[A-Za-z][A-Za-z0-9+.-]*://", "", raw).rstrip("/")
        raw = raw.split("/")[0].split("?")[0].strip()
        if raw:
            return raw
    name = (prj.get("name") or "").strip()
    return name or str(prj.get("id", "?"))


def format_block(server: str, projects: list[dict], scope: str | None = None,
                 portal: dict | None = None) -> str:
    portal = portal or load_config()
    scope = scope or portal.get("scope", "active")
    label = {"hosted": "неархивные", "live": "активные"}.get(scope, "активные")
    if not projects:
        return f"Затронутые проекты ({server}): {label} не найдено"
    cap = int(portal.get("max_projects_per_server") or 0)
    shown = projects if cap <= 0 else projects[:cap]
    lines = [f"Затронутые проекты ({server}, {label}, {len(projects)}):"]
    for prj in shown:
        lines.append(f"• {project_domain(prj)}")
    if len(shown) < len(projects):
        lines.append(f"…ещё {len(projects) - len(shown)} — полный список в Projects / System Monitor")
    if scope == "live" and portal.get("_sm_down"):
        lines.append("System Monitor недоступен — учтены только активные услуги")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Активные проекты сервера по порталу Projects."
    )
    ap.add_argument("--server", help="сервер, например p5ru3 или p5ru3.tradesoft.ru")
    ap.add_argument("--scope", choices=("active", "live", "hosted"),
                    help="active — только с активной услугой Parts.Resource; "
                         "live — активная услуга или пользователи в System Monitor; "
                         "hosted — все неархивные проекты сервера")
    ap.add_argument("--json", action="store_true", help="JSON вместо текстового блока")
    ap.add_argument("--refresh", action="store_true", help="обновить кэш")
    ap.add_argument("--extended", action="store_true",
                    help="учитывать группы 53/74/75 (аренда Parts.Resource, "
                         "синхронизатор, поддержка синхронизатора)")
    ap.add_argument("--no-extended", action="store_true",
                    help="только группы 1/14 — поддержка и лицензия Parts.Resource")
    ap.add_argument("--all", action="store_true", help="все проекты выбранного scope")
    ap.add_argument("--config", help="путь к конфигурации")
    args = ap.parse_args()

    portal = load_config(args.config)
    scope = args.scope or portal.get("scope", "active")
    extended = resolve_extended(
        portal, None if args.extended == args.no_extended else args.extended
    )
    try:
        if args.all:
            if scope in ("hosted", "live"):
                hosts = sorted({
                    row["host"] for row in admin_table(portal, refresh=args.refresh)
                    .get("projects", []) if row.get("host")
                })
                for host in hosts:
                    print(format_block(
                        host,
                        sort_projects(projects_for_server(
                            host, portal, extended, args.refresh, scope), portal),
                        scope, portal,
                    ))
                    print()
                return 0
            projects = get_projects(portal, extended=extended, refresh=args.refresh)
        elif args.server:
            projects = projects_for_server(
                args.server, portal, extended, args.refresh, scope
            )
        else:
            ap.error("нужен --server или --all")
    except RuntimeError as e:
        print(f"Ошибка: {e}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(projects, ensure_ascii=False, indent=2))
        return 0
    if args.all:
        by_server = {}
        for prj in projects:
            if prj.get("archived") is not True:
                label = prj.get("server") or "размещение у Tradesoft (хост не указан)"
                by_server.setdefault(label, []).append(prj)
        for host in sorted(by_server):
            print(format_block(
                host, sort_projects(by_server[host], portal), scope, portal))
            print()
        return 0
    print(format_block(args.server, sort_projects(projects, portal), scope, portal))
    return 0


if __name__ == "__main__":
    sys.exit(main())

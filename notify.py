#!/usr/bin/env python3
"""Кроссплатформенные каналы уведомлений: macOS-баннер, B24-чат, Telegram-комната.

Тексты собираются с нейтральной разметкой и рендерятся под каждый канал:
  [[текст|url]]  — ссылка: B24 → [url=…]…[/url], Telegram → <a href>, plain → «текст: url»;
  **текст**      — жирный:  B24 → [b]…[/b],           Telegram → <b>…</b>, plain → маркеры сняты.
Маркеры ** не пересекают перевод строки, поэтому разбиение длинного текста
на части не рвёт пару. В plain-каналы (баннер, Windows-тост, лог-фолбэк)
жирный не уходит — только чистый текст. Для длинных сообщений есть
chunk_text(): режет по строкам с лимитом и переносит непарный ** в
следующий чанк.

Секреты:
  macOS    — Keychain через ~/bin/keychain-get;
  Windows  — Credential Manager через keyring (win_secrets.py);
  любой    — переменная окружения SEC_<UPPER_SNAKE_SERVICE> (для тестов и
             параметризации).
Чтение только из этих источников, никогда из файлов/кода.

Канал macos задействуется только на darwin; на остальных платформах B24 и
Telegram шлются без него.
"""

from __future__ import annotations

import html
import json
import os
import re
import ssl
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Iterable

B24_CHAT = os.environ.get("B24_CHAT", "chat123028")
TG_HOST = os.environ.get("TG_HOST", "149.154.167.220")
TS_B24 = Path(
    os.environ.get("TS_B24", str(Path.home() / "Work/ts-b24/scripts"))
)
SECRET_NS = "opencode"

# Нейтральная разметка ссылок в текстах уведомлений: [[текст|url]].
# Рендерится под канал: B24 — BBCode, Telegram — HTML-анкор, остальные — plain.
LINK_RE = re.compile(r"\[\[([^|\]]+)\|([^\]]+)\]\]")
# Жирный в нейтральной разметке: **текст** (не пересекает перевод строки —
# так разбиение длинной сводки на чанки не рвёт пару маркеров).
BOLD_RE = re.compile(r"\*\*([^*\n]+)\*\*")


def render_b24(text: str) -> str:
    """[[текст|url]] → [url=...]...[/url], **текст** → [b]текст[/b] (BBCode)."""
    return BOLD_RE.sub(r"[b]\1[/b]", LINK_RE.sub(r"[url=\2]\1[/url]", text))


def _render_tg_links(text: str) -> str:
    """[[текст|url]] → <a href> (parse_mode=HTML); остальное экранируется."""
    parts = LINK_RE.split(text)
    out = []
    for i, chunk in enumerate(parts):
        if i % 3 == 0:
            out.append(html.escape(chunk, quote=False))
        elif i % 3 == 1:
            label = html.escape(chunk, quote=False)
            url = html.escape(parts[i + 1], quote=True)
            out.append(f'<a href="{url}">{label}</a>')
    return "".join(out)


def render_telegram(text: str) -> str:
    """**текст** → <b>текст</b> поверх экранированного HTML-текста со ссылками."""
    return BOLD_RE.sub(r"<b>\1</b>", _render_tg_links(text))


def render_plain(text: str) -> str:
    """[[текст|url]] → 'текст: url', **текст** → 'текст' (баннеры, лог, тост)."""
    return BOLD_RE.sub(r"\1", LINK_RE.sub(r"\1: \2", text))


TG_LIMIT = 4096
CHUNK_LIMIT = 3500  # лимит Telegram с запасом на HTML-разметку
TOAST_LIMIT = 3800  # тело Windows-тоста; длиннее — режем по строке


def _balance_bold(chunks: list[str]) -> list[str]:
    """Переносит непарный ** из конца чанка в начало следующего."""
    out: list[str] = []
    carry = ""
    for ch in chunks:
        ch = carry + ch
        carry = ""
        if ch.count("**") % 2:
            idx = ch.rfind("**")
            carry, ch = ch[idx:], ch[:idx]
        if ch:
            out.append(ch)
    if carry:
        out.append(carry)
    return out


def _cut_pos(text: str, limit: int) -> int:
    """Позиция разреза строки: не внутри ссылки [[текст|url]].

    Если разрез пришёлся на ссылку, он переносится на её начало — чтобы
    длинный URL не разорвался на два сообщения. Прогресс гарантирован:
    вызывающая сторона режет по положительной позиции.
    """
    pos = min(limit, len(text))
    open_idx = text.rfind("[[", 0, pos)
    close_idx = text.rfind("]]", 0, pos)
    if open_idx > close_idx and open_idx > 0:
        return open_idx
    return pos


def chunk_text(text: str, limit: int = CHUNK_LIMIT) -> list[str]:
    """Режет текст по строкам на чанки не длиннее limit.

    Границы корректируются так, чтобы пара **…** не разрывалась между
    чанками (иначе в Telegram/B24 уедет непарный маркер) и чтобы разрез
    не попадал внутрь ссылки [[…]]."""
    chunks, cur = [], ""
    for line in text.splitlines(keepends=True):
        if len(cur) + len(line) > limit and cur:
            chunks.append(cur)
            cur = ""
        cur += line
        while len(cur) > limit:
            cut = _cut_pos(cur, limit)
            chunks.append(cur[:cut])
            cur = cur[cut:]
    if cur:
        chunks.append(cur)
    return _balance_bold(chunks) or [""]


def _env_secret(service: str) -> str | None:
    key = service.removeprefix("opencode.")
    env_key = "SEC_" + key.upper().replace(".", "_").replace("-", "_")
    return os.environ.get(env_key)


def secret_get(service: str) -> str:
    """Секрет по приоритету: env → Credential Manager (Windows) → Keychain."""
    env_val = _env_secret(service)
    if env_val:
        return env_val
    if sys.platform == "darwin":
        return keychain_get(service)
    import keyring

    val = keyring.get_password(SECRET_NS, service)
    if not val:
        raise RuntimeError(
            f"{service}: запись не найдена в Credential Manager; "
            "задайте через win_secrets.py set"
        )
    return val


def keychain_get(service: str) -> str:
    """macOS-источник секретов (основной путь — ~/bin/keychain-get)."""
    res = subprocess.run(
        [str(Path.home() / "bin/keychain-get"), service],
        capture_output=True, text=True, timeout=30,
        env={**os.environ, "KEYCHAIN_ASK": "0"},
    )
    if res.returncode != 0:
        raise RuntimeError(f"keychain-get {service}: rc={res.returncode}")
    return res.stdout.strip()


def _esc_osascript(text: str) -> str:
    return __import__("re").sub(r'([\\"])', r"\\\1", str(text))


def send_macos(title: str, body: str) -> None:
    body = render_plain(body)
    first_line = body.splitlines()[0][:90] if body else title
    script = (
        f'display notification "{_esc_osascript(body)}" '
        f'with title "{_esc_osascript(title)}" subtitle "{_esc_osascript(first_line)}" '
        'sound name "Basso"'
    )
    res = subprocess.run(
        ["/usr/bin/osascript", "-e", script],
        capture_output=True, text=True, timeout=15,
    )
    if res.returncode != 0:
        raise RuntimeError(f"osascript rc={res.returncode}: {res.stderr.strip()[:120]}")


def send_windows_toast(title: str, body: str) -> None:
    """Windows 10/11 всплывающий тост через WinRT, без внешних зависимостей.

    Тело длиннее TOAST_LIMIT режется по последней целой строке: тост не
    раздувается, а текст не обрывается посреди слова.
    Работает в интерактивной сессии пользователя — в т.ч. из задачи
    планировщика, запущенной под тем же пользователем (pythonw.exe).
    """
    import base64
    import xml.sax.saxutils as _sax

    if os.name != "nt":
        raise RuntimeError("windows-toast доступен только на Windows")
    body = render_plain(body)
    if len(body) > TOAST_LIMIT:
        cut = body.rfind("\n", 0, TOAST_LIMIT)
        # Режем по последней целой строке; если строк нет — по символу.
        body = body[:cut].rstrip() if cut > TOAST_LIMIT // 2 else body[:TOAST_LIMIT]
        body = body.rstrip() + "\n…"
    esc = _sax.escape
    xml = (
        "<toast><visual><binding template=\"ToastGeneric\">"
        f"<text>{esc(title)}</text><text>{esc(body)}</text>"
        "</binding></visual></toast>"
    )
    # Base64 без кавычек — безопасно встраивается в однокавычечную PS-строку.
    # WinRT-типы — по полному имени с ContentType=WindowsRuntime: короткое
    # [Windows.Data.Xml.Dom.XmlDocument] на части машин не резолвится
    # (TypeNotFound), полное работает везде (проверено на Win11 24H2 / PS 5.1).
    b64 = base64.b64encode(xml.encode("utf-8")).decode("ascii")
    ps = (
        "$xml=[Text.Encoding]::Utf8.GetString("
        "[Convert]::FromBase64String('" + b64 + "'));"
        "$doc=[Windows.Data.Xml.Dom.XmlDocument, "
        "Windows.Data.Xml.Dom.XmlDocument, ContentType=WindowsRuntime]::new();"
        "$doc.LoadXml($xml);"
        "$t=[Windows.UI.Notifications.ToastNotification, "
        "Windows.UI.Notifications.ToastNotification, "
        "ContentType=WindowsRuntime]::new($doc);"
        "[Windows.UI.Notifications.ToastNotificationManager, "
        "Windows.UI.Notifications.ToastNotificationManager, "
        "ContentType=WindowsRuntime]::"
        "CreateToastNotifier('Tradesoft monitoring').Show($t)"
    )
    res = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
        capture_output=True, text=True, timeout=30,
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"toast rc={res.returncode}: {(res.stderr or '').strip()[:120]}")


def bypass_proxy(url: str) -> None:
    """Исключить хост из системного прокси (no_proxy/NO_PROXY).

    Внутренний портал доступен напрямую из корпсети (как Projects и System
    Monitor), а через локальный прокси TLS-рукопожатие не проходит. urllib
    смотрит no_proxy/NO_PROXY при каждом запросе, поэтому дописываем хост
    в оба переменных. Секреты из URL (user:pass) в список не попадают.
    """
    from urllib.parse import urlsplit

    host = urlsplit(url).netloc.split("@")[-1].split(":")[0]
    if not host:
        return
    for var in ("no_proxy", "NO_PROXY"):
        parts = [p.strip() for p in os.environ.get(var, "").split(",")
                 if p.strip()]
        if host not in parts:
            parts.append(host)
            os.environ[var] = ",".join(parts)


def _b24_client():
    sys.path.insert(0, str(TS_B24))
    from b24_client import B24Client

    if not os.environ.get("B24_BASE_URL"):
        os.environ["B24_BASE_URL"] = secret_get("opencode.ts-b24.base-url")
    if not os.environ.get("B24_WEBHOOK_TOKEN"):
        os.environ["B24_WEBHOOK_TOKEN"] = secret_get("opencode.ts-b24.webhook-token")
    bypass_proxy(os.environ.get("B24_BASE_URL", ""))
    return B24Client(env_file=None)


def send_b24(text: str, dialog: str = B24_CHAT) -> int | None:
    client = _b24_client()
    res = client.call("im.message.add", {"DIALOG_ID": dialog,
                                         "MESSAGE": render_b24(text)})
    try:
        return int(res.get("result", res)) if isinstance(res, dict) else int(res)
    except (TypeError, ValueError):
        return None


def send_telegram(text: str) -> list[int]:
    """Отправляет текст; при превышении лимита режет его на части сам.

    Вызывающему не нужно думать о лимите: chunk_text разложит текст по
    строкам с балансировкой ** и без разрыва ссылок."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or secret_get("opencode.tg-alert-token")
    chat_id = (
        os.environ.get("TG_ALERT_CHAT_ID2")
        or os.environ.get("TG_ALERT_CHAT_ID")
        or secret_get("opencode.tg-alert-chat2")
    )
    thread_id = None
    try:
        thread_id = secret_get("opencode.tg-alert-thread")
    except RuntimeError:
        pass
    # Секрет темы должен быть числом (forum topic id). Если в нём лежит не
    # число (например, ссылка t.me) — считаем тему не заданной, иначе int()
    # падает на всём дайджесте и задача уходит в failure.
    if thread_id is not None and not str(thread_id).strip().isdigit():
        thread_id = None
    # Чат — форум: без темы Telegram кладёт сообщение в General («флудилку»).
    # Поэтому отсутствие темы — ошибка, а не тихий откат в общий чат.
    # Осознанный откат включается TG_ALLOW_GENERAL=1.
    if not thread_id and not os.environ.get("TG_ALLOW_GENERAL"):
        raise RuntimeError(
            "opencode.tg-alert-thread не задан: сообщение ушло бы в General, "
            "а не в тему «алерты». Задайте секрет темы или TG_ALLOW_GENERAL=1")
    if not token or not chat_id:
        raise RuntimeError("TELEGRAM_BOT_TOKEN / TG_ALERT_CHAT_ID2 not set")
    ids = []
    for index, chunk in enumerate(chunk_text(text)):
        if index:
            chunk = f"(продолжение {index + 1})\n{chunk}"
        mid = _send_telegram_raw(chunk, token, chat_id, thread_id)
        if mid is not None:
            ids.append(mid)
    return ids


def _send_telegram_raw(text: str, token: str, chat_id: str,
                       thread_id: str | None) -> int | None:
    payload = {"chat_id": chat_id, "text": render_telegram(text),
               "parse_mode": "HTML", "disable_web_page_preview": True}
    if thread_id:
        payload["message_thread_id"] = int(thread_id)
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    req = urllib.request.Request(
        f"https://{TG_HOST}/bot{token}/sendMessage",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Host": "api.telegram.org"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30, context=ctx) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return int((data.get("result") or {}).get("message_id"))
    except Exception:
        return None


def notify_all(title: str, text: str,
               channels: Iterable[str] | None = None) -> dict:
    """Отправляет в каналы; возвращает {канал: статус/ошибка}.

    channels — подмножество {"b24", "telegram"} (macOS-баннер добавляется
    только на darwin). None — все каналы платформы. Сужение нужно, когда
    часть каналов по этому серверу уже получила алерт (support_announce).
    """
    result = {}
    available = [("b24", lambda: send_b24(text)),
                 ("telegram", lambda: send_telegram(text))]
    if sys.platform == "darwin":
        available.insert(0, ("macos", lambda: send_macos(title, text)))
    wanted = None if channels is None else set(channels)
    for name, fn in available:
        if wanted is not None and name not in wanted:
            continue
        try:
            mid = fn()
            result[name] = mid
        except Exception as e:
            result[name] = str(e)[:120]
    return result


def edit_telegram(message_id: int, text: str) -> bool:
    """Редактирует отправленное сообщение в Telegram. Возвращает True при успехе."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or secret_get("opencode.tg-alert-token")
    chat_id = (
        os.environ.get("TG_ALERT_CHAT_ID2")
        or os.environ.get("TG_ALERT_CHAT_ID")
        or secret_get("opencode.tg-alert-chat2")
    )
    if not token or not chat_id or not message_id:
        return False
    payload = {"chat_id": chat_id, "message_id": int(message_id),
               "text": render_telegram(text), "parse_mode": "HTML",
               "disable_web_page_preview": True}
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        req = urllib.request.Request(
            f"https://{TG_HOST}/bot{token}/editMessageText",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Host": "api.telegram.org"})
        with urllib.request.urlopen(req, context=ctx, timeout=10) as resp:
            return resp.status == 200
    except Exception:
        return False


def edit_b24(message_id: int, text: str, dialog: str = B24_CHAT) -> bool:
    """Редактирует отправленное сообщение в B24. Возвращает True при успехе."""
    if not message_id:
        return False
    try:
        client = _b24_client()
        client.call("im.message.update", {"MESSAGE_ID": int(message_id),
                                          "MESSAGE": render_b24(text)})
        return True
    except Exception:
        return False


def edit_all(message_ids: dict, text: str) -> dict:
    """Редактирует сообщение во всех каналах. message_ids: {channel: id}."""
    result = {}
    if "telegram" in message_ids and message_ids["telegram"]:
        result["telegram"] = "ok" if edit_telegram(message_ids["telegram"], text) else "fail"
    if "b24" in message_ids and message_ids["b24"]:
        result["b24"] = "ok" if edit_b24(message_ids["b24"], text) else "fail"
    return result


if __name__ == "__main__":
    text = sys.argv[1] if len(sys.argv) > 1 else "тест уведомления"
    title = sys.argv[2] if len(sys.argv) > 2 else "monitoring"
    for channel, status in notify_all(title, text).items():
        print(f"{channel}: {status}")
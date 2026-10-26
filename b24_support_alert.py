#!/usr/bin/env python3
"""b24_support_alert.py — оповещения по B24-чату «Служба поддержки клиентов».

Опрашивает B24-чат (по умолчанию chat598) через REST `im.dialog.messages.get`
и разбирает сообщения тем же движком, что и tg_support_alert: вид сообщения
определяет msg_parse.classify() — инцидент, восстановление или «в shadow-лог».
Алерты уходят в оба канала (notify.notify_all: B24 chat123028 + Telegram-тема
«алерты»), но один инцидент на сервер объявляется один раз: память объявлений
(support_announce, logs/support_announce.json) общая с tg-сканом, поэтому
дубль о том же сервере из Telegram не рассылается.

Текст алерта об инциденте — только список затронутых проектов и ссылка на
исходное сообщение (текст и автор не пересылаются). Восстановление — ✅
«сервер и проекты онлайн» со строкой автора, без блока проектов.

Доверенные авторы: author_ids (ID пользователей B24) либо пометка из
author_marks в должности/имени (проверяется штатным marked_author из
tg_support_alert: должность кладётся в last_name, префикс e-mail — в username).
Пустой author_ids + пустые author_marks/author_usernames снимают фильтр,
--any-author отключает его разово.

Свежесть, дедуп, cooldown, цепочка инцидента и shadow-лог — как в tg-скане,
но состояние отдельное, чтобы два скана не мешали друг другу:
  logs/b24_support_reader_state.json — last_id сообщений B24;
  logs/b24_support_sent.json         — дедуп по message_id и cooldown;
  logs/b24_support_chain.json        — открытые инциденты по серверам;
  logs/support_announce.json         — объявления серверов, общие с tg-сканом;
  logs/b24_support.lock              — защита от параллельного запуска;
  logs/b24_support_alert.log         — журнал запусков.

Режимы — как у tg_support_alert:
  (по умолчанию)  разовый опрос и отправка;
  --dry-run        собрать сообщения, напечатать, ничего не отправлять;
  --reset          сбросить last_id перед опросом;
  --no-extended    блок проектов только по группам 1/14 (без 53/74/75);
  --any-author     не фильтровать по автору;
  --max-age N      порог возраста сообщения, мин (0 — без ограничения);
  --shadow [N]     показать последние N записей shadow-лога (по умолчанию 20).
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

import tg_support_alert as t
from notify import bypass_proxy, secret_get

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "b24_support_config.json"
STATE_FILE = BASE_DIR / "logs" / "b24_support_reader_state.json"

SOURCE = "b24-support"

# Отдельное состояние: tg-скан и b24-скан не должны пересекаться.
t.LOG_FILE = BASE_DIR / "logs" / "b24_support_alert.log"
t.LOCK_FILE = BASE_DIR / "logs" / "b24_support.lock"
t.SENT_FILE = BASE_DIR / "logs" / "b24_support_sent.json"


def load_config() -> dict:
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise RuntimeError(f"{CONFIG_FILE.name}: {e}") from e


def load_last_id() -> int:
    try:
        return int(json.loads(STATE_FILE.read_text(encoding="utf-8"))["last_id"])
    except (OSError, KeyError, ValueError, json.JSONDecodeError):
        return 0


def save_last_id(last_id: int) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(
        json.dumps({"last_id": last_id,
                    "updated": datetime.now().strftime(t.FMT)},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def b24_client():
    import os

    from notify import TS_B24

    ts_b24 = os.environ.get("TS_B24") or str(TS_B24)
    if ts_b24 not in sys.path:
        sys.path.insert(0, ts_b24)
    from b24_client import B24Client

    if not os.environ.get("B24_BASE_URL"):
        os.environ["B24_BASE_URL"] = secret_get("opencode.ts-b24.base-url")
    if not os.environ.get("B24_WEBHOOK_TOKEN"):
        os.environ["B24_WEBHOOK_TOKEN"] = secret_get(
            "opencode.ts-b24.webhook-token")
    # Внутренний портал — напрямую из корпсети, минуя системный прокси.
    bypass_proxy(os.environ.get("B24_BASE_URL", ""))
    return B24Client(env_file=None)


def _b24_link(msg: dict) -> str:
    msg_id = msg.get("message_id")
    if not msg_id:
        return ""
    return f"[B24 chat598 · msg {msg_id}](https://b24.tradesoft.ru/online/?IM_DIALOG=chat598)"


def _wrap_builders() -> None:
    orig_message = t.build_message
    orig_resolved = t.build_resolved
    orig_relay = t.build_relay

    def build_message(msg, servers, extended, portal):
        return orig_message(msg, servers, extended, portal, source=SOURCE)

    def build_resolved(msg, servers):
        return orig_resolved(msg, servers, source=SOURCE)

    def build_relay(msg):
        return orig_relay(msg, source=SOURCE)

    t.build_message = build_message
    t.build_resolved = build_resolved
    t.build_relay = build_relay
    t.message_link = _b24_link


def _wrap_author() -> None:
    orig_marked = t.marked_author

    def marked_author(msg, text, cfg):
        try:
            if int((msg.get("from") or {}).get("id", -1)) in set(
                    cfg.get("author_ids") or []):
                return True
        except (TypeError, ValueError):
            pass
        return orig_marked(msg, text, cfg)

    t.marked_author = marked_author


def to_updates(messages: list[dict], users: dict,
               chat_num: int) -> list[dict]:
    """Сообщения B24 → апдейты формы Telegram (старые первыми)."""
    updates = []
    for msg in messages:
        author = users.get(msg.get("author_id"), {})
        full_name = author.get("name") or ""
        email = author.get("email") or ""
        text = msg.get("text") or ""
        try:
            stamp = int(datetime.fromisoformat(msg["date"]).timestamp())
        except (KeyError, ValueError):
            continue
        msg_id = msg.get("id")
        updates.append({"update_id": msg_id, "message": {
            "message_id": msg_id,
            "chat": {"id": chat_num},
            "from": {
                "id": msg.get("author_id"),
                "username": email.split("@")[0].lower() if email else "",
                "first_name": full_name,
                "last_name": author.get("work_position") or "",
            },
            "date": stamp,
            "text": text,
        }})
    updates.sort(key=lambda u: u["update_id"])
    return updates


def fetch_messages(client, dialog: str, limit: int) -> tuple[list[dict], dict]:
    result = client.call(
        "im.dialog.messages.get", {"DIALOG_ID": dialog, "LIMIT": limit})
    payload = result.get("result") or {}
    messages = payload.get("messages") or []
    users = {u["id"]: u for u in (payload.get("users") or [])
             if isinstance(u, dict) and "id" in u}
    return messages, users


def chat_num(dialog: str) -> int:
    try:
        return int(str(dialog).removeprefix("chat"))
    except ValueError:
        return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Оповещения по B24-чату поддержки.")
    ap.add_argument("--dry-run", action="store_true",
                    help="не отправлять, только показать")
    ap.add_argument("--reset", action="store_true",
                    help="сбросить last_id перед опросом")
    ap.add_argument("--no-extended", action="store_true",
                    help="только группы 1/14 в блоке проектов")
    ap.add_argument("--any-author", action="store_true",
                    help="не фильтровать по автору")
    ap.add_argument("--max-age", type=int, default=None,
                    help="максимальный возраст сообщения, мин (0 — без ограничения)")
    ap.add_argument("--shadow", nargs="?", const=20, type=int, default=None,
                    metavar="N", help="показать последние N записей shadow-лога")
    ap.add_argument("--limit", type=int, default=None,
                    help="сообщений за опрос (по умолчанию fetch_limit из конфига)")
    args = ap.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    cfg = load_config()
    if args.shadow is not None:
        return t.show_shadow(args.shadow, cfg)

    _wrap_builders()
    _wrap_author()

    extended = t.prj.resolve_extended(
        t.prj.load_config(), None if not args.no_extended else False)
    if not t.acquire_lock():
        t.log("пропуск: другой запуск уже работает")
        return 0
    try:
        client = b24_client()
        dialog = cfg.get("dialog_id", "chat598")
        cid = chat_num(dialog)
        last_id = 0 if args.reset else load_last_id()
        messages, users = fetch_messages(
            client, dialog, args.limit or int(cfg.get("fetch_limit", 50)))
        fresh = [m for m in messages
                 if isinstance(m.get("id"), int) and m["id"] > last_id]
        new_last = max((m["id"] for m in messages), default=last_id)
        updates = to_updates(fresh, users, cid)
        state = t.load_sent()
        t.prune_sent(state, int(cfg.get("dedupe_days", 7)))
        chain = t.load_chain(cfg)
        sent, skipped, shadow = t.process(updates, cid, cfg, state, chain,
                                          extended, args.dry_run,
                                          args.any_author, args.max_age)
        if skipped:
            t.log("пропущено без пометки автора: %d (%s)" % (
                sum(skipped.values()),
                ", ".join("%s×%d" % (name, count)
                          for name, count in sorted(skipped.items()))))
        if args.dry_run:
            t.log("dry-run: last_id, дедуп, цепочка и shadow-лог не сохранялись")
        else:
            save_last_id(new_last)
            t.save_sent(state)
            t.save_chain(chain, cfg)
        t.log(f"сообщений: {len(messages)}, новых: {len(fresh)}, "
              f"уведомлений: {sent}, last_id: {new_last}")
    except (RuntimeError, ValueError) as e:
        t.log(f"Ошибка опроса: {e}")
        return 1
    finally:
        t.release_lock()
    return 0


if __name__ == "__main__":
    sys.exit(main())

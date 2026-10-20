#!/usr/bin/env python3
"""tests/test_support_format.py — формат уведомлений ts-support/b24-support.

Запуск:  .venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import notify
import tg_support_alert as t

MSG = {"message_id": 5, "date": 1700000000, "chat": {"id": 598},
       "from": {"username": "ivan"}, "text": "p7ru1 не отвечает"}


class _Base(unittest.TestCase):
    def setUp(self):
        self.orig_block = t.projects_block
        t.projects_block = lambda *a, **k: t._bold_header(
            "Затронутые проекты (p7ru1, активные, 2):\n• a.ru\n• b.ru")
        self.addCleanup(setattr, t, "projects_block", self.orig_block)


class BuildMessage(_Base):
    def test_header_bold_and_servers(self):
        text = t.build_message(MSG, ["p7ru1"], False, {"scope": "active"})
        first = text.splitlines()[0]

        self.assertTrue(first.startswith("⚠️ **ts-support** · **p7ru1** · "))
        self.assertEqual(text.count("**") % 2, 0)

    def test_no_author_or_text_relay(self):
        # Инцидент обычно приходит и в TG, и в B24: пересказ и автор не нужны.
        text = t.build_message(MSG, ["p7ru1"], False, {"scope": "active"})

        self.assertNotIn("ivan", text)
        self.assertNotIn("не отвечает", text)

    def test_projects_label_bold(self):
        text = t.build_message(MSG, ["p7ru1"], False, {"scope": "active"})
        self.assertIn("**Затронутые проекты (p7ru1, активные, 2)**:", text)

    def test_message_link_on_own_line(self):
        msg = dict(MSG, chat={"username": "tsroom"})
        text = t.build_message(msg, ["p7ru1"], False, {"scope": "active"})
        link_lines = [ln for ln in text.splitlines() if "t.me" in ln]
        self.assertEqual(len(link_lines), 1)
        self.assertIn("**Сообщение:** https://t.me/tsroom/5", link_lines[0])

    def test_no_servers_uses_fallback_word(self):
        text = t.build_message(MSG, [], False, {"scope": "active"})
        self.assertIn("**ts-support** · **инцидент**", text)

    def test_projects_block_failure_is_bold_label(self):
        t.projects_block = lambda server, portal, extended, fallback: (
            f"**{fallback}** ({server}): список недоступен — портал недоступен")
        text = t.build_message(MSG, ["p7ru1"], False, {"scope": "active"})
        self.assertIn("**Затронутые проекты** (p7ru1)", text)


class BuildResolved(_Base):
    def test_header_and_online(self):
        text = t.build_resolved(MSG, ["p7ru1"])
        first = text.splitlines()[0]

        self.assertTrue(first.startswith("✅ **ts-support** · **p7ru1** · "))
        self.assertTrue(first.endswith("· сервер и проекты онлайн"))
        self.assertEqual(text.count("**") % 2, 0)

    def test_author_text_is_the_basis(self):
        text = t.build_resolved(MSG, ["p7ru1"])
        self.assertIn("**ivan:** p7ru1 не отвечает", text)

    def test_no_projects_block(self):
        text = t.build_resolved(MSG, ["p7ru1"])
        self.assertNotIn("Затронутые проекты", text)
        self.assertNotIn("Проекты", text)

    def test_plural_servers(self):
        text = t.build_resolved(MSG, ["p7ru1", "p7ru2"])
        self.assertIn("серверы и проекты онлайн", text)

    def test_user_text_cannot_break_markup(self):
        msg = dict(MSG, text="сервер **лежит**")
        text = t.build_resolved(msg, ["p7ru1"])

        self.assertEqual(text.count("**") % 2, 0, "непарные маркеры жирного")
        self.assertIn("сервер *лежит*", text)


class BuildRelay(_Base):
    """Безсерверный инцидент: текст сообщения без автора + ссылка на оригинал."""

    def test_header_without_server(self):
        text = t.build_relay(MSG)
        first = text.splitlines()[0]

        self.assertTrue(first.startswith("⚠️ **ts-support** · **инцидент** · "))
        self.assertEqual(text.count("**") % 2, 0)
        self.assertNotIn("Затронутые проекты", text)

    def test_text_without_author(self):
        text = t.build_relay(MSG)

        self.assertIn("p7ru1 не отвечает", text)
        self.assertNotIn("ivan", text)

    def test_message_link(self):
        msg = dict(MSG, chat={"username": "tsroom"})
        text = t.build_relay(msg)

        self.assertIn("**Сообщение:** https://t.me/tsroom/5", text)
        self.assertEqual(
            len([ln for ln in text.splitlines() if "t.me" in ln]), 1)

    def test_user_text_cannot_break_markup(self):
        msg = dict(MSG, text="сервер **лежит**")
        text = t.build_relay(msg)

        self.assertEqual(text.count("**") % 2, 0, "непарные маркеры жирного")
        self.assertIn("сервер *лежит*", text)


class BoldHeader(unittest.TestCase):
    def test_label_with_count(self):
        self.assertEqual(
            t._bold_header("Проекты (p1, активные, 3):\n• a.ru"),
            "**Проекты (p1, активные, 3)**:\n• a.ru")

    def test_label_without_colon(self):
        self.assertEqual(t._bold_header("Проекты\n• a.ru"),
                         "**Проекты**\n• a.ru")

    def test_empty_block(self):
        self.assertEqual(t._bold_header(""), "")


class ChunkedSend(unittest.TestCase):
    def test_send_uses_line_aware_chunks(self):
        sent = []
        orig_notify, orig_text = t.notify_all, t.MAX_TEXT
        t.notify_all = (lambda source, text, channels=None:
                        sent.append(text) or {"b24": "ok", "telegram": "ok"})
        t.MAX_TEXT = 80
        t.log = lambda *a, **k: None
        self.addCleanup(setattr, t, "notify_all", orig_notify)
        self.addCleanup(setattr, t, "MAX_TEXT", orig_text)

        text = "\n".join(f"• **p{i}** — **×{i}**" for i in range(20))
        t.send(text, dry_run=False)

        self.assertGreater(len(sent), 1)
        for chunk in sent:
            self.assertEqual(chunk.count("**") % 2, 0)
            self.assertNotIn("**", notify.render_telegram(chunk))
        self.assertTrue(sent[0].startswith("• **p0**"))
        self.assertTrue(sent[1].startswith("(продолжение 2)"))


if __name__ == "__main__":
    unittest.main(verbosity=2)

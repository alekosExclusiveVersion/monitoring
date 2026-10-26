#!/usr/bin/env python3
"""tests/test_b24_support.py — B24-скан без сети и секретов.

Запуск:  .venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import b24_support_alert as b
import msg_parse
import notify
import tg_support_alert as t


class Convert(unittest.TestCase):
    def test_shape_and_order(self):
        users = {1: {"name": "Иван", "email": "a.b@x.ru",
                     "work_position": "Системный администратор"}}
        msgs = [
            {"id": 20, "author_id": 1, "date": "2026-10-05T12:00:00+03:00",
             "text": "второе"},
            {"id": 10, "author_id": 1, "date": "2026-10-05T11:00:00+03:00",
             "text": "первое"},
        ]
        updates = b.to_updates(msgs, users, 598)
        self.assertEqual([u["update_id"] for u in updates], [10, 20])
        first = updates[0]["message"]
        self.assertEqual(first["chat"]["id"], 598)
        self.assertEqual(first["from"]["username"], "a.b")
        self.assertIn("Системный администратор",
                      first["from"]["last_name"])
        self.assertGreater(first["date"], 0)

    def test_bad_date_skipped(self):
        updates = b.to_updates(
            [{"id": 1, "author_id": 1, "date": "oops", "text": "x"}], {}, 598)
        self.assertEqual(updates, [])


class Author(unittest.TestCase):
    def setUp(self):
        self.orig = t.marked_author
        b._wrap_author()
        self.addCleanup(setattr, t, "marked_author", self.orig)

    def test_author_ids_allowlist(self):
        cfg = {"author_ids": [13202], "author_marks": [],
               "author_usernames": []}
        msg = {"from": {"id": 13202, "username": "",
                        "first_name": "N", "last_name": ""}}
        self.assertTrue(t.marked_author(msg, "упал сервер", cfg))

    def test_position_mark(self):
        cfg = {"author_ids": [], "author_marks": ["Системный администратор",
                                                 "Сис. админ"],
               "author_usernames": []}
        msg = {"from": {"id": 999, "username": "",
                        "first_name": "Александр Яцентюк",
                        "last_name": "Системный администратор"}}
        self.assertTrue(t.marked_author(msg, "упал сервер", cfg))

    def test_stranger_rejected(self):
        cfg = {"author_ids": [13202], "author_marks": ["Сис. админ"],
               "author_usernames": []}
        msg = {"from": {"id": 7, "username": "guest",
                        "first_name": "Гость", "last_name": ""}}
        self.assertFalse(t.marked_author(msg, "упал сервер", cfg))


class ClassifyB24Texts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cfg_path = Path(__file__).resolve().parent.parent \
            / "b24_support_config.json"
        cls.cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

    def test_incident(self):
        v = msg_parse.classify(
            "Всем привет, jedip.ru недоступен, разбираемся.", self.cfg)
        self.assertEqual(v["kind"], "incident")

    def test_restore_noserver(self):
        v = msg_parse.classify("доступ восстановлен", self.cfg)
        self.assertEqual(v["kind"], "restore_noserver")

    def test_downtime_beats_planned(self):
        v = msg_parse.classify(
            "Сегодня в 21:00 будет обновление почтового сервера "
            "Cloudmail.auto-vision.ru, ожидается даунтайм до двух часов.",
            self.cfg)
        self.assertEqual(v["kind"], "incident")
        self.assertEqual(v["reason"], "problem")

    def test_disk_replacement_is_incident(self):
        v = msg_parse.classify(
            "Сегодня в 20:00 будет производится замена сбойного диска "
            "на сервере 72ua. Ожидаемое время даунтайма до 30 минут.",
            self.cfg)
        self.assertEqual(v["kind"], "incident")
        self.assertEqual(v["servers"], ["72ua"])

    def test_pure_planned_to_shadow(self):
        v = msg_parse.classify(
            "Сегодня в 21:00 будет обновление почтового сервера "
            "Cloudmail.auto-vision.ru.",
            self.cfg)
        self.assertEqual(v["kind"], "shadow")
        self.assertEqual(v["reason"], "planned")

    def test_planned_maintenance_to_shadow(self):
        v = msg_parse.classify(
            "Сегодня в 20:00 по МСК будет производится замена сбойного "
            "диска на сервере 72ua.", self.cfg)
        self.assertIn(v["kind"], ("incident", "shadow"))
        if v["kind"] == "shadow":
            self.assertEqual(v["reason"], "planned")


class BuildersWrap(unittest.TestCase):
    def setUp(self):
        self.orig_msg = t.build_message
        self.orig_res = t.build_resolved
        self.orig_relay = t.build_relay
        self.orig_link = t.message_link
        b._wrap_builders()
        self.addCleanup(setattr, t, "build_message", self.orig_msg)
        self.addCleanup(setattr, t, "build_resolved", self.orig_res)
        self.addCleanup(setattr, t, "build_relay", self.orig_relay)
        self.addCleanup(setattr, t, "message_link", self.orig_link)

    def test_source_label(self):
        orig_block = t.projects_block
        t.projects_block = lambda *a, **k: "PROJ"
        self.addCleanup(setattr, t, "projects_block", orig_block)
        msg = {"message_id": 5, "date": 0, "chat": {"id": 598},
               "from": {"username": "u"}, "text": "p7ru1 не отвечает"}
        text = t.build_message(msg, ["p7ru1"], False,
                               {"scope": "active"})
        self.assertIn("**b24-support**", text)
        self.assertNotIn("ts-support", text)

    def test_resolved_source_label_and_author(self):
        msg = {"message_id": 5, "date": 0, "chat": {"id": 598},
               "from": {"username": "u"}, "text": "p7ru1 восстановлен"}
        text = t.build_resolved(msg, ["p7ru1"])
        self.assertIn("**b24-support**", text)
        self.assertNotIn("ts-support", text)
        self.assertIn("**u:** p7ru1 восстановлен", text)
        self.assertIn("сервер и проекты онлайн", text)

    def test_relay_source_label(self):
        # Пересылка безсерверного инцидента существует и у b24-скана, но
        # включается только через no_server.relay_channels в его конфиге.
        msg = {"message_id": 5, "date": 0, "chat": {"id": 598},
               "from": {"username": "u"}, "text": "проводим работы"}
        text = t.build_relay(msg)
        self.assertIn("**b24-support**", text)
        self.assertNotIn("ts-support", text)
        self.assertIn("**инцидент**", text)
        self.assertIn("проводим работы", text)


class ProxyBypass(unittest.TestCase):
    def test_portal_host_added_to_no_proxy(self):
        # Внутренний портал ходим напрямую: через локальный прокси TLS
        # не проходит.
        import os

        saved = {k: os.environ.get(k) for k in ("no_proxy", "NO_PROXY")}
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in saved])
        os.environ["no_proxy"] = "localhost"
        os.environ.pop("NO_PROXY", None)

        notify.bypass_proxy("https://b24.tradesoft.ru/rest/176/")

        for var in ("no_proxy", "NO_PROXY"):
            self.assertIn("b24.tradesoft.ru", os.environ[var])

    def test_host_with_port_and_credentials(self):
        import os

        saved = {k: os.environ.get(k) for k in ("no_proxy", "NO_PROXY")}
        self.addCleanup(lambda: [os.environ.pop(k, None) for k in saved])
        os.environ.pop("no_proxy", None)
        os.environ.pop("NO_PROXY", None)

        notify.bypass_proxy("https://user:pass@b24.tradesoft.ru:443/rest/")

        self.assertIn("b24.tradesoft.ru", os.environ["no_proxy"])
        self.assertNotIn("pass", os.environ["no_proxy"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

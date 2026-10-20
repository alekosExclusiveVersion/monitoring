#!/usr/bin/env python3
"""tests/test_process_policy.py — политика process() без сети и секретов.

Запуск:  .venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""

import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tg_support_alert as t

CHAT = -1001

CFG = {
    "incident": {"words": [], "stems": [], "phrases": []},
    "resolved": {
        "enabled": True,
        "words": [],
        "stems": ["восстанов"],
        "phrases": [],
        "problem_phrases": [],
        "problem_words": [],
        "problem_stems": [],
        "cooldown_seconds": 900,
    },
    "planned": {"phrases": [], "stems": [], "override": [], "override_words": []},
    "server_stems": ["p7ru1"],
    "ignore_exact": [],
    "ignore_bots": True,
    "max_message_age_minutes": 60,
    "max_messages_per_run": 5,
    "cooldown_seconds": 300,
    "dedupe_days": 7,
    "chain": {
        "enabled": True,
        "file": "logs/test_chain.json",
        "window_minutes": 720,
        "match_by_project": False,
        "apply_to_incidents": True,
    },
    "shadow": {"enabled": True, "file": "logs/test_shadow.jsonl", "max_lines": 100},
}


def update(text, mid=1):
    return {"update_id": mid, "message": {
        "message_id": mid,
        "chat": {"id": CHAT},
        "from": {"id": 7, "first_name": "Сис. админ", "username": "alxweb_ru"},
        "date": int(datetime.now().timestamp()),
        "text": text,
    }}


class ProcessPolicy(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp(prefix="ts-announce-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        self.announce = tmp / "support_announce.json"
        self.patch("announce_path", lambda cfg: self.announce)
        self.patch("announce_ttl", lambda cfg: 720)

    def patch(self, name, value):
        original = getattr(t, name)
        setattr(t, name, value)
        self.addCleanup(setattr, t, name, original)

    def patch_prj_config(self):
        original = t.prj.load_config
        t.prj.load_config = lambda: {"scope": "active"}
        self.addCleanup(setattr, t.prj, "load_config", original)

    def test_restore_without_chain_goes_to_shadow(self):
        self.patch_prj_config()
        self.patch("marked_author", lambda msg, text, cfg: True)
        self.patch("is_ignored", lambda text, cfg: False)
        self.patch("log", lambda *args: None)
        sent_calls = []
        shadow_calls = []
        self.patch("send", lambda text, dry_run, channels=None:
                   sent_calls.append((text, dry_run)))
        self.patch("shadow_log", lambda entry, cfg: shadow_calls.append(entry))

        state = {"messages": {}, "cooldown": {}}
        sent, skipped, shadow = t.process(
            [update("восстановили")], CHAT, CFG, state, {}, False, False)

        self.assertEqual((sent, shadow, skipped), (0, 1, {}))
        self.assertEqual(sent_calls, [])
        self.assertEqual(len(shadow_calls), 1)
        self.assertEqual(shadow_calls[0]["reason"], "restore_noserver")

    def test_dry_run_does_not_write_shadow_file(self):
        tmp = Path(tempfile.mkdtemp(prefix="ts-shadow-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        self.patch("BASE_DIR", tmp)
        self.patch_prj_config()
        self.patch("marked_author", lambda msg, text, cfg: True)
        self.patch("is_ignored", lambda text, cfg: False)
        self.patch("log", lambda *args: None)

        state = {"messages": {}, "cooldown": {}}
        sent, skipped, shadow = t.process(
            [update("p7ru1")], CHAT, CFG, state, {}, False, True)

        self.assertEqual((sent, shadow, skipped), (0, 1, {}))
        self.assertFalse((tmp / "logs" / "test_shadow.jsonl").exists())

    def test_shadow_does_not_touch_announce_file(self):
        tmp = Path(tempfile.mkdtemp(prefix="ts-shadow-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        self.patch("BASE_DIR", tmp)
        self.patch_prj_config()
        self.patch("marked_author", lambda msg, text, cfg: True)
        self.patch("is_ignored", lambda text, cfg: False)
        self.patch("log", lambda *args: None)

        state = {"messages": {}, "cooldown": {}}
        sent, skipped, shadow = t.process(
            [update("p7ru1")], CHAT, CFG, state, {}, False, False)

        self.assertEqual((sent, shadow, skipped), (0, 1, {}))
        self.assertFalse(self.announce.exists())


BATCH_CFG = {
    "incident": {"words": ["упал"], "stems": [], "phrases": []},
    "resolved": {
        "enabled": True,
        "words": [],
        "stems": ["восстанов", "устран"],
        "phrases": [],
        "problem_phrases": ["проблема", "ошибка"],
        "problem_words": [],
        "problem_stems": [],
        "cooldown_seconds": 900,
    },
    "planned": {"phrases": [], "stems": [], "override": [],
                "override_words": []},
    "server_stems": ["p7ru1"],
    "ignore_exact": [],
    "ignore_bots": True,
    "max_message_age_minutes": 0,
    "max_messages_per_run": 5,
    "cooldown_seconds": 300,
    "dedupe_days": 7,
    "chain": {
        "enabled": True,
        "file": "logs/test_chain.json",
        "window_minutes": 720,
        "match_by_project": False,
        "apply_to_incidents": True,
    },
    "shadow": {"enabled": True, "file": "logs/test_shadow.jsonl",
               "max_lines": 100},
}


class BatchSuppression(unittest.TestCase):
    """Инцидент + восстановление в одном батче = тишина, не рассылка."""

    def setUp(self):
        self._orig = {name: getattr(t, name) for name in
                      ("build_message", "build_resolved", "send", "log",
                       "marked_author", "is_ignored")}
        self._orig_prj = t.prj.load_config
        t.prj.load_config = lambda: {"scope": "active"}
        t.build_message = lambda *a: "INCIDENT-TEXT"
        t.build_resolved = lambda *a: "RESTORE-TEXT"
        self.sent_calls = []
        self.channel_calls = []
        t.send = lambda text, dry_run, channels=None: (
            self.sent_calls.append((text, dry_run)),
            self.channel_calls.append((text, dry_run, channels)))
        t.log = lambda *args: None
        t.marked_author = lambda msg, text, cfg: True
        t.is_ignored = lambda text, cfg: False
        tmp = Path(tempfile.mkdtemp(prefix="ts-announce-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        self.announce = tmp / "support_announce.json"
        orig_path, orig_ttl = t.announce_path, t.announce_ttl
        t.announce_path = lambda cfg: self.announce
        t.announce_ttl = lambda cfg: 720
        self.addCleanup(setattr, t, "announce_path", orig_path)
        self.addCleanup(setattr, t, "announce_ttl", orig_ttl)
        self.addCleanup(self._restore)

    def _restore(self):
        for name, fn in self._orig.items():
            setattr(t, name, fn)
        t.prj.load_config = self._orig_prj

    def fresh(self) -> str:
        """Метка времени «сейчас» — для записей цепочки."""
        return datetime.now().strftime(t.FMT)

    def run_batch(self, texts, chain=None, state=None, cfg=None):
        updates = [update(text, 100 + i) for i, text in enumerate(texts)]
        chain = {"servers": {}} if chain is None else chain
        state = {"messages": {}, "cooldown": {}} if state is None else state
        sent, skipped, shadow = t.process(
            updates, CHAT, cfg or BATCH_CFG, state, chain, False, False)
        return sent, skipped, shadow, chain, state

    def test_stale_incident_suppressed_by_later_restore(self):
        sent, _, _, chain, _ = self.run_batch(
            ["p7ru1 упал", "устранили проблему на p7ru1"])
        self.assertEqual(sent, 0)
        self.assertEqual(self.sent_calls, [])
        self.assertIn("closed", chain["servers"]["p7ru1"])

    def test_serverless_pair_fully_silent(self):
        # Конфиг без no_server.relay_channels: ни алерта, ни «холостого»
        # уведомления — оба сообщения оседают в shadow-логе.
        sent, _, shadow, _, _ = self.run_batch(
            ["упал", "проблему устранили"])
        self.assertEqual(sent, 0)
        self.assertEqual(self.sent_calls, [])
        self.assertEqual(shadow, 2)

    def test_serverless_incident_goes_to_shadow(self):
        shadow_calls = []
        orig_shadow = t.shadow_log
        t.shadow_log = lambda entry, cfg: shadow_calls.append(entry)
        self.addCleanup(setattr, t, "shadow_log", orig_shadow)

        sent, _, shadow, _, _ = self.run_batch(["упал"])

        self.assertEqual((sent, shadow), (0, 1))
        self.assertEqual(self.sent_calls, [])
        self.assertEqual(len(shadow_calls), 1)
        self.assertEqual(shadow_calls[0]["reason"], "incident_noserver")

    def test_serverless_incident_relayed_to_b24(self):
        # no_server.relay_channels: вместо «холостого» алерта — текст без
        # автора со ссылкой, и только в B24.
        cfg = dict(BATCH_CFG, no_server={"relay_channels": ["b24"]})
        shadow_calls = []
        orig_shadow = t.shadow_log
        t.shadow_log = lambda entry, cfg_: shadow_calls.append(entry)
        self.addCleanup(setattr, t, "shadow_log", orig_shadow)

        sent, _, shadow, _, _ = self.run_batch(["упал"], cfg=cfg)

        self.assertEqual((sent, shadow), (1, 1))
        self.assertEqual(len(self.channel_calls), 1)
        text, dry_run, channels = self.channel_calls[0]
        self.assertEqual(channels, ["b24"])
        self.assertIn("**инцидент**", text)
        self.assertIn("упал", text)
        self.assertNotIn("Сис. админ", text)
        self.assertEqual(shadow_calls[0]["reason"], "incident_noserver")

    def test_serverless_restore_is_not_relayed(self):
        # Восстановление без сервера остаётся в shadow-логе: пересылаем
        # только инциденты.
        cfg = dict(BATCH_CFG, no_server={"relay_channels": ["b24"]})
        sent, _, shadow, _, _ = self.run_batch(["упал", "восстановили"],
                                               cfg=cfg)

        self.assertEqual((sent, shadow), (1, 2))
        self.assertEqual([c[2] for c in self.channel_calls], [["b24"]])

    def test_serverless_relay_not_repeated(self):
        # Дедуп по message_id: одно и то же сообщение пересылается один раз.
        cfg = dict(BATCH_CFG, no_server={"relay_channels": ["b24"]})
        first, _, _, _, state = self.run_batch(["упал"], cfg=cfg)
        second, _, _, _, _ = self.run_batch(["упал"], state=state, cfg=cfg)

        self.assertEqual((first, second), (1, 0))
        self.assertEqual(len(self.channel_calls), 1)

    def test_lone_incident_still_sent(self):
        sent, _, _, chain, _ = self.run_batch(["p7ru1 упал"])
        self.assertEqual(sent, 1)
        self.assertEqual(self.sent_calls, [("INCIDENT-TEXT", False)])
        self.assertNotIn("closed", chain["servers"]["p7ru1"])

    def test_restore_for_earlier_incident_still_sent(self):
        chain = {"servers": {"p7ru1": {"since": self.fresh(),
                                       "message_id": "9", "text": "old"}}}
        sent, _, _, chain, _ = self.run_batch(["p7ru1 восстановлен"],
                                               chain=chain)
        self.assertEqual(sent, 1)
        self.assertEqual(self.sent_calls, [("RESTORE-TEXT", False)])
        self.assertIn("closed", chain["servers"]["p7ru1"])

    def test_bare_problem_noun_still_incident(self):
        # Документированное ограничение: явное "проблема" побеждает.
        sent, _, _, _, _ = self.run_batch(["была проблема на p7ru1"])
        self.assertEqual(sent, 1)

    def test_repeat_incident_suppressed_by_announce(self):
        # Один инцидент на сервер: второй скан/повтор не дублирует алерт.
        first, *_ = self.run_batch(["p7ru1 упал"])
        second, *_ = self.run_batch(["p7ru1 снова упал"])
        self.assertEqual((first, second), (1, 0))
        self.assertEqual(self.sent_calls, [("INCIDENT-TEXT", False)])

    def test_incident_after_restore_sent_again(self):
        self.run_batch(["p7ru1 упал"])
        self.run_batch(["p7ru1 восстановлен"])
        third, *_ = self.run_batch(["p7ru1 снова упал"])
        self.assertEqual(third, 1)
        self.assertEqual(len(self.sent_calls), 3)

    def test_restore_without_open_incident_is_silent(self):
        # Сервер не объявлялся — восстановление не рассылаем (только лог).
        sent, _, _, _, _ = self.run_batch(["p7ru1 восстановлен"])
        self.assertEqual(sent, 0)
        self.assertEqual(self.sent_calls, [])

    def test_announce_lock_failure_still_sends(self):
        # Занятый lock памяти объявлений не должен глушить алерт.
        def boom(*args, **kwargs):
            raise RuntimeError("занято")

        orig = t.ann.reserve
        t.ann.reserve = boom
        self.addCleanup(setattr, t.ann, "reserve", orig)

        sent, _, _, _, _ = self.run_batch(["p7ru1 упал"])
        self.assertEqual(sent, 1)
        self.assertEqual(self.sent_calls, [("INCIDENT-TEXT", False)])

    def test_restore_sent_once_across_scans(self):
        # Скан A объявил инцидент, скан B пропустил его по дедупу. Восстановление
        # пришло в оба чата — ✅ должен уйти один раз (второй скан видит
        # закрытое объявление и молчит).
        t.ann.reserve(["p7ru1"], source="ts-support", path=self.announce)

        sent_b, _, _, _, _ = self.run_batch(["p7ru1 восстановлен"])
        chain_a = {"servers": {"p7ru1": {"since": self.fresh(),
                                          "message_id": "9", "text": "old"}}}
        sent_a, _, _, _, _ = self.run_batch(["p7ru1 восстановлен"],
                                            chain=chain_a)

        self.assertEqual((sent_b, sent_a), (1, 0))
        self.assertEqual(len(self.sent_calls), 1)

    def test_restore_by_chain_when_memory_lost(self):
        # Объявления в общей памяти нет (протухло или потерялось) — верим
        # своей цепочке и всё же шлём ✅.
        chain = {"servers": {"p7ru1": {"since": self.fresh(),
                                       "message_id": "9", "text": "old"}}}
        sent, _, _, _, _ = self.run_batch(["p7ru1 восстановлен"], chain=chain)

        self.assertEqual(sent, 1)
        self.assertEqual(self.sent_calls, [("RESTORE-TEXT", False)])

    def test_stale_chain_entry_does_not_send_restore(self):
        # Запись цепочки старше окна цепочки — не основание для ✅.
        old = (datetime.now() - timedelta(hours=13)).strftime(t.FMT)
        chain = {"servers": {"p7ru1": {"since": old, "message_id": "9",
                                       "text": "old"}}}
        sent, _, _, _, _ = self.run_batch(["p7ru1 восстановлен"], chain=chain)

        self.assertEqual(sent, 0)
        self.assertEqual(self.sent_calls, [])

    def test_restore_survives_announce_lock_failure(self):
        def boom(*args, **kwargs):
            raise RuntimeError("занято")

        orig = t.ann.close
        t.ann.close = boom
        self.addCleanup(setattr, t.ann, "close", orig)

        chain = {"servers": {"p7ru1": {"since": self.fresh(),
                                       "message_id": "9", "text": "old"}}}
        sent, _, _, _, _ = self.run_batch(["p7ru1 восстановлен"], chain=chain)

        self.assertEqual(sent, 1)
        self.assertEqual(self.sent_calls, [("RESTORE-TEXT", False)])

    def test_partial_fresh_sends_only_to_missing_channel(self):
        # По этому серверу алерт уже ушёл в B24 — повтор идёт только в Telegram.
        t.ann.reserve(["p7ru1"], channels=["b24"], path=self.announce)

        sent, _, _, _, _ = self.run_batch(["p7ru1 упал"])

        self.assertEqual(sent, 1)
        self.assertEqual([c[2] for c in self.channel_calls], [["telegram"]])


if __name__ == "__main__":
    unittest.main(verbosity=2)

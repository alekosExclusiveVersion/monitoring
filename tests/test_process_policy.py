#!/usr/bin/env python3
"""tests/test_process_policy.py — политика process() без сети и секретов.

Запуск:  .venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""

import shutil
import sys
import tempfile
import unittest
from datetime import datetime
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
        "include_projects": "auto",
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
        self.patch("send", lambda text, dry_run: sent_calls.append((text, dry_run)))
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

    def test_want_projects_auto(self):
        self.assertTrue(t.want_projects("сервер и проекты онлайн", CFG, False))
        self.assertTrue(t.want_projects("восстановили", CFG, True))
        self.assertFalse(t.want_projects("восстановили", CFG, False))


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
        "include_projects": False,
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
        t.send = lambda text, dry_run: self.sent_calls.append((text, dry_run))
        t.log = lambda *args: None
        t.marked_author = lambda msg, text, cfg: True
        t.is_ignored = lambda text, cfg: False
        self.addCleanup(self._restore)

    def _restore(self):
        for name, fn in self._orig.items():
            setattr(t, name, fn)
        t.prj.load_config = self._orig_prj

    def run_batch(self, texts, chain=None, state=None):
        updates = [update(text, 100 + i) for i, text in enumerate(texts)]
        chain = {"servers": {}} if chain is None else chain
        state = {"messages": {}, "cooldown": {}} if state is None else state
        sent, skipped, shadow = t.process(
            updates, CHAT, BATCH_CFG, state, chain, False, False)
        return sent, skipped, shadow, chain, state

    def test_stale_incident_suppressed_by_later_restore(self):
        sent, _, _, chain, _ = self.run_batch(
            ["p7ru1 упал", "устранили проблему на p7ru1"])
        self.assertEqual(sent, 0)
        self.assertEqual(self.sent_calls, [])
        self.assertIn("closed", chain["servers"]["p7ru1"])

    def test_serverless_pair_fully_silent(self):
        sent, _, shadow, _, _ = self.run_batch(
            ["упал", "проблему устранили"])
        self.assertEqual(sent, 0)
        self.assertEqual(self.sent_calls, [])
        self.assertEqual(shadow, 1)

    def test_lone_incident_still_sent(self):
        sent, _, _, chain, _ = self.run_batch(["p7ru1 упал"])
        self.assertEqual(sent, 1)
        self.assertEqual(self.sent_calls, [("INCIDENT-TEXT", False)])
        self.assertNotIn("closed", chain["servers"]["p7ru1"])

    def test_restore_for_earlier_incident_still_sent(self):
        chain = {"servers": {"p7ru1": {"since": "2026-10-15 10:00:00",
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


if __name__ == "__main__":
    unittest.main(verbosity=2)

#!/usr/bin/env python3
"""tests/test_support_announce.py — общая память объявленных серверов.

Запуск:  .venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""

import json
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import support_announce as ann


class AnnounceBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ann-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = self.tmp / "support_announce.json"

    def stored(self) -> dict:
        return json.loads(self.path.read_text(encoding="utf-8"))


class Reserve(AnnounceBase):
    def test_first_reserve_returns_all_channels(self):
        fresh, channels = ann.reserve(["p7ru1"], source="ts-support",
                                      message_id=5, path=self.path)
        self.assertEqual(fresh, ["p7ru1"])
        self.assertEqual(channels, ["b24", "telegram"])

    def test_repeat_reserve_is_silent(self):
        ann.reserve(["p7ru1"], path=self.path)
        fresh, channels = ann.reserve(["p7ru1"], source="b24-support",
                                      path=self.path)
        self.assertEqual((fresh, channels), ([], []))

    def test_second_source_does_not_duplicate(self):
        # Инцидент из TG объявлен, то же сообщение пришло в B24 — тишина.
        ann.reserve(["p7ru1"], source="ts-support", path=self.path)
        fresh, _ = ann.reserve(["p7ru1"], source="b24-support", path=self.path)
        self.assertEqual(fresh, [])

    def test_only_new_servers_in_message(self):
        ann.reserve(["p7ru1"], path=self.path)
        fresh, channels = ann.reserve(["p7ru1", "p7ru2"], path=self.path)
        self.assertEqual(fresh, ["p7ru2"])
        self.assertEqual(channels, ["b24", "telegram"])

    def test_missing_channel_is_reserved(self):
        ann.reserve(["p7ru1"], channels=["b24"], path=self.path)
        fresh, channels = ann.reserve(["p7ru1"], path=self.path)
        self.assertEqual(fresh, ["p7ru1"])
        self.assertEqual(channels, ["telegram"])

    def test_empty_servers_do_not_touch_file(self):
        fresh, channels = ann.reserve([], path=self.path)
        self.assertEqual((fresh, channels), ([], []))
        self.assertFalse(self.path.exists())

    def test_metadata_saved(self):
        ann.reserve(["p7ru1"], source="ts-support", message_id=42,
                    path=self.path)
        entry = self.stored()["servers"]["p7ru1"]
        self.assertEqual(entry["source"], "ts-support")
        self.assertEqual(entry["message_id"], "42")
        self.assertEqual(sorted(entry["channels"]), ["b24", "telegram"])

    def test_dry_run_does_not_write(self):
        fresh, channels = ann.reserve(["p7ru1"], path=self.path, dry_run=True)
        self.assertEqual(fresh, ["p7ru1"])
        self.assertEqual(channels, ["b24", "telegram"])
        self.assertFalse(self.path.exists())

    def test_expired_entry_is_reserved_again(self):
        now = datetime(2026, 10, 19, 12, 0, 0)
        ann.reserve(["p7ru1"], path=self.path, now=now)
        fresh, _ = ann.reserve(["p7ru1"], path=self.path, ttl_minutes=60,
                               now=now + timedelta(minutes=61))
        self.assertEqual(fresh, ["p7ru1"])

    def test_fresh_entry_within_ttl_is_silent(self):
        now = datetime(2026, 10, 19, 12, 0, 0)
        ann.reserve(["p7ru1"], path=self.path, now=now)
        fresh, _ = ann.reserve(["p7ru1"], path=self.path, ttl_minutes=60,
                               now=now + timedelta(minutes=59))
        self.assertEqual(fresh, [])

    def test_corrupt_file_is_empty_state(self):
        self.path.write_text("{не json", encoding="utf-8")
        fresh, _ = ann.reserve(["p7ru1"], path=self.path)
        self.assertEqual(fresh, ["p7ru1"])


class Close(AnnounceBase):
    def test_close_returns_open_servers(self):
        ann.reserve(["p7ru1"], path=self.path)
        self.assertEqual(ann.close(["p7ru1"], path=self.path), ["p7ru1"])
        self.assertEqual(ann.close(["p7ru1"], path=self.path), [])

    def test_unknown_server_is_not_reported(self):
        self.assertEqual(ann.close(["p7ru1"], path=self.path), [])
        self.assertFalse(self.path.exists())

    def test_incident_after_close_is_reserved_again(self):
        ann.reserve(["p7ru1"], path=self.path)
        ann.close(["p7ru1"], path=self.path)
        fresh, _ = ann.reserve(["p7ru1"], path=self.path)
        self.assertEqual(fresh, ["p7ru1"])

    def test_close_is_per_server(self):
        ann.reserve(["p7ru1", "p7ru2"], path=self.path)
        self.assertEqual(ann.close(["p7ru1"], path=self.path), ["p7ru1"])
        self.assertIn("p7ru2", self.stored()["servers"])

    def test_dry_run_close_does_not_write(self):
        ann.reserve(["p7ru1"], path=self.path)
        before = self.path.read_bytes()
        self.assertEqual(ann.close(["p7ru1"], path=self.path, dry_run=True),
                         ["p7ru1"])
        self.assertEqual(self.path.read_bytes(), before)


class States(AnnounceBase):
    def test_absent_open_closed(self):
        ann.reserve(["p7ru1"], path=self.path)
        states = ann.states(["p7ru1", "p7ru2"], path=self.path)

        self.assertEqual(states["p7ru1"], "open")
        self.assertEqual(states["p7ru2"], "absent")

        ann.close(["p7ru1"], path=self.path)
        self.assertEqual(ann.states(["p7ru1"], path=self.path)["p7ru1"],
                         "closed")


class ClosedMarker(AnnounceBase):
    def test_closed_entry_is_kept(self):
        # Закрытое объявление помечается, а не удаляется: так второй скан
        # видит, что ✅ по этому серверу уже отправлено.
        ann.reserve(["p7ru1"], path=self.path)
        ann.close(["p7ru1"], path=self.path)

        entry = self.stored()["servers"]["p7ru1"]
        self.assertTrue(entry.get("closed"))
        self.assertIn("channels", entry)

    def test_new_incident_reopens_entry(self):
        ann.reserve(["p7ru1"], path=self.path)
        ann.close(["p7ru1"], path=self.path)

        fresh, channels = ann.reserve(["p7ru1"], path=self.path)

        self.assertEqual(fresh, ["p7ru1"])
        self.assertEqual(channels, ["b24", "telegram"])
        self.assertNotIn("closed", self.stored()["servers"]["p7ru1"])

    def test_close_twice_returns_empty(self):
        ann.reserve(["p7ru1"], path=self.path)
        self.assertEqual(ann.close(["p7ru1"], path=self.path), ["p7ru1"])
        self.assertEqual(ann.close(["p7ru1"], path=self.path), [])


class UnreadableFile(AnnounceBase):
    def test_load_raises_oserror(self):
        # Файл недоступен (занят/том отвалился) — нельзя молча считать память
        # пустой: save() затрёт чужие объявления.
        self.path.mkdir()
        with self.assertRaises(OSError):
            ann.load(self.path)

    def test_reserve_does_not_write_over_unreadable_file(self):
        self.path.mkdir()
        with self.assertRaises(OSError):
            ann.reserve(["p7ru1"], path=self.path)


class Load(AnnounceBase):
    def test_missing_file(self):
        self.assertEqual(ann.load(self.path), {"servers": {}})

    def test_garbage_entries_dropped(self):
        self.path.write_text(json.dumps(
            {"servers": {"p1": {"since": "2026-10-19 12:00:00"},
                         "bad": "строка"}}), encoding="utf-8")
        self.assertEqual(list(ann.load(self.path)["servers"]), ["p1"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

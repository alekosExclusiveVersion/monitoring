#!/usr/bin/env python3
"""tests/test_clean_client_dbs.py — фильтр кандидатов и отчёт без сети.

Запуск: .venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""

import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import clean_client_dbs as c


class Candidates(unittest.TestCase):
    def test_add_months_calendar(self):
        self.assertEqual(c.add_months(datetime(2026, 10, 14), -3),
                         datetime(2026, 7, 14))
        # конец месяца: 31 мая - 3 мес = 28/29 февраля
        self.assertEqual(c.add_months(datetime(2026, 5, 31), -3).month, 2)

    def test_mask_and_cutoff(self):
        cutoff = datetime(2026, 7, 14).timestamp()
        mask = frozenset({".bak", ".zip"})
        old = datetime(2026, 6, 1).timestamp()
        new = datetime(2026, 8, 1).timestamp()
        self.assertTrue(c.is_candidate(".bak", old, cutoff, mask))
        self.assertTrue(c.is_candidate(".ZIP", old, cutoff, mask))
        self.assertFalse(c.is_candidate(".bak", new, cutoff, mask))
        self.assertFalse(c.is_candidate(".part", old, cutoff, mask))
        self.assertFalse(c.is_candidate(".csv", old, cutoff, mask))

    def test_short_name_unc_root_fallback(self):
        # \\srv\share — корень UNC, .name пуст: показываем путь, а не пустоту
        self.assertEqual(c.short_name(r"\\srv\share"), r"\\srv\share")
        self.assertEqual(c.short_name(r"\\srv\share\a.bak"), "a.bak")

    def test_client_of(self):
        root = r"\\aisql\share\БД клиентов"
        self.assertEqual(
            c.client_of(root + r"\[3219] zcar.com.ua\110827\f.bak", root),
            "[3219] zcar.com.ua")
        self.assertEqual(c.client_of(r"\\srv\share\a.bak", root), "")
        self.assertEqual(c.client_of(r"C:\other\f.bak", root), "")

    def test_report_top10(self):
        top = [(10 * 1024 ** 3, r"\\srv\share\a.bak"),
               (512, r"\\srv\share\b.zip")]
        text = c.build_report(dry_run=False, cutoff=datetime(2026, 7, 14),
                              candidates=2, deleted=2,
                              deleted_bytes=10 * 1024 ** 3 + 512,
                              failed=[], skipped_dirs=0, top10=top,
                              seconds=5, root="R")
        self.assertIn("удалено **2 файла**", text)
        self.assertIn("**Топ:**", text)
        self.assertIn("a.bak", text)
        # шапка — первая строка, без шума
        self.assertTrue(text.splitlines()[0].startswith("🧹 БД клиентов"))

    def test_report_top10_shows_client(self):
        root = r"\\aisql\share\БД клиентов"
        top = [(10 * 1024 ** 3,
                root + r"\[3219] zcar.com.ua\110827\autointelect.bak")]
        text = c.build_report(dry_run=False, cutoff=datetime(2026, 7, 14),
                              candidates=1, deleted=1,
                              deleted_bytes=10 * 1024 ** 3,
                              failed=[], skipped_dirs=0, top10=top,
                              seconds=1, root=root)
        self.assertIn("**[3219] zcar.com.ua** · autointelect.bak", text)

    def test_report_top5_limit(self):
        root = r"\\srv\share"
        top = [(i * 1024 ** 3, root + f"\\c{i}\\f{i}.bak") for i in range(1, 9)]
        text = c.build_report(dry_run=False, cutoff=datetime(2026, 7, 14),
                              candidates=8, deleted=8, deleted_bytes=36 * 1024 ** 3,
                              failed=[], skipped_dirs=0, top10=top,
                              seconds=1, root=root)
        self.assertEqual(text.count(".bak"), 5)

    def test_report_clean_is_one_line(self):
        text = c.build_report(dry_run=False, cutoff=datetime(2026, 7, 14),
                              candidates=0, deleted=0, deleted_bytes=0,
                              failed=[], skipped_dirs=0, top10=[],
                              seconds=3, root="R")
        self.assertEqual(text, "✅ БД клиентов · **чисто** · 0 файлов · 0 папок")

    def test_report_errors_head(self):
        text = c.build_report(dry_run=False, cutoff=datetime(2026, 7, 14),
                              candidates=3, deleted=2, deleted_bytes=1024 ** 3,
                              failed=[(r"\\srv\share\c\a.bak", "файл занят")],
                              skipped_dirs=0, top10=[],
                              seconds=90, root=r"\\srv\share")
        head = text.splitlines()[0]
        self.assertTrue(head.startswith("⚠️"))
        self.assertIn("**1 ошибка**", head)
        self.assertIn("1 мин", head)
        self.assertIn("**Ошибки:**", text)
        self.assertIn("**c** · a.bak", text)

    def test_fmt_duration(self):
        self.assertEqual(c.fmt_duration(12), "12 с")
        self.assertEqual(c.fmt_duration(90), "1 мин")
        self.assertEqual(c.fmt_duration(3600), "1 ч")
        self.assertEqual(c.fmt_duration(3900), "1 ч 5 мин")

    def test_report_dryrun(self):
        text = c.build_report(dry_run=True, cutoff=datetime(2026, 7, 14),
                              candidates=1, deleted=1, deleted_bytes=100,
                              failed=[], skipped_dirs=1, top10=[],
                              seconds=1, root="R")
        self.assertTrue(text.startswith("🔍 **DRY-RUN**"))
        self.assertIn("Пропущено недоступных каталогов: 1", text)

    def test_report_dryrun_empty_is_one_line(self):
        text = c.build_report(dry_run=True, cutoff=datetime(2026, 7, 14),
                              candidates=0, deleted=0, deleted_bytes=0,
                              failed=[], skipped_dirs=0, top10=[],
                              seconds=1, root="R")
        self.assertEqual(text, "✅ БД клиентов · **чисто** · удалять нечего")

    def test_report_bold_markup_balanced(self):
        root = r"\\srv\share"
        top = [(1024 ** 3, root + r"\c\a.bak")]
        text = c.build_report(dry_run=False, cutoff=datetime(2026, 7, 14),
                              candidates=1, deleted=1, deleted_bytes=1024 ** 3,
                              failed=[], skipped_dirs=0, top10=top,
                              seconds=1, root=root)
        self.assertEqual(text.count("**") % 2, 0)

    def test_rule_text_human_readable(self):
        self.assertEqual(
            c.rule_text(datetime(2026, 7, 14), 3),
            "Удаляем файлы старше 3 месяца (созданные до 14 июля 2026)")
        self.assertIn("1 месяц", c.rule_text(datetime(2026, 7, 14), 1))
        self.assertIn("5 месяцев", c.rule_text(datetime(2026, 7, 14), 5))
        text = c.build_report(dry_run=False, cutoff=datetime(2026, 7, 14),
                              candidates=0, deleted=0, deleted_bytes=0,
                              failed=[], skipped_dirs=0, top10=[],
                              seconds=1, root="R", removed_dirs=2,
                              retention_months=3)
        self.assertIn("созданные до 14 июля 2026", text)
        self.assertNotIn("Cutoff", text)

    def test_scan_candidates(self):
        import logging
        logger = logging.getLogger("test-scan")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "client" / "1").mkdir(parents=True)
            old = root / "client" / "1" / "old.bak"
            new = root / "client" / "new.bak"
            other = root / "client" / "old.txt"
            old.write_bytes(b"1234")
            new.write_bytes(b"12")
            other.write_bytes(b"1")
            cutoff = datetime(2026, 7, 14).timestamp()
            os.utime(old, (cutoff - 86400, cutoff - 86400))
            os.utime(other, (cutoff - 86400, cutoff - 86400))
            os.utime(new, (cutoff + 86400, cutoff + 86400))
            found, skipped = c.scan_candidates(
                root, cutoff, frozenset({".bak"}), logger)
            self.assertEqual(skipped, 0)
            self.assertEqual([p for p, _, _ in found], [str(old)])

    def test_remove_empty_dirs_bottom_up(self):
        import logging
        logger = logging.getLogger("test-rmdir")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            leaf = root / "client" / "123"
            leaf.mkdir(parents=True)
            (leaf / "x.bak").write_bytes(b"1")
            nonempty = root / "other"
            nonempty.mkdir()
            (nonempty / "keep.txt").write_bytes(b"1")
            # dry-run: ничего не удаляет, но показывает кандидатов
            done, failed = c.remove_empty_dirs(root, dry_run=True,
                                               logger=logger)
            self.assertEqual((done, failed), ([], []))
            self.assertTrue(leaf.exists())
            # боевой: файл убрали вручную — папки должны уйти снизу вверх
            (leaf / "x.bak").unlink()
            done, failed = c.remove_empty_dirs(root, dry_run=False,
                                               logger=logger)
            self.assertEqual(failed, [])
            self.assertIn(str(leaf), done)
            self.assertIn(str(root / "client"), done)
            self.assertFalse(leaf.exists())
            self.assertFalse((root / "client").exists())
            # корень и непустая папка на месте
            self.assertTrue(root.exists())
            self.assertTrue((nonempty / "keep.txt").exists())

    def test_remove_empty_dirs_keeps_root(self):
        import logging
        logger = logging.getLogger("test-rmdir-root")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            done, failed = c.remove_empty_dirs(root, dry_run=False,
                                               logger=logger)
            self.assertEqual((done, failed), ([], []))
            self.assertTrue(root.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)

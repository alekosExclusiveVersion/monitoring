#!/usr/bin/env python3
"""tests/test_notify_links.py — рендер ссылок-анкоров по каналам.

Запуск: .venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from notify import render_b24, render_plain, render_telegram
from pathlib import Path as _Path
import inspect as _inspect
import notify as _notify_mod


class LinkRender(unittest.TestCase):
    def test_b24_bbcode(self):
        self.assertEqual(
            render_b24("[[График времени|https://g/d/1?from=2&to=3]]"),
            "[url=https://g/d/1?from=2&to=3]График времени[/url]")

    def test_telegram_anchor_and_escape(self):
        body = render_telegram("a<b & c\n[[График|https://g/?a=1&b=2]]")
        self.assertIn("a&lt;b &amp; c", body)
        self.assertIn('<a href="https://g/?a=1&amp;b=2">График</a>', body)

    def test_plain(self):
        self.assertEqual(
            render_plain("[[График|https://g/]]"),
            "График: https://g/")

    def test_no_markers_untouched(self):
        self.assertEqual(render_b24("просто текст"), "просто текст")
        self.assertEqual(render_telegram("просто текст"), "просто текст")


class WindowsToastPs(unittest.TestCase):
    def test_winrt_full_typename(self):
        # Короткое New-Object Windows.Data... даёт TypeNotFound на части
        # машин — скрипт обязан использовать полное имя с ContentType.
        src = _inspect.getsource(_notify_mod.send_windows_toast)
        self.assertIn("ContentType=WindowsRuntime", src)
        self.assertNotIn("New-Object Windows.Data.Xml.Dom.XmlDocument", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)

#!/usr/bin/env python3
"""tests/test_notify_links.py — рендер ссылок-анкоров по каналам.

Запуск: .venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""

import base64
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from notify import render_b24, render_plain, render_telegram
from pathlib import Path as _Path
import inspect as _inspect
import notify as _notify_mod
from unittest import mock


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

    def test_bold_b24(self):
        self.assertEqual(render_b24("⚠️ **Проценка** · окно"),
                         "⚠️ [b]Проценка[/b] · окно")

    def test_bold_telegram(self):
        self.assertEqual(render_telegram("**p1** — 25.6 с"),
                         "<b>p1</b> — 25.6 с")

    def test_bold_plain_strips_markers(self):
        self.assertEqual(render_plain("**p1** — ×12"), "p1 — ×12")

    def test_bold_and_link_together(self):
        text = "**Итог:** **p1** до **×12** [[График|https://g/?a=1&b=2]]"
        tg = render_telegram(text)
        self.assertIn("<b>Итог:</b>", tg)
        self.assertIn("<b>×12</b>", tg)
        self.assertIn('<a href="https://g/?a=1&amp;b=2">График</a>', tg)
        self.assertNotIn("**", tg)
        b24 = render_b24(text)
        self.assertIn("[b]Итог:[/b]", b24)
        self.assertIn("[url=https://g/?a=1&b=2]График[/url]", b24)
        self.assertNotIn("**", b24)
        plain = render_plain(text)
        self.assertNotIn("**", plain)
        self.assertNotIn("[[", plain)

    def test_bold_not_spanning_lines(self):
        # Маркеры не пересекают перевод строки: незакрытый ** остаётся как есть
        # и не «съедает» текст следующей строки.
        self.assertEqual(render_plain("**a\nb**"), "**a\nb**")


class NotifyAllChannels(unittest.TestCase):
    def _call(self, channels=None):
        calls = []
        with mock.patch.object(_notify_mod, "send_b24",
                               lambda text: calls.append("b24")), \
             mock.patch.object(_notify_mod, "send_telegram",
                               lambda text: calls.append("telegram")), \
             mock.patch.object(_notify_mod, "send_macos",
                               lambda title, text: calls.append("macos")):
            result = _notify_mod.notify_all("t", "x", channels)
        return calls, result

    def test_one_channel_only(self):
        calls, result = self._call(["telegram"])
        self.assertEqual(calls, ["telegram"])
        self.assertEqual(result, {"telegram": None})

    def test_default_keeps_platform_channels(self):
        calls, result = self._call()
        expected = {"b24", "telegram"}
        if sys.platform == "darwin":
            expected.add("macos")
        self.assertEqual(set(calls), expected)
        self.assertEqual(set(result), expected)

    def test_b24_only_leaves_telegram_untouched(self):
        calls, _ = self._call(["b24"])
        self.assertEqual(calls, ["b24"])


class ChunkText(unittest.TestCase):
    def test_short_text_single_chunk(self):
        self.assertEqual(_notify_mod.chunk_text("abc"), ["abc"])

    def test_empty_text_gives_one_chunk(self):
        self.assertEqual(_notify_mod.chunk_text(""), [""])

    def test_split_by_lines(self):
        text = "\n".join(f"строка {i} " + "x" * 40 for i in range(10))
        chunks = _notify_mod.chunk_text(text, limit=120)
        self.assertGreater(len(chunks), 1)
        for ch in chunks:
            self.assertLessEqual(len(ch), 120)
        self.assertEqual("".join(chunks), text)

    def test_bold_pair_not_split(self):
        text = "**жирный** " + "y" * 100
        chunks = _notify_mod.chunk_text(text, limit=60)
        for ch in chunks:
            self.assertEqual(ch.count("**") % 2, 0, f"непарный маркер: {ch!r}")

    def test_rendered_chunks_have_no_stray_markers(self):
        text = "\n".join(f"• **p{i}** — **×{i}** [[График|https://g/?a=1]]"
                         for i in range(30))
        chunks = _notify_mod.chunk_text(text, limit=200)
        for ch in chunks:
            self.assertNotIn("**", render_telegram(ch))
            self.assertNotIn("**", render_b24(ch))

    def test_link_not_split_between_chunks(self):
        # Ссылка целиком влезает в чанк, но её начало приходится на границу
        # резки — позиция сдвигается на «[[», чтобы URL не разорвался.
        url = "https://g/" + "a" * 40
        text = "x" * 50 + f" [[График|{url}]]"
        chunks = _notify_mod.chunk_text(text, limit=100)

        self.assertGreater(len(chunks), 1)
        self.assertEqual("".join(chunks), text)
        for ch in chunks:
            self.assertEqual(ch.count("[["), ch.count("]]"), ch[-40:])

    def test_oversized_link_is_cut_but_text_kept(self):
        # Ссылка длиннее лимита: разрезать её неизбежно, но текст не теряем.
        url = "https://g/" + "a" * 300
        text = f"[[График|{url}]]"
        chunks = _notify_mod.chunk_text(text, limit=100)

        self.assertGreater(len(chunks), 1)
        self.assertEqual("".join(chunks), text)


class TelegramTransport(unittest.TestCase):
    def test_long_text_is_chunked(self):
        sent = []

        def recorder(text, token, chat, thread):
            sent.append(text)

        with mock.patch.object(_notify_mod, "secret_get", lambda name: "1"), \
             mock.patch.object(_notify_mod, "_send_telegram_raw", recorder):
            _notify_mod.send_telegram(
                "\n".join(f"• **p{i}** — **×{i}**" for i in range(300)))

        self.assertGreater(len(sent), 1)
        for chunk in sent:
            self.assertEqual(chunk.count("**") % 2, 0)
            self.assertLessEqual(len(chunk), _notify_mod.CHUNK_LIMIT + 20)
        self.assertTrue(sent[1].startswith("(продолжение 2)"))

    def test_missing_thread_is_error_not_general(self):
        # Без темы сообщение ушло бы в General — это ошибка, а не тихий откат.
        def fake_secret(name):
            if name == "opencode.tg-alert-thread":
                raise RuntimeError("нет записи")
            return "1"

        env = {k: v for k, v in _notify_mod.os.environ.items()
               if k != "TG_ALLOW_GENERAL"}
        with mock.patch.object(_notify_mod, "secret_get", fake_secret), \
             mock.patch.object(_notify_mod, "_send_telegram_raw",
                               lambda *a: None), \
             mock.patch.dict(_notify_mod.os.environ, env, clear=True):
            with self.assertRaisesRegex(RuntimeError, "General"):
                _notify_mod.send_telegram("текст")

    def test_explicit_general_fallback(self):
        def fake_secret(name):
            if name == "opencode.tg-alert-thread":
                raise RuntimeError("нет записи")
            return "1"

        sent = []
        with mock.patch.object(_notify_mod, "secret_get", fake_secret), \
             mock.patch.object(_notify_mod, "_send_telegram_raw",
                               lambda text, *a: sent.append(text)), \
             mock.patch.dict(_notify_mod.os.environ,
                             {"TG_ALLOW_GENERAL": "1"}, clear=False):
            _notify_mod.send_telegram("текст")

        self.assertEqual(sent, ["текст"])


class WindowsToastPs(unittest.TestCase):
    def test_winrt_full_typename(self):
        # Короткое New-Object Windows.Data... даёт TypeNotFound на части
        # машин — скрипт обязан использовать полное имя с ContentType.
        src = _inspect.getsource(_notify_mod.send_windows_toast)
        self.assertIn("ContentType=WindowsRuntime", src)
        self.assertNotIn("New-Object Windows.Data.Xml.Dom.XmlDocument", src)

    def test_toast_body_is_plain_rendered(self):
        # В тост уходит чистый текст: маркеры ** и [[…]] не должны попадать
        # в XML как есть (иначе пользователь видит их буквально).
        src = _inspect.getsource(_notify_mod.send_windows_toast)
        self.assertIn("body = render_plain(body)", src)

    def test_toast_render_strips_markup(self):
        captured = {}

        class _Done(Exception):
            pass

        def fake_run(cmd, **kw):
            captured["ps"] = cmd[-1]
            raise _Done

        body = "⚠️ **Проценка** · [[График|https://g/?a=1]]"
        with mock.patch.object(_notify_mod.subprocess, "run", fake_run), \
             mock.patch.object(_notify_mod.os, "name", "nt"):
            with self.assertRaises(_Done):
                _notify_mod.send_windows_toast("t", body)
        xml = base64.b64decode(captured["ps"].split("FromBase64String('")[1]
                               .split("'")[0]).decode("utf-8")
        self.assertIn("Проценка", xml)
        self.assertNotIn("**", xml)
        self.assertNotIn("[[", xml)
        self.assertIn("График: https://g/?a=1", xml)

    def test_toast_long_body_cut_by_line(self):
        captured = {}

        class _Done(Exception):
            pass

        def fake_run(cmd, **kw):
            captured["ps"] = cmd[-1]
            raise _Done

        body = "\n".join(f"строка {i:03d} " + "x" * 60 for i in range(100))
        with mock.patch.object(_notify_mod.subprocess, "run", fake_run), \
             mock.patch.object(_notify_mod.os, "name", "nt"):
            with self.assertRaises(_Done):
                _notify_mod.send_windows_toast("t", body)

        xml = base64.b64decode(captured["ps"].split("FromBase64String('")[1]
                               .split("'")[0]).decode("utf-8")
        self.assertIn("\n…", xml)
        self.assertLess(len(xml), _notify_mod.TOAST_LIMIT + 500)
        # Обрезка по границе строки: последняя строка тела осталась целой.
        self.assertTrue(xml.split("\n…")[0].endswith("x" * 60))


if __name__ == "__main__":
    unittest.main(verbosity=2)

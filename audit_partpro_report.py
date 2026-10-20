#!/usr/bin/env python3
"""Программный аудит вёрстки и структуры PDF-отчёта partpro.

Визуальная проверка недоступна, поэтому проверяем числами:
  * корректность xref/trailer/ссылок объектов;
  * что весь текст внутри полей и не выходит за нижнее поле;
  * что текст внутри своих блоков (выноски, ячейки таблиц);
  * что строки не наезжают друг на друга;
  * что текст извлекается (ToUnicode) и все разделы на месте.

Запуск:  /opt/homebrew/bin/python3 audit_partpro_report.py
"""

from __future__ import annotations

import re
import sys
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import make_partpro_report as m

TOL = 0.6
events: list[dict] = []


def audit_layout() -> list[str]:
    problems: list[str] = []
    events.clear()
    page_index = {"n": 0}
    orig_flush = m.Canvas.flush
    orig_text = m.Canvas.text
    orig_rect = m.Canvas.rect

    def flush(self):
        if self.ops:
            page_index["n"] += 1
            orig_flush(self)
            events.append({"kind": "page", "page": page_index["n"]})

    def text(self, x, y, s, size, font, color):
        if s.strip():
            events.append({"kind": "text", "page": page_index["n"] + 1, "x": x,
                           "base": m.PAGE_H - y, "w": self.pdf.font(font).text_width(s, size),
                           "size": size, "s": s})
        orig_text(self, x, y, s, size, font, color)

    def rect(self, x, y, w, h, fill=None, stroke=None, lw=0.6):
        if fill:
            events.append({"kind": "rect", "page": page_index["n"] + 1, "x": x, "y": m.PAGE_H - y - h,
                           "w": w, "h": h})
        orig_rect(self, x, y, w, h, fill, stroke, lw)

    m.Canvas.flush = flush
    m.Canvas.text = text
    m.Canvas.rect = rect

    pdf = m.PDF()
    m.build(pdf)

    ascent = 0.905
    descent = 0.212
    texts = [e for e in events if e["kind"] == "text"]
    rects = [e for e in events if e["kind"] == "rect"]

    for e in texts:
        top = e["base"] + ascent * e["size"]
        bottom = e["base"] - descent * e["size"]
        left, right = e["x"], e["x"] + e["w"]
        label = e["s"][:48]
        if left < m.MARGIN_X - TOL:
            problems.append(f"стр.{e['page']} текст левее поля: {label!r}")
        if right > m.PAGE_W - m.MARGIN_X + TOL:
            problems.append(f"стр.{e['page']} текст правее поля: {label!r} (right={right:.1f})")
        if bottom < m.MARGIN_BOTTOM - 2:
            problems.append(f"стр.{e['page']} текст ниже нижнего поля: {label!r} (bottom={bottom:.1f})")
        if top > m.PAGE_H - 20:
            problems.append(f"стр.{e['page']} текст выше верхнего поля: {label!r}")
        for r in rects:
            if r["page"] != e["page"]:
                continue
            overlap_x = min(right, r["x"] + r["w"]) - max(left, r["x"])
            overlap_y = min(bottom, r["y"] + r["h"]) - max(top, r["y"])
            if overlap_x > 1 and overlap_y > 1:
                if left < r["x"] - TOL or right > r["x"] + r["w"] + TOL or \
                        top < r["y"] - TOL or bottom > r["y"] + r["h"] + TOL:
                    problems.append(f"стр.{e['page']} текст вылезает из блока: {label!r}")

    for i, a in enumerate(texts):
        at, ab = a["base"] + ascent * a["size"], a["base"] - descent * a["size"]
        for b in texts[i + 1:]:
            if b["page"] != a["page"]:
                continue
            bt, bb = b["base"] + ascent * b["size"], b["base"] - descent * b["size"]
            ox = min(a["x"] + a["w"], b["x"] + b["w"]) - max(a["x"], b["x"])
            oy = min(ab, bb) - max(at, bt)
            if ox > 0.5 and oy > 0.5:
                problems.append(
                    f"стр.{a['page']} наложение строк (oy={oy:.1f}): "
                    f"{a['s'][:26]!r} / {b['s'][:26]!r}")
                break

    pages = [e["page"] for e in events if e["kind"] == "page"]
    if len(pages) != len(pdf.pages):
        problems.append(f"страниц в событиях {len(pages)}, в документе {len(pdf.pages)}")
    for p in sorted({e["page"] for e in texts}):
        count = sum(1 for e in texts if e["page"] == p)
        if count < 8:
            problems.append(f"стр.{p} почти пустая: строк {count}")
    return problems


def audit_file(path: Path) -> tuple[list[str], str]:
    problems: list[str] = []
    data = path.read_bytes()
    if not data.startswith(b"%PDF-1.5"):
        problems.append("нет заголовка %PDF-1.5")
    if not data.rstrip().endswith(b"%%EOF"):
        problems.append("нет маркера %%EOF")

    m_ = re.search(rb"startxref\s+(\d+)", data)
    if not m_:
        return problems + ["нет startxref"], ""
    xref_at = int(m_.group(1))
    if data[xref_at:xref_at + 4] != b"xref":
        problems.append(f"startxref={xref_at} указывает не на xref")
        return problems, ""

    head = re.match(rb"xref\s+0 (\d+)\s", data[xref_at:])
    count = int(head.group(1))
    body = data[xref_at + head.end():]
    offsets = []
    for i in range(count):
        row = body[20 * i:20 * (i + 1)]
        off, gen, kind = row[:10], row[11:16], row[17:18]
        offsets.append((int(off), kind))
    declared = {int(re.match(rb"(\d+) 0 obj", data[o:o + 24]).group(1))
                for o, k in offsets[1:] if k == b"n"}
    actual = {int(x) for x in re.findall(rb"(?m)^(\d+) 0 obj", data)}
    if declared != actual:
        problems.append(f"объекты в xref != в теле: {sorted(declared ^ actual)}")
    for num, (off, kind) in enumerate(offsets[1:], start=1):
        if not re.match(rb"%d 0 obj" % num, data[off:off + len(str(num)) + 8]):
            problems.append(f"xref для объекта {num} указывает не туда (off={off})")
            break

    refs = {int(x) for x in re.findall(rb"(\d+) 0 R", data)}
    refs -= {0}
    for r in sorted(refs - actual):
        problems.append(f"ссылка на несуществующий объект {r} 0 R")
    if b"/Root 1 0 R" not in data:
        problems.append("нет /Root 1 0 R в trailer")

    return problems, ""


EXPECTED = [
    "Медленный веб-поиск на partpro.ru",
    "причина на стороне поставщиков данных",
    "1. Что было проверено",
    "2. Настройки веб-поставщиков на вашем сервере",
    "webPriceTimeLimit",
    "3. Как это видно на вашем сервере",
    "30.09 (на 10:00)",
    "4. Причина: два поставщика",
    "Forum-Auto (api.forum-auto.ru)",
    "v-avto (v_avto_ru)",
    "5. Масштаб",
    "6. Примеры ответов поставщиков",
    "7. Рекомендации",
    "Контакты",
    "Tradesoft · partpro.ru · веб-проценка",
    "Страница 1 из 2",
    "Страница 2 из 2",
]

FORBIDDEN = [
    "activation",
    "Ключ",
    "password",
    "парол",
    "tradesoft.ru",
    "p7ru2",
    "ar_partpro_partner",
    "api_key",
]


def raw_streams(data: bytes) -> list[bytes]:
    out = []
    for m_ in re.finditer(rb"stream\r?\n", data):
        start = m_.end()
        end = data.find(b"\nendstream", start)
        blob = data[start:end]
        try:
            out.append(zlib.decompress(blob))
            continue
        except zlib.error:
            pass
        out.append(blob)
    return out


def extract_text(path: Path) -> tuple[str, str]:
    data = path.read_bytes()
    gmap: dict[int, str] = {}
    pages: list[str] = []
    for body in raw_streams(data):
        if b"beginbfchar" in body:
            for gid, cp in re.findall(rb"<([0-9A-Fa-f]{4})> <([0-9A-Fa-f]{4,8})>", body):
                code = int(cp[:4], 16)
                if len(cp) == 8:
                    hi, lo = int(cp[:4], 16), int(cp[4:], 16)
                    code = 0x10000 + ((hi - 0xD800) << 10) + (lo - 0xDC00)
                gmap[int(gid, 16)] = chr(code)
        elif b" Tj" in body:
            for hexdata in re.findall(rb"<([0-9A-Fa-f]+)> Tj", body):
                line = "".join(gmap.get(int(hexdata[i:i + 4], 16), "�")
                               for i in range(0, len(hexdata), 4))
                pages.append(line)
    return " ".join(pages), " ".join(str(v) for v in gmap.values())


def main() -> int:
    path = m.OUT
    print(f"проверяю {path.name}")
    if not path.exists():
        print("ФАЙЛ НЕ НАЙДЕН")
        return 1

    all_problems: list[str] = []
    for label, fn in (("структура PDF", lambda: audit_file(path)[0]), ("вёрстка", audit_layout)):
        found = fn()
        print(f"  {label}: {'OK' if not found else str(len(found)) + ' замечаний'}")
        for p in found:
            print(f"    - {p}")
        all_problems += found

    codes, _ = extract_text(path)
    print("  извлечение текста:", "OK" if codes else "ПУСТО")
    for k in EXPECTED:
        if k not in codes:
            all_problems.append(f"не найден ключевой фрагмент: {k}")
            break
    for k in FORBIDDEN:
        if k in codes.lower():
            all_problems.append(f"обнаружен нежелательный фрагмент: {k}")
            break

    total = 0
    if all_problems:
        print(f"\nИТОГ: замечаний {len(all_problems)}")
        for p in all_problems:
            print(f"  * {p}")
        return 1
    print("\nИТОГ: замечаний нет")
    return 0


if __name__ == "__main__":
    sys.exit(main())

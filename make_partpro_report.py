#!/usr/bin/env python3
"""Генератор PDF-отчёта для клиента по инциденту веб-проценки.

Чистый Python, без внешних зависимостей: свой writer PDF со встраиванием
TrueType-шрифтов (Type0 / Identity-H / CIDFontType2), перенос строк по метрикам
шрифта, таблицы с заливкой и границами, callout-блоки, постраничная вёрстка.

Запуск:  /opt/homebrew/bin/python3 make_partpro_report.py
"""

from __future__ import annotations

import struct
import sys
import zlib
from pathlib import Path

PAGE_W = 595.28
PAGE_H = 841.89
MARGIN_X = 56.0
MARGIN_TOP = 52.0
MARGIN_BOTTOM = 54.0
CONTENT_W = PAGE_W - MARGIN_X * 2

OUT = Path(__file__).resolve().parent / "partpro-pricing-degradation-2026-09-30.pdf"
FONT_FILES = {
    "F1": ("Arial", "/System/Library/Fonts/Supplemental/Arial.ttf"),
    "F2": ("Arial-Bold", "/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
}

INK = (0.11, 0.13, 0.16)
MUTED = (0.40, 0.44, 0.49)
ACCENT = (0.10, 0.29, 0.55)
ALERT = (0.70, 0.22, 0.15)
GOOD = (0.16, 0.46, 0.28)
RULE = (0.84, 0.87, 0.90)
HEADBG = (0.90, 0.93, 0.97)
ZEBRA = (0.975, 0.982, 0.990)
CALLOUT = (0.925, 0.945, 0.975)
ALERTBG = (0.985, 0.945, 0.935)
ALERT_RULE = (0.90, 0.78, 0.74)


class TTF:
    def __init__(self, path: str) -> None:
        self.data = Path(path).read_bytes()
        self.tables: dict[str, tuple[int, int]] = {}
        for i in range(struct.unpack(">H", self.data[4:6])[0]):
            off = 12 + 16 * i
            tag = self.data[off:off + 4].decode("latin1")
            self.tables[tag] = struct.unpack(">II", self.data[off + 8:off + 16])
        head = self.tables["head"][0]
        self.units_per_em = struct.unpack(">H", self.data[head + 18:head + 20])[0]
        hhea = self.tables["hhea"][0]
        self.ascender = struct.unpack(">h", self.data[hhea + 4:hhea + 6])[0]
        self.descender = struct.unpack(">h", self.data[hhea + 6:hhea + 8])[0]
        maxp = self.tables["maxp"][0]
        self.num_glyphs = struct.unpack(">H", self.data[maxp + 4:maxp + 6])[0]
        num_h = struct.unpack(">H", self.data[hhea + 34:hhea + 36])[0]
        hmtx = self.tables["hmtx"][0]
        self.advances: list[int] = []
        last = 0
        for g in range(self.num_glyphs):
            if g < num_h:
                last = struct.unpack(">H", self.data[hmtx + 4 * g:hmtx + 4 * g + 2])[0]
            self.advances.append(last)
        self.cmap = self._read_cmap()
        self.used: dict[int, int] = {}
        self.missing: set[str] = set()

    def _read_cmap(self) -> dict[int, int]:
        base = self.tables["cmap"][0]
        picks: list[tuple[int, int, int]] = []
        for i in range(struct.unpack(">H", self.data[base + 2:base + 4])[0]):
            rec = base + 4 + 8 * i
            pid, eid = struct.unpack(">HH", self.data[rec:rec + 4])
            off = struct.unpack(">I", self.data[rec + 4:rec + 8])[0]
            fmt = struct.unpack(">H", self.data[base + off:base + off + 2])[0]
            score = {12: 4, 4: 3, 6: 2, 0: 1}.get(fmt, 0)
            if pid == 3 and eid in (10, 1):
                score += 10
            picks.append((score, fmt, base + off))
        picks.sort(reverse=True)
        for _, fmt, off in picks:
            table: dict[int, int] = {}
            if fmt == 4:
                self._read_fmt4(off, table)
            elif fmt == 12:
                self._read_fmt12(off, table)
            if table:
                return table
        return {}

    def _read_fmt4(self, off: int, table: dict[int, int]) -> None:
        seg2 = struct.unpack(">H", self.data[off + 6:off + 8])[0]
        seg = seg2 // 2
        ends = struct.unpack(f">{seg}H", self.data[off + 14:off + 14 + seg2])
        p = off + 16 + seg2
        starts = struct.unpack(f">{seg}H", self.data[p:p + seg2])
        deltas = struct.unpack(f">{seg}h", self.data[p + seg2:p + 2 * seg2])
        p += 2 * seg2
        ranges = struct.unpack(f">{seg}H", self.data[p:p + seg2])
        for i in range(seg):
            for c in range(starts[i], min(ends[i], 0xFFFF) + 1):
                if ranges[i] == 0:
                    gid = (c + deltas[i]) & 0xFFFF
                else:
                    idx = p + 2 * i + ranges[i] + 2 * (c - starts[i])
                    if idx + 2 > len(self.data):
                        continue
                    gid = struct.unpack(">H", self.data[idx:idx + 2])[0]
                    if gid:
                        gid = (gid + deltas[i]) & 0xFFFF
                if gid:
                    table.setdefault(c, gid)

    def _read_fmt12(self, off: int, table: dict[int, int]) -> None:
        for g in range(struct.unpack(">I", self.data[off + 12:off + 16])[0]):
            rec = off + 16 + 12 * g
            start, end, start_gid = struct.unpack(">III", self.data[rec:rec + 12])
            for c in range(start, min(end, start + 0x10000) + 1):
                table[c] = start_gid + (c - start)

    def gid(self, ch: str) -> int:
        cp = ord(ch)
        g = self.cmap.get(cp, 0)
        self.used[cp] = g
        if g == 0:
            self.missing.add(ch)
        return g

    def width(self, ch: str, size: float) -> float:
        return self.advances[self.gid(ch)] / self.units_per_em * size

    def text_width(self, s: str, size: float) -> float:
        return sum(self.width(c, size) for c in s)


def wrap(ttf: TTF, text: str, size: float, width: float) -> list[str]:
    out: list[str] = []
    for hard in text.split("\n"):
        if not hard:
            out.append("")
            continue
        line = ""
        for word in hard.split(" "):
            probe = word if not line else line + " " + word
            if ttf.text_width(probe, size) <= width or not line:
                line = probe
            else:
                out.append(line)
                line = word
        out.append(line)
    return out


class Canvas:
    def __init__(self, pdf: "PDF") -> None:
        self.pdf = pdf
        self.ops: list[str] = []
        self.y = MARGIN_TOP

    def new_page(self) -> None:
        self.flush()
        self.ops = []
        self.y = MARGIN_TOP

    def ensure(self, h: float) -> None:
        if self.y + h > PAGE_H - MARGIN_BOTTOM:
            self.new_page()

    def flush(self) -> None:
        if self.ops:
            self.pdf.add_page(self.ops)

    def text(self, x: float, y: float, s: str, size: float, font: str, color) -> None:
        if not s:
            return
        r, g, b = color
        ttf = self.pdf.font(font)
        hexdata = "".join("%04X" % ttf.gid(c) for c in s)
        self.ops.append(
            f"BT {r:.3f} {g:.3f} {b:.3f} rg /{font} {size:.2f} Tf "
            f"1 0 0 1 {x:.2f} {PAGE_H - y:.2f} Tm <{hexdata}> Tj ET"
        )

    def rect(self, x: float, y: float, w: float, h: float, fill=None, stroke=None, lw: float = 0.6) -> None:
        parts = [f"{x:.2f} {PAGE_H - y - h:.2f} {w:.2f} {h:.2f} re"]
        if fill:
            parts.append(f"{fill[0]:.3f} {fill[1]:.3f} {fill[2]:.3f} rg f")
        if stroke:
            parts.append(f"{stroke[0]:.3f} {stroke[1]:.3f} {stroke[2]:.3f} RG {lw:.2f} w S")
        self.ops.append("\n".join(parts))

    def hline(self, x: float, y: float, w: float, color, lw: float = 0.6) -> None:
        self.ops.append(
            f"{color[0]:.3f} {color[1]:.3f} {color[2]:.3f} RG {lw:.2f} w "
            f"{x:.2f} {PAGE_H - y:.2f} m {x + w:.2f} {PAGE_H - y:.2f} l S"
        )


class PDF:
    def __init__(self) -> None:
        self.pages: list[str] = []
        self.fonts: dict[str, TTF] = {}
        self.ps_names: dict[str, str] = {}
        for res, (ps, path) in FONT_FILES.items():
            self.ps_names[res] = ps
            self.fonts[res] = TTF(path)

    def font(self, res: str) -> TTF:
        return self.fonts[res]

    def add_page(self, ops: list[str]) -> None:
        self.pages.append(list(ops))

    def _footer(self, index: int, total: int) -> list[str]:
        buf: list[str] = []
        base = PAGE_H - 38
        c = Canvas.__new__(Canvas)
        c.pdf = self
        c.ops = buf
        c.hline(MARGIN_X, base, CONTENT_W, RULE, 0.5)
        c.text(MARGIN_X, base + 7, "Tradesoft · partpro.ru · веб-проценка", 7.6, "F1", MUTED)
        label = f"Страница {index} из {total}"
        w = self.font("F1").text_width(label, 7.6)
        c.text(PAGE_W - MARGIN_X - w, base + 7, label, 7.6, "F1", MUTED)
        return buf

    def save(self, path: Path, title: str) -> None:
        font_res = "<< /Font << " + " ".join(
            f"/{res} {3 + i * 5} 0 R" for i, res in enumerate(sorted(self.fonts))
        ) + " >> >>"
        page_base = 3 + 5 * len(self.fonts)
        total = len(self.pages)
        first_stream = page_base + 1
        kids = " ".join(f"{page_base + 2 * i} 0 R" for i in range(total))
        info_id = page_base + 2 * total

        objs: dict[int, bytes] = {
            1: b"<< /Type /Catalog /Pages 2 0 R >>",
            2: (f"<< /Type /Pages /Kids [ {kids} ] /Count {total} >>").encode(),
            info_id: (f"<< /Title {hex_text(title)} /Producer (Tradesoft report generator) "
                      f"/Creator (Tradesoft report generator) >>").encode(),
        }
        for i, res in enumerate(sorted(self.fonts)):
            base = 3 + 5 * i
            objs.update(self._font_objects(res, base))
        for i, ops in enumerate(self.pages):
            pid = page_base + 2 * i
            sid = first_stream + 2 * i
            body = "\n".join(ops + self._footer(i + 1, total)).encode("ascii", "replace")
            packed = zlib.compress(body, 9)
            objs[pid] = (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {PAGE_W:.2f} {PAGE_H:.2f}] "
                         f"/Resources {font_res} /Contents {sid} 0 R >>").encode()
            objs[sid] = (f"<< /Length {len(packed)} /Filter /FlateDecode >>\nstream\n").encode() + packed + b"\nendstream"

        out = bytearray(b"%PDF-1.5\n%\xe2\xe3\xcf\xd3\n")
        offsets: dict[int, int] = {}
        for num in sorted(objs):
            offsets[num] = len(out)
            out += f"{num} 0 obj\n".encode() + objs[num] + b"\nendobj\n"
        xref_at = len(out)
        count = max(objs) + 1
        out += f"xref\n0 {count}\n".encode() + b"0000000000 65535 f \n"
        for num in range(1, count):
            out += f"{offsets[num]:010d} 00000 n \n".encode()
        out += (f"trailer\n<< /Size {count} /Root 1 0 R /Info {info_id} 0 R >>\n"
                f"startxref\n{xref_at}\n%%EOF\n").encode()
        path.write_bytes(bytes(out))

    def _font_objects(self, res: str, base: int) -> dict[int, bytes]:
        ttf = self.fonts[res]
        ps = self.ps_names[res]
        scale = 1000.0 / ttf.units_per_em
        pairs = " ".join(
            f"{gid} [{round(ttf.advances[gid] * scale)}]"
            for _, gid in sorted(ttf.used.items()) if gid
        )
        file_obj = (f"<< /Length {len(ttf.data)} /Length1 {len(ttf.data)} /Filter /FlateDecode "
                    f"/Subtype /TrueType >>\nstream\n").encode() + zlib.compress(ttf.data, 9) + b"\nendstream"
        return {
            base: (f"<< /Type /Font /Subtype /Type0 /BaseFont /{ps} /Encoding /Identity-H "
                   f"/DescendantFonts [{base + 1} 0 R] /ToUnicode {base + 3} 0 R >>").encode(),
            base + 1: (f"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /{ps} "
                       f"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
                       f"/FontDescriptor {base + 2} 0 R /DW 1000 /W [ {pairs} ] "
                       f"/CIDToGIDMap /Identity >>").encode(),
            base + 2: (f"<< /Type /FontDescriptor /FontName /{ps} /Flags 32 "
                       f"/FontBBox [-1021 -463 1793 1232] /ItalicAngle 0 "
                       f"/Ascent {round(ttf.ascender * scale)} /Descent {round(ttf.descender * scale)} "
                       f"/CapHeight {round(ttf.ascender * scale * 0.72)} /StemV 80 "
                       f"/FontFile2 {base + 4} 0 R >>").encode(),
            base + 3: self._tounicode(ttf),
            base + 4: file_obj,
        }

    def _tounicode(self, ttf: TTF) -> bytes:
        items = [(gid, cp) for cp, gid in sorted(ttf.used.items()) if gid]
        lines = [
            "/CIDInit /ProcSet findresource begin", "12 dict begin", "begincmap",
            "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def",
            "/CMapName /Adobe-Identity-UCS def", "/CMapType 2 def",
            "1 begincodespacerange", "<0000> <FFFF>", "endcodespacerange",
        ]
        for i in range(0, len(items), 100):
            chunk = items[i:i + 100]
            lines.append(f"{len(chunk)} beginbfchar")
            for gid, cp in chunk:
                if cp > 0xFFFF:
                    v = 0xD800 + ((cp - 0x10000) >> 10)
                    v2 = 0xDC00 + ((cp - 0x10000) & 0x3FF)
                    lines.append(f"<{gid:04X}> <{v:04X}{v2:04X}>")
                else:
                    lines.append(f"<{gid:04X}> <{cp:04X}>")
            lines.append("endbfchar")
        lines += ["endcmap", "CMapName currentdict /CMap defineresource pop", "end", "end"]
        body = "\n".join(lines).encode()
        return f"<< /Length {len(body)} >>\nstream\n".encode() + body + b"\nendstream"


def hex_text(s: str) -> str:
    return "<FEFF" + s.encode("utf-16-be").hex().upper() + ">"


COL_RATIOS: dict[int, list[float]] = {}


def col_width(col: int, total: int) -> float:
    if total not in COL_RATIOS:
        if total == 2:
            COL_RATIOS[total] = [0.62, 0.38]
        elif total == 3:
            COL_RATIOS[total] = [0.52, 0.22, 0.26]
        elif total == 4:
            COL_RATIOS[total] = [0.28, 0.18, 0.34, 0.20]
        else:
            COL_RATIOS[total] = [1.0 / total] * total
    return CONTENT_W * COL_RATIOS[total][col]


def cell(text, align="left", bold=False, color=None, size=None) -> dict:
    return {"text": text, "align": align, "bold": bold, "color": color, "size": size}


class Doc:
    LEAD = 12.4
    PAD = 5.0
    ASC = 0.905
    DESC = 0.212

    def __init__(self, pdf: PDF) -> None:
        self.pdf = pdf
        self.c = Canvas(pdf)

    def ttf(self, font: str) -> TTF:
        return self.pdf.font(font)

    def para(self, text: str, size=9.6, color=INK, font="F1", leading=13.2, align="left",
             after=6.0, x=MARGIN_X, width=CONTENT_W, marker: str | None = None) -> None:
        need = leading + self.DESC * size + 2
        for i, line in enumerate(wrap(self.ttf(font), text, size, width)):
            self.c.ensure(need)
            self.c.y += leading
            if i == 0 and marker:
                self.c.text(marker[0], self.c.y, marker[1], size, font, color)
            self._line(line, x, width, size, font, color, align)
        self.c.y += after

    def _line(self, line: str, x: float, width: float, size: float, font: str, color, align: str) -> None:
        w = self.ttf(font).text_width(line, size)
        if align == "center":
            self.c.text(x + (width - w) / 2, self.c.y, line, size, font, color)
        elif align == "right":
            self.c.text(x + width - w, self.c.y, line, size, font, color)
        elif align == "justify" and len(line.split(" ")) > 1:
            words = line.split(" ")
            sw = self.ttf(font).text_width(" ", size)
            gap = (width - w) / (len(words) - 1)
            cx = x
            for i, word in enumerate(words):
                self.c.text(cx, self.c.y, word, size, font, color)
                cx += self.ttf(font).text_width(word, size)
                if i < len(words) - 1:
                    cx += sw + gap
        else:
            self.c.text(x, self.c.y, line, size, font, color)

    def heading(self, text: str) -> None:
        self.c.ensure(36)
        self.c.y += 15
        self.c.text(MARGIN_X, self.c.y, text, 12.0, "F2", ACCENT)
        self.c.y += 6
        self.c.hline(MARGIN_X, self.c.y, 32, ACCENT, 1.4)
        self.c.y += 3

    def subheading(self, text: str) -> None:
        self.c.ensure(26)
        self.c.y += 9
        self.c.text(MARGIN_X, self.c.y, text, 9.8, "F2", INK)
        self.c.y += 2

    def bullet(self, text: str, color=INK) -> None:
        self.para(text, size=9.5, color=color, leading=12.8, align="justify", after=4.5,
                  x=MARGIN_X + 16, width=CONTENT_W - 16, marker=(MARGIN_X + 1, "—"))

    def note(self, text: str) -> None:
        self.para(text, size=8.4, color=MUTED, leading=11.4, align="left", after=2.0)

    def spacer(self, h: float) -> None:
        self.c.y += h

    def box(self, text: str, bg, border, size=9.6, lead=14.4, pad=14.0) -> None:
        lines = wrap(self.ttf("F1"), text, size, CONTENT_W - 2 * pad)
        asc, desc = self.ASC * size, self.DESC * size
        first = 8 + asc
        height = first + (len(lines) - 1) * lead + desc + 9
        if self.c.y + height > PAGE_H - MARGIN_BOTTOM:
            self.c.new_page()
        top = self.c.y
        self.c.rect(MARGIN_X, top, CONTENT_W, height, bg, border, 0.7)
        for i, line in enumerate(lines):
            self.c.text(MARGIN_X + pad, top + first + i * lead, line, size, "F1", INK)
        self.c.y = top + height

    def table(self, rows: list[list[dict]], zebra=True) -> None:
        total = len(rows[0])
        sizes = [[(c.get("size") or (8.4 if r == 0 else 9.2)) for c in row] for r, row in enumerate(rows)]
        fonts = [["F2" if (r == 0 or c.get("bold")) else "F1" for c in row] for r, row in enumerate(rows)]
        lines = [[wrap(self.ttf(fonts[r][c]), rows[r][c]["text"], sizes[r][c],
                       col_width(c, total) - 2 * self.PAD) for c in range(total)]
                 for r in range(len(rows))]
        tops = [self.ASC * max(sizes[r]) + 3 for r in range(len(rows))]
        heights = [tops[r] + (max(len(ls) for ls in lines[r]) - 1) * self.LEAD
                   + self.DESC * max(sizes[r]) + 5 for r in range(len(rows))]
        if self.c.y + sum(heights) > PAGE_H - MARGIN_BOTTOM:
            self.c.new_page()
        y = self.c.y
        for r, row in enumerate(rows):
            if r == 0:
                self.c.rect(MARGIN_X, y, CONTENT_W, heights[r], HEADBG)
            elif zebra and r % 2 == 0:
                self.c.rect(MARGIN_X, y, CONTENT_W, heights[r], ZEBRA)
            self.c.hline(MARGIN_X, y + heights[r], CONTENT_W, RULE, 0.5)
            x = MARGIN_X
            for c in range(total):
                color = ACCENT if r == 0 else (row[c].get("color") or INK)
                for i, line in enumerate(lines[r][c]):
                    self._cell_line(line, x, col_width(c, total), y + tops[r] + i * self.LEAD,
                                    sizes[r][c], fonts[r][c], row[c].get("align", "left"), color)
                x += col_width(c, total)
            y += heights[r]
        self.c.y = y

    def _cell_line(self, line, x, width, y, size, font, align, color) -> None:
        w = self.ttf(font).text_width(line, size)
        if align == "right":
            self.c.text(x + width - self.PAD - w, y, line, size, font, color)
        elif align == "center":
            self.c.text(x + (width - w) / 2, y, line, size, font, color)
        else:
            self.c.text(x + self.PAD, y, line, size, font, color)

    def finish(self) -> None:
        self.c.flush()


def build(pdf: PDF) -> None:
    d = Doc(pdf)

    d.para("Техническая поддержка Tradesoft", size=8.6, color=MUTED, after=8)
    d.para("Медленный веб-поиск на partpro.ru", size=19, color=INK, font="F2", leading=25, after=4)
    d.para("Результаты проверки · 30 сентября 2026 · проект www.partpro.ru (база ar_partpro)",
           size=9.4, color=MUTED, after=8)
    d.c.hline(MARGIN_X, d.c.y, CONTENT_W, ACCENT, 1.6)
    d.c.y += 8

    d.box(
        "Вывод: причина на стороне поставщиков данных, а не на вашем сайте.\n"
        "Настройки веб-поставщиков на вашем сервере не менялись с 10 апреля 2026 года и находятся "
        "в допустимых пределах. Медленные ответы идут от двух конкретных поставщиков — данные по ним "
        "приведены ниже.",
        CALLOUT, RULE, size=9.7, lead=14.4,
    )
    d.spacer(10)

    d.heading("1. Что было проверено")
    d.para("Проверили настройки веб-поставщиков на вашем сервере, журналы проценки и поиска, а также "
           "фактические ответы поставщиков на уровне сервиса. Отдельно сверили состояние вашей площадки "
           "с общей картиной по платформе, чтобы отделить локальную проблему от внешней.", align="justify")

    d.heading("2. Настройки веб-поставщиков на вашем сервере")
    d.table([
        [cell("Параметр"), cell("Значение", "right"), cell("Последнее изменение", "right")],
        [cell("Время получения результатов (webPriceTimeLimit)"), cell("20 с", "right"),
         cell("10.04.2026", "right")],
        [cell("Время приёма списка поставщиков (webPriceFirstTimeLimit)"), cell("15 с", "right"),
         cell("10.04.2026", "right")],
        [cell("Таймаут установления соединения (connectTimeOut)"), cell("3 с", "right"),
         cell("10.04.2026", "right")],
        [cell("Параллельный поиск (csUseParallelSearch)"), cell("включён", "right"),
         cell("не менялся", "right")],
    ])
    d.note("Кэш поиска за это время не сбрасывался, значения никто не редактировал. Лимиты находятся "
           "в пределах, рекомендованных для веб-проценки.")

    d.heading("3. Как это видно на вашем сервере")
    d.para("Ниже — количество поисковых сессий и случаев превышения времени ожидания по данным журналов "
           "вашей базы за последнюю неделю.", align="justify")
    d.table([
        [cell("Дата"), cell("Поисков", "right"), cell("Превышений ожидания", "right"),
         cell("Доля", "right")],
        [cell("24.09"), cell("128", "right"), cell("10", "right"), cell("7,8 %", "right")],
        [cell("25.09"), cell("216", "right"), cell("11", "right"), cell("5,1 %", "right")],
        [cell("26.09"), cell("169", "right"), cell("2", "right"), cell("1,2 %", "right")],
        [cell("27.09"), cell("169", "right"), cell("0", "right"), cell("0 %", "right", color=GOOD)],
        [cell("28.09"), cell("272", "right"), cell("18", "right", color=ALERT),
         cell("6,6 %", "right", color=ALERT)],
        [cell("29.09"), cell("205", "right"), cell("19", "right", color=ALERT),
         cell("9,3 %", "right", color=ALERT)],
        [cell("30.09 (на 10:00)"), cell("131", "right"), cell("15", "right", color=ALERT),
         cell("11,5 %", "right", color=ALERT)],
    ])
    d.note("Среднее время веб-проценки за неделю — от 2,4 до 6,7 с. 28 сентября дополнительно "
           "зафиксировано 257 срабатываний внутреннего таймаута соединения с сервисом. Остальные ваши "
           "поставщики работают без изменений.")

    d.heading("4. Причина: два поставщика")
    d.subheading("Forum-Auto (api.forum-auto.ru)")
    d.bullet("среднее время ответа выросло с 0,07 с (28.09) до 6,58 с (30.09) — в 90 раз;")
    d.bullet("их сервер принимает соединение за 3–10 мс, затем не отвечает 31 секунду и возвращает HTTP 504;")
    d.bullet("дополнительно на 40–70 % запросов приходит их SOAP-ошибка faultcode 27 — ответ приходит "
             "быстро (0,03–0,06 с), но цена по такому запросу не возвращается.")
    d.subheading("v-avto (v_avto_ru)")
    d.bullet("ответы замедлились в 3–9 раз начиная с 27.09, при этом ошибок HTTP нет — поставщик просто "
             "дольше думает.")
    d.spacer(4)
    d.box("Все перечисленные отказы приходят со стороны поставщиков. Со стороны Tradesoft и вашего сайта "
          "сбоев в рассматриваемый период не зафиксировано: остальные поставщики отвечают штатно, "
          "а медленные ответы приходят строго от двух перечисленных.",
          ALERTBG, ALERT_RULE, size=9.6, lead=13.8)
    d.spacer(9)

    d.heading("5. Масштаб")
    d.para("За последние три дня на вашем сайте превышение времени ожидания затронуло 5,2 % проценок "
           "(21 случай Forum-Auto и 15 случаев v-avto). Аналогичная картина наблюдается на 59 проектах "
           "платформы — это подтверждает внешний характер проблемы, а не особенность вашей конфигурации.",
           align="justify")

    d.heading("6. Примеры ответов поставщиков")
    d.para("Типовые ответы по данным журналов 28–30.09 — то, что фактически приходит "
           "на запросы с вашего сайта и других проектов платформы.", align="justify")
    d.subheading("Forum-Auto — долгое ожидание и HTTP 504")
    d.bullet("соединение с api.forum-auto.ru устанавливается за 3–10 мс;")
    d.bullet("затем 31 секунда тишины, после чего приходит HTTP 504 — ответ шлюза, данных нет;")
    d.bullet("обрыва соединения с нашей стороны нет.")
    d.subheading("Forum-Auto — быстрая SOAP-ошибка")
    d.bullet("ответ за 0,03–0,06 с, но вместо цен — SOAP-ошибка faultcode 27;")
    d.bullet("таких ответов 40–70 %.")
    d.subheading("v-avto — медленный успешный ответ")
    d.bullet("HTTP-ошибок нет, ответ приходит, но в 3–9 раз медленнее обычного;")
    d.bullet("30.09 среднее время ответа — 1,87 с против 0,19 с 28.09.")

    d.heading("7. Рекомендации")
    d.bullet("Менять лимиты ожидания на вашем сайте не рекомендуем. Это увеличит время ожидания для "
             "покупателя, но не вернёт данные — поставщик их не отдаёт.")
    d.bullet("При необходимости можем временно отключить Forum-Auto на вашем сайте, чтобы поиск не ждал. "
             "Покрытие позиций при этом снизится. Скажите, если делать.")
    d.bullet("Позиции по этим двум поставщикам появятся автоматически после восстановления; отдельных "
             "действий от вас не требуется.")

    d.heading("Контакты")
    d.para("Техническая поддержка Tradesoft — по вашему обычному каналу обращений либо ответом на это "
           "сообщение.", align="justify")

    d.finish()


def main() -> int:
    pdf = PDF()
    build(pdf)
    pdf.save(OUT, "partpro.ru — медленный веб-поиск, результаты проверки")

    missing: set[str] = set()
    used = 0
    for ttf in pdf.fonts.values():
        missing |= ttf.missing
        used += len(ttf.used)
    print(f"файл:    {OUT}")
    print(f"размер:  {OUT.stat().st_size / 1024:.0f} КБ")
    print(f"страниц: {len(pdf.pages)}")
    print(f"глифов:  {used}; без глифа: {', '.join(sorted(missing)) if missing else '—'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

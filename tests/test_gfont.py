import io
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "headless"))
sys.path.insert(0, str(ROOT / "scripts"))

from gfont import GFont
from kenjoy_common import find_font


def glyph_data(ch, x=10.0):
    return struct.pack(">HHH6fI3B", ord(ch), 0, 6, 0, -100, x, 0, 5, 0, 3, 0, 1, 0)


class GFontTest(unittest.TestCase):
    def make_font(self, entries, comment=b""):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "小字库.gfont"
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.comment = comment
            for key, data in entries:
                zf.writestr(key, data)
        path.write_bytes(b"gfont-v1" + archive.getvalue())
        self.assertEqual(find_font(str(path)), path)
        font = GFont(path)
        self.addCleanup(font.close)
        return font

    def test_optional_ink_forms(self):
        from layout import Ctx, layout_paragraph
        from docx import Document
        entries = [(str(ord(c)), glyph_data(c)) for c in "20"]
        forms = {"20": [[[[1, -20], [20, -30]]], [[[1, -25], [20, -35]]]]}
        font = self.make_font(entries, b"BT-INK-1:" + json.dumps(forms).encode())
        self.assertEqual(self.make_font(entries, b"note").ink_forms, {})
        paragraph = Document().add_paragraph("20 20")
        def render():
            ctx = Ctx(font)
            layout_paragraph(ctx, paragraph, 0, 0, 80)
            return ctx.strokes
        strokes = render()
        self.assertEqual(len(strokes), 2)
        self.assertNotEqual(strokes[0].points[0][1], strokes[1].points[0][1])
        self.assertEqual(strokes, render())

    def test_invalid_ink_forms(self):
        for forms in ([], {"0": []}, {"1": [[[[0, 0], [2, 1]]]]},
                      {"0": [[[[0, 0], [1, 99]]]]}, {"0": [[[[0, 0], [1, None]]]]}):
            with self.subTest(forms=forms), self.assertRaisesRegex(ValueError, "数字变体"):
                self.make_font([("48", glyph_data("0"))], b"BT-INK-1:" + json.dumps(forms).encode())

    def test_aliases_preview_and_pen_lifts(self):
        font = self.make_font([
            ("glyphs/00065", glyph_data("A", 99)), ("65", glyph_data("A")),
            ("00066", glyph_data("B")), ("info.txt", b"metadata"),
        ])
        self.assertEqual(font.chars(), ["A", "B"])
        self.assertEqual(font.preview_chars(), "AB")
        self.assertEqual(font.glyph("A").strokes, [[(0, -100), (10, 0)], [(5, 0), (5, 0)]])
        self.assertEqual(font.glyph("B").advance, 10)

    def test_invalid_coordinates_and_lengths(self):
        for raw in [b"", glyph_data("A")[:-1], glyph_data("A", float("nan")),
                    struct.pack(">HHH", 65, 0, 3) + bytes(16)]:
            with self.subTest(raw=raw):
                font = self.make_font([("65", raw)])
                with self.assertRaisesRegex(ValueError, "字形 'A'"):
                    font.glyph("A")

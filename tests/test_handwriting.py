"""用等距的合成字形检查手写效果，不使用个人字库或设备。"""

import sys
import unittest
from pathlib import Path
from statistics import mean, pstdev

from docx import Document

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "headless"))

from gfont import Glyph
from handwriting import Letter, NATURAL, PLAIN, handwriting_for, style_page
from layout import Ctx, Stroke, layout_docx
from pageink import _line
from paper import A4, check_presets, paper_fields, with_presets


class SampleFont:
    em = 100
    ink_forms = {"20": [[[(0, -80), (40, 0), (90, -80), (100, 0)]]]}

    def __contains__(self, ch):
        return ch in "字20"

    def glyph(self, ch):
        return Glyph(ch, [[(0, -80), (65, 0)]], max_x=65)


def row(y, pitch=5):
    return [Letter("字", 5, [Stroke([(x, y), (x + 3, y + 4)])])
            for x in (20 + i * pitch for i in range(24))]


def points(line):
    return [g.strokes[0].points for g in line]


class HandwritingTest(unittest.TestCase):
    def test_profiles_and_invalid_values(self):
        saved = with_presets(dict(paper_w=190, paper_h=263, body=dict(x=25, y=32, w=150, h=200)))
        a4 = saved["paper_profiles"][A4]
        self.assertEqual(handwriting_for(a4), NATURAL)
        self.assertEqual(handwriting_for(saved), PLAIN)
        self.assertEqual(handwriting_for({"layout_mode": "flow"}), PLAIN)
        custom = dict(size=105, tighten=1, variation=30)
        a4["handwriting"] = custom
        check_presets(saved)
        self.assertEqual(handwriting_for(paper_fields(a4)), custom)
        self.assertNotIn("handwriting", paper_fields(saved))
        for bad in (None, {"size": 113}, {"tighten": -1}, {"variation": 101},
                    {"size": float("nan")}, {"tighten": True}, {"variation": "65"}):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, A4):
                a4["handwriting"] = bad
                check_presets(saved)

    def test_consistent_between_renders_but_not_repetitive(self):
        def render(style):
            lines = [row(20), row(28)]
            style_page(lines, (20, 12, 170, 270), style, 0)
            return [points(line) for line in lines]

        self.assertEqual(render(PLAIN), [points(row(20)), points(row(28))])
        first, second = render(NATURAL)
        self.assertEqual([first, second], render(NATURAL))
        xs = [a[0] for a, b in first]
        heights = [b[1] - a[1] for a, b in first]
        self.assertNotEqual(xs, [a[0] for a, b in second])
        self.assertGreater(mean(heights), 4)
        self.assertGreater(pstdev(heights), .04)
        self.assertGreater(pstdev(a[1] for a, b in first), .05)
        self.assertGreater(pstdev(r - l for l, r in zip(xs, xs[1:])), .05)
        self.assertLess(mean(r[0][0] - l[1][0] for l, r in zip(first, first[1:])), 2)

    def test_tight_rows_respect_divider_and_writing_box(self):
        lines = [row(12, 3.3), row(17, 3.3)]
        divider = Stroke([(20, 16.5), (99, 16.5)])
        style_page(lines, (20, 12, 79, 9), dict(size=112, tighten=6, variation=100),
                   0, rules=[divider])
        self.assertEqual(divider.points, [(20, 16.5), (99, 16.5)])
        for line, (top, bottom) in zip(lines, [(12, 16.4), (16.6, 21)]):
            strokes = points(line)
            self.assertTrue(all(20 - 1e-6 <= x <= 99 + 1e-6 and top - 1e-6 <= y <= bottom + 1e-6
                                for st in strokes for x, y in st))
            self.assertTrue(all(a[1][0] < b[0][0] for a, b in zip(strokes, strokes[1:])))

    def test_fixed_digit_ligature_and_tab(self):
        ctx = Ctx(SampleFont())
        ctx.handwriting = NATURAL
        chars = [dict(c=c, origin=(x, 60), bbox=(x, 46, x + 7, 60))
                 for c, x in zip("2020", (60, 67, 150, 157))]
        runs = _line(ctx, dict(dir=(1., 0.), spans=[dict(size=14, chars=chars)]))
        style_page(runs, (0, 0, 210, 297), NATURAL, 0)
        self.assertEqual([len(s.points) for s in ctx.strokes], [4, 4])
        self.assertGreater(ctx.strokes[1].points[0][0] - ctx.strokes[0].points[-1][0], 20)

    def test_flow_styling_preserves_pagination(self):
        doc = Document()
        doc.add_paragraph("字" * 110)
        def render(style):
            ctx = Ctx(SampleFont(), word_fidelity=True)
            ctx.handwriting = style
            return layout_docx(doc, ctx.font, ctx, with_headers=False,
                               max_pages=8, boxes=[(20, 12, 55, 20)] * 8)
        old, new = render(None), render(NATURAL)
        self.assertFalse(new.truncated)
        self.assertGreater(new.pages_used, 1)
        self.assertEqual([len(p) for p in old.pages], [len(p) for p in new.pages])
        self.assertEqual(len(new.strokes), 110)
        self.assertNotEqual(old.strokes, new.strokes)

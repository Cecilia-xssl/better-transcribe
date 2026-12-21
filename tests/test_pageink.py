"""定稿誊抄只依赖合成文档和测试字形，不需要 Word、个人文件或写字机。"""

import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

try:
    import pymupdf as fitz
except ImportError:
    try:
        import fitz
    except ImportError:
        fitz = None

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "headless"))

from gfont import Glyph
from layout import Ctx
from pageink import layout_fixed


class WideFont:
    em = 100

    def __contains__(self, ch):
        return ch in "ABC"

    def glyph(self, ch):
        # 刻意使用比字格更宽的字形，检查是否会与下一字相叠。
        return Glyph(ch, [[(0, -90), (180, 0)]], 180, 0)


@unittest.skipIf(fitz is None, "需要 PyMuPDF")
class FixedLayoutTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "测试稿.pdf"
        self.ctx = Ctx(WideFont())
        self.doc = fitz.open()
        self.addCleanup(self.doc.close)
        self.box = (20, 12, 170, 270)

    def render(self, limit=5):
        self.doc.save(str(self.path))
        return layout_fixed(self.path, self.ctx, self.box, limit)

    def test_line_positions_and_page_breaks(self):
        # 先写页脚，再写两行正文，两页留白不同，确保续页没被拉伸。
        for x in (100, 120):
            page = self.doc.new_page()
            page.insert_text((295, 795), "C")
            page.insert_text((100, 80), "AB")
            page.insert_text((x, 120), "C")
        res = self.render()
        self.assertFalse(res.truncated)
        self.assertEqual(res.pages_used, 2)
        first, second = res.pages
        self.assertEqual(len(first), 4)
        a, b, body, footer = [s.points for s in first]
        self.assertAlmostEqual(a[0][1], 12)
        self.assertLess(a[-1][0], b[0][0])
        self.assertGreater(footer[0][1], body[-1][1])
        self.assertEqual(first[0].points, second[0].points)
        self.assertEqual(first[-1].points, second[-1].points)
        self.assertGreater(second[2].points[0][0], body[0][0])
        self.assertEqual(res.strokes, first + second)
        self.assertTrue(all(20 - 1e-6 <= x <= 190 + 1e-6 and 12 <= y <= 282 + 1e-6
                            for st in res.strokes for x, y in st.points))

    def test_table_and_divider_no_background_or_double_inking(self):
        page = self.doc.new_page()
        page.draw_rect((0, 0, 595, 842), fill=(.8, .8, .8), color=None)
        page.draw_rect((60, 30, 535, 32), fill=(.7, 0, 0), color=None)
        page.draw_rect((60, 40, 535, 42), fill=(1, 1, 1), color=None)
        page.draw_rect((60, 60, 535, 180))
        page.draw_line((535, 60), (60, 60))
        strokes = self.render().strokes
        self.assertEqual(len(strokes), 5)
        left, right = strokes[0].points
        self.assertAlmostEqual(left[0], 20)
        self.assertAlmostEqual(right[0], 190)
        self.assertAlmostEqual(left[1], 12)
        self.assertAlmostEqual(right[1], 12)

    def test_page_limit_and_missing_glyph(self):
        for text in ("ABZ", "C"):
            self.doc.new_page().insert_text((100, 75), text)
        res = self.render(limit=1)
        self.assertEqual(len(res.pages), 1)
        self.assertEqual(len(res.strokes), 2)
        self.assertTrue(res.truncated)
        self.assertEqual(res.missing, ["Z"])

    def test_missing_entire_text_can_retry_with_fallback(self):
        self.doc.new_page().insert_text((100, 75), "Z")
        res = self.render()
        self.assertEqual(res.missing, ["Z"])
        self.assertEqual(res.pages, [[]])

    def test_disabled_image_above_text_keeps_its_space(self):
        page = self.doc.new_page()
        image = fitz.Pixmap(fitz.csRGB, (0, 0, 20, 20), False)
        image.clear_with(100)
        page.insert_image((80, 30, 140, 90), pixmap=image)
        page.insert_text((80, 150), "AB")
        res = self.render()
        self.assertEqual(res.missing, ["[图片留白]"])
        self.assertEqual(len(res.strokes), 2)
        self.assertGreater(res.strokes[0].points[0][1], 42)

    def test_body_box_validation(self):
        for box in ((0, 0, 0, 1), (10, 28, 150, 270), (2, float("nan"), 10, 10)):
            with self.assertRaises(ValueError):
                layout_fixed(self.path, self.ctx, box, 1)

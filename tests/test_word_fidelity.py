from pathlib import Path
import sys
import unittest

from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK, WD_TAB_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Mm, Pt

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "headless"))

from gfont import Glyph
from layout import Ctx, PT2MM, _plan_paragraph, layout_docx


class TestFont:
    em = 100

    def __contains__(self, char):
        return True

    def glyph(self, char):
        return Glyph(char, [[(0, -90), (70, 0)]], max_x=70)


class WordFidelityTest(unittest.TestCase):
    def setUp(self):
        self.doc = Document()
        self.ctx = Ctx(TestFont(), word_fidelity=True)
        self.style = self.doc.styles["Normal"]
        self.style.font.size = Pt(12)
        self.style.paragraph_format.space_after = Pt(0)

    def render(self, height=200, pages=5):
        return layout_docx(self.doc, self.ctx.font, self.ctx, with_headers=False,
                           max_pages=pages, boxes=[(20, 12, 170, height)] * pages)

    def test_heading_inherits_font_and_line_pitch_and_honors_direct_override(self):
        heading = self.doc.styles.add_style("标题样式", WD_STYLE_TYPE.PARAGRAPH)
        heading.base_style = self.style
        heading.font.size = Pt(22)
        heading.paragraph_format.line_spacing = Pt(32)
        heading.paragraph_format.space_after = Pt(10)
        heading.paragraph_format.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p = self.doc.add_paragraph("报告", style=heading)
        p.paragraph_format.space_after = Pt(4)
        p.add_run("摘要").font.size = Pt(15)
        plan = _plan_paragraph(self.ctx, p, 120, 11)
        line = plan.lines[0]
        self.assertAlmostEqual(line["items"][0][2], 22 * PT2MM)
        self.assertAlmostEqual(line["items"][-1][2], 15 * PT2MM)
        self.assertAlmostEqual(line["advance"], 32 * PT2MM)
        self.assertAlmostEqual(plan.height, 36 * PT2MM)
        self.assertAlmostEqual(line["left"] * 2 + line["width"], 120)
        legacy = _plan_paragraph(Ctx(self.ctx.font), p, 120, 11)
        self.assertAlmostEqual(legacy.lines[0]["items"][0][2], 11 * PT2MM)

    def test_right_tab_stop_and_bottom_rule(self):
        p = self.doc.add_paragraph("文号\t\t\t签发人")
        pf = p.paragraph_format
        pf.left_indent = Mm(5)
        pf.first_line_indent = Mm(6)
        pf.right_indent = Mm(5)
        for stop in (40, 80):
            pf.tab_stops.add_tab_stop(Mm(stop))
        pf.tab_stops.add_tab_stop(Mm(150), WD_TAB_ALIGNMENT.RIGHT)
        borders, line = OxmlElement("w:pBdr"), OxmlElement("w:bottom")
        line.set(qn("w:val"), "single")
        line.set(qn("w:space"), "4")
        borders.append(line)
        p._p.get_or_add_pPr().append(borders)
        result = self.render()
        self.assertEqual(len(result.strokes), 6)
        first, *_, last, border = result.strokes
        self.assertAlmostEqual(first.points[0][1], last.points[0][1])
        self.assertAlmostEqual(last.points[-1][0], 170, delta=0.5)
        self.assertAlmostEqual(border.points[0][0], 25, delta=0.02)
        self.assertAlmostEqual(border.points[-1][0], 185, delta=0.02)
        self.assertGreater(border.points[0][1], last.points[-1][1])

    def test_inherited_page_break_keeps_preset_top_and_no_blank_separator_page(self):
        self.doc.add_paragraph("甲").paragraph_format.space_before = Mm(20)
        self.doc.add_paragraph("　").paragraph_format.space_before = Mm(30)
        heading = self.doc.styles.add_style("另起一页", WD_STYLE_TYPE.PARAGRAPH)
        heading.base_style = self.style
        heading.paragraph_format.page_break_before = True
        heading.paragraph_format.space_before = Mm(30)
        self.doc.add_paragraph("乙", style=heading)
        result = self.render(height=20, pages=2)
        self.assertFalse(result.truncated)
        self.assertEqual([len(p) for p in result.pages], [1, 1])
        self.assertEqual(result.pages[0], result.pages[1])
        self.assertLess(result.strokes[0].points[0][1], 13)

    def test_manual_break_does_not_turn_into_line_break(self):
        p = self.doc.add_paragraph("甲")
        p.add_run().add_break(WD_BREAK.PAGE)
        p.add_run("乙\n丙")
        self.assertEqual([len(p) for p in self.render().pages], [1, 2])
        self.ctx = Ctx(TestFont(), word_fidelity=True)
        self.assertTrue(self.render(pages=1).truncated)

    def test_adjacent_paragraph_spacing_collapses(self):
        self.style.paragraph_format.line_spacing = Pt(24)
        self.doc.add_paragraph("甲").paragraph_format.space_after = Pt(10)
        self.doc.add_paragraph("乙").paragraph_format.space_before = Pt(6)
        first, last = self.render().strokes
        self.assertAlmostEqual(last.points[0][1] - first.points[0][1], 34 * PT2MM)

    def test_shared_gutter_is_replaced_by_preset_and_signature_keeps_extra_inset(self):
        body = self.doc.add_paragraph("正文")
        signature = self.doc.add_paragraph("落款")
        for p in (body, signature):
            p.paragraph_format.left_indent = Mm(21)
            p.paragraph_format.right_indent = Mm(21)
        signature.paragraph_format.right_indent = Mm(31)
        signature.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        result = self.render()
        self.assertAlmostEqual(result.strokes[0].points[0][0], 20, delta=0.5)
        self.assertAlmostEqual(result.strokes[-1].points[1][0], 180, delta=0.5)

    def test_trailing_page_break_does_not_require_another_sheet(self):
        self.doc.add_paragraph("完").add_run().add_break(WD_BREAK.PAGE)
        result = self.render(pages=1)
        self.assertFalse(result.truncated)
        self.assertEqual(len(result.pages), 1)

    def test_widow_control_moves_last_two_lines_together(self):
        p = self.doc.add_paragraph("甲\n乙\n丙\n丁")
        p.paragraph_format.line_spacing = Mm(8)
        p.paragraph_format.widow_control = True
        result = self.render(height=25)
        self.assertEqual(list(map(len, result.pages)), [2, 2])

    def test_justification_leaves_explicit_break_and_last_line_ragged(self):
        p = self.doc.add_paragraph("甲乙丙丁戊己庚\n辛壬")
        p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
        plan = _plan_paragraph(self.ctx, p, 18, 11)
        first, middle, last = plan.lines
        self.assertAlmostEqual(first["width"], 18)
        self.assertLess(middle["width"], 18)
        self.assertLess(last["width"], 18)


if __name__ == "__main__":
    unittest.main()

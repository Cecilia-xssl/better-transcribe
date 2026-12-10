from pathlib import Path
import sys
import unittest

from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.shared import Mm

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "headless"))

from gfont import Glyph
from layout import Ctx, PT2MM, char_advance_mm, draw_char, estimate_para_height, layout_paragraph, layout_table, wrap_runs
from template import render_text, text_width


class SampleFont:
    em = 100

    def __contains__(self, char):
        return char in "内观0125%，∶×x（"

    def glyph(self, char):
        width = 0 if char == "∶" else 50
        return Glyph(char, [[(0, -50), (width, 0)]], max_x=width)


class SpacingTest(unittest.TestCase):
    def test_spacing_matches_measurement_and_line_breaks(self):
        ctx = Ctx(SampleFont())
        text = "内12%，"
        before = text_width(ctx, text, 4)
        ctx.char_spacing_mm = 0.3
        self.assertAlmostEqual(text_width(ctx, text, 4) - before, 0.3 * len(text))
        self.assertEqual(len(wrap_runs([(text, 4)], before, ctx)), 2)
        self.assertAlmostEqual(draw_char(ctx, "内", 0, 7, 4), 2.3)
        strokes = render_text(ctx, "内观", 0, 7, 4)
        self.assertAlmostEqual(strokes[1].points[0][0], 2.3)

    def test_zero_width_symbol_advances(self):
        ctx = Ctx(SampleFont())
        self.assertAlmostEqual(char_advance_mm(ctx, "∶", 4), 0.48)

    def test_punctuation_has_space_on_both_sides(self):
        ctx = Ctx(SampleFont())
        ctx.char_spacing_mm = 0.55
        ctx.punctuation_spacing_mm = 0.35
        for text in ("内，观", "内×观", "内%观"):
            with self.subTest(text=text):
                strokes = render_text(ctx, text, 0, 7, 4)
                self.assertAlmostEqual(strokes[1].points[0][0] - strokes[0].points[-1][0], 0.90)
                self.assertAlmostEqual(strokes[2].points[0][0] - strokes[1].points[-1][0], 0.90)
                self.assertAlmostEqual(text_width(ctx, text, 4), 8.35)
                paragraph = Document().add_paragraph(text)
                ctx.strokes.clear()
                layout_paragraph(ctx, paragraph, 0, 0, 40, default_pt=4 / PT2MM)
                self.assertEqual(ctx.strokes[1].points[0][0], strokes[1].points[0][0])

    def test_wrap_keeps_punctuation_with_its_neighbor(self):
        ctx = Ctx(SampleFont())
        ctx.char_spacing_mm = 0.55
        ctx.punctuation_spacing_mm = 0.35
        for text, width, expected in (
            ("内观内，观", 8, ["内观", "内，", "观"]),
            ("内观（内", 9, ["内观", "（内"]),
        ):
            with self.subTest(text=text):
                lines = wrap_runs([(text, 4)], width, ctx)
                self.assertEqual(["".join(c for c, _, _ in line) for line in lines], expected)


class IndentationTest(unittest.TestCase):
    def draw(self, paragraph, width=16):
        ctx = Ctx(SampleFont())
        font_pt = 4 / PT2MM
        height = layout_paragraph(ctx, paragraph, 0, 10, width, default_pt=font_pt)
        self.assertAlmostEqual(height, estimate_para_height(ctx, paragraph, width, default_pt=font_pt))
        lines = {}
        for stroke in ctx.strokes:
            x, y = stroke.points[0]
            lines.setdefault(y, []).append(x)
        return list(lines.values())

    def test_inherited_two_character_indent_only_on_first_line(self):
        doc = Document()
        base = doc.styles.add_style("正文缩进基样式", WD_STYLE_TYPE.PARAGRAPH)
        base.element.get_or_add_pPr().get_or_add_ind().set(qn("w:firstLineChars"), "200")
        child = doc.styles.add_style("正文缩进样式", WD_STYLE_TYPE.PARAGRAPH)
        child.base_style = base
        p = doc.add_paragraph("内" * 12, style=child)
        lines = self.draw(p)
        self.assertEqual([len(line) for line in lines], [4, 8])
        self.assertEqual([line[0] for line in lines], [18, 10])
        p.paragraph_format.first_line_indent = Mm(0)
        self.assertEqual(self.draw(p)[0][0], 10)

    def test_fixed_indent_and_hanging_indent(self):
        p = Document().add_paragraph("内" * 10)
        pf = p.paragraph_format
        pf.first_line_indent = Mm(5)
        self.assertAlmostEqual(self.draw(p)[0][0], 15, delta=0.018)
        pf.left_indent = Mm(6)
        pf.first_line_indent = Mm(-4)
        self.assertAlmostEqual(self.draw(p)[0][0], 12, delta=0.018)
        self.assertAlmostEqual(self.draw(p)[1][0], 16, delta=0.018)

    def test_typed_fullwidth_spaces_remain_visible_as_indent(self):
        p = Document().add_paragraph("\u3000\u3000内观")
        self.assertEqual(self.draw(p)[0], [18, 20])

    def test_cell_paragraph_keeps_character_indent(self):
        table = Document().add_table(rows=1, cols=1)
        p = table.cell(0, 0).paragraphs[0]
        p.add_run("内观")
        p._p.get_or_add_pPr().get_or_add_ind().set(qn("w:firstLineChars"), "200")
        ctx = Ctx(SampleFont())
        layout_table(ctx, table, 0, 10, 30, default_pt=4 / PT2MM)
        self.assertAlmostEqual(ctx.strokes[-2].points[0][0], 18.8)


class TableHandwritingTest(unittest.TestCase):
    def test_repeated_digits_vary_inside_fixed_grid(self):
        doc = Document()
        table = doc.add_table(rows=4, cols=2)
        for row in table.rows:
            for cell, number in zip(row.cells, ("50", "100")):
                p = cell.paragraphs[0]
                p.alignment = WD_ALIGN_PARAGRAPH.CENTER
                p.add_run(number)

        def render(jitter):
            ctx = Ctx(SampleFont())
            ctx.jitter_pct = jitter
            ctx.char_spacing_mm = 0.55
            layout_table(ctx, table, 0, 0, 42)
            return [stroke.points for stroke in ctx.strokes]

        plain, varied = render(0), render(3)
        self.assertEqual(varied, render(3))
        self.assertEqual(len(plain), len(varied))
        grid_size = 8
        self.assertEqual(plain[:grid_size], varied[:grid_size])
        xs = [points[0][0] for points in varied[5:8]]
        ys = [points[0][1] for points in varied[:5]]
        widths = []
        offsets = []
        for row in range(4):
            start = grid_size + 5 * row
            for column, digits in enumerate((varied[start:start + 2], varied[start + 2:start + 5])):
                for stroke in digits:
                    for x, y in stroke:
                        self.assertGreater(x, xs[column] + 0.30)
                        self.assertLess(x, xs[column + 1] - 0.30)
                        self.assertGreater(y, ys[row] + 0.30)
                        self.assertLess(y, ys[row + 1] - 0.30)
            zero = varied[start + 1]
            widths.append(zero[-1][0] - zero[0][0])
            offsets.append(zero[0][1] - plain[start + 1][0][1])
        self.assertGreater(max(widths) - min(widths), 0.10)
        self.assertGreater(max(offsets) - min(offsets), 0.20)

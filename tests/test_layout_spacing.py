from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Mm

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "headless"))

from gfont import Glyph
from layout import (Ctx, PT2MM, char_advance_mm, draw_char, estimate_para_height,
                    layout_docx, layout_paragraph, layout_table, wrap_runs)
from template import render_text, text_width


class SampleFont:
    em = 100

    def __contains__(self, char):
        return char in "内观0125%，∶×x（"

    def glyph(self, char):
        width = 0 if char == "∶" else 50
        return Glyph(char, [[(0, -50), (width, 0)]], max_x=width)


class SpacingTest(unittest.TestCase):
    def test_flush_numbered_only_changes_body_sections(self):
        from layout import _paragraph_lines
        ctx = Ctx(SampleFont())
        p = Document().add_paragraph()
        p.paragraph_format.left_indent = Mm(3)
        p.paragraph_format.first_line_indent = Mm(6)
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        for text in ("一、内", "（二）内", "（1）内", "1．内", "2.内", "3、内"):
            flow = [("text", s, 4) for s in ("　", " " + text[0], text[1:])]
            def left(body):
                return _paragraph_lines(ctx, p, flow, 48, 11, 1.5, body=body)[0]["left"]
            ctx.flush_numbered = False
            original = left(True)
            ctx.flush_numbered = True
            self.assertGreater(original, 0)
            self.assertEqual(left(False), original)
            self.assertEqual(left(True), 0)
            self.assertEqual(_paragraph_lines(ctx, p, flow, 48, 11, 1.5, body=True)[0]["items"][0][1], text[0])
        for text in ("三组", "10株", "2.5%", "1．2", "（对照）"):
            flow = [("text", c, 4) for c in text]
            self.assertEqual(left(True), left(False))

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

    def test_paragraph_handles_start_end_alignment_from_libreoffice(self):
        paragraph = Document().add_paragraph("内")
        props = paragraph._p.get_or_add_pPr()
        align = props.get_or_add_jc()
        for logical, expected in (("start", 10), ("end", 24)):
            align.set(qn("w:val"), logical)
            self.assertEqual(self.draw(paragraph)[0][0], expected)
        props.append(OxmlElement("w:bidi"))
        self.assertEqual(self.draw(paragraph)[0][0], 10)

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


class TableLayoutTest(unittest.TestCase):
    def render_docx(self, doc, height, page_limit=10):
        font = SampleFont()
        ctx = Ctx(font, page_w=100, page_h=100)
        with TemporaryDirectory() as temp:
            path = Path(temp) / "排版验证.docx"
            doc.save(path)
            return layout_docx(path, font, ctx, max_pages=page_limit,
                               boxes=[(10, 5, 50, height)] * page_limit, with_headers=False)

    def test_long_paragraph_moves_whole_lines_inside_body(self):
        doc = Document()
        doc.add_paragraph("内" * 100)
        result = self.render_docx(doc, 15)
        self.assertFalse(result.truncated)
        self.assertGreater(result.pages_used, 1)
        self.assertEqual(len(result.strokes), 100)
        self.assertTrue(all(5 <= y <= 20 for st in result.strokes for _, y in st.points))
        first = self.render_docx(doc, 15, page_limit=1)
        self.assertTrue(first.truncated)
        self.assertEqual(first.strokes, result.pages[0])

    def test_heading_stays_with_following_paragraph(self):
        doc = Document()
        doc.add_paragraph("内")
        doc.add_paragraph("观").paragraph_format.keep_with_next = True
        doc.add_paragraph("内观")
        result = self.render_docx(doc, 15)
        self.assertEqual([len(page) for page in result.pages], [1, 3])

    def test_table_uses_document_alignment_and_style_fallback(self):
        doc = Document()
        table = doc.add_table(rows=1, cols=2)
        table.cell(0, 0).text = "观"
        style = doc.styles.add_style("表格居中", WD_STYLE_TYPE.TABLE)
        props = OxmlElement("w:tblPr")
        jc = OxmlElement("w:jc")
        jc.set(qn("w:val"), "center")
        props.append(jc)
        style.element.append(props)
        table.style = style

        for alignment, fraction in ((None, 0.5), (WD_TABLE_ALIGNMENT.CENTER, 0.5),
                                    (WD_TABLE_ALIGNMENT.RIGHT, 1.0), (WD_TABLE_ALIGNMENT.LEFT, 0.0)):
            with self.subTest(alignment=alignment):
                table.alignment = alignment
                ctx = Ctx(SampleFont())
                layout_table(ctx, table, 3, 10, 60)
                x0, x1 = [x for x, _ in ctx.strokes[0].points]
                self.assertAlmostEqual(x0, 10 + fraction * (60 - (x1 - x0)))

    def test_short_table_fits_remaining_page_by_its_measured_height(self):
        doc = Document()
        doc.add_paragraph("内")
        table = doc.add_table(rows=2, cols=1)
        table.cell(1, 0).text = "观"
        res = self.render_docx(doc, 24, page_limit=1)
        self.assertFalse(res.truncated)
        self.assertEqual(res.pages_used, 1)
        self.assertEqual(len(res.strokes), 7)

    def test_caption_stays_with_table_and_body_clears_the_grid(self):
        doc = Document()
        for _ in range(4):
            doc.add_paragraph("内")
        style = doc.styles.add_style("表题", WD_STYLE_TYPE.PARAGRAPH)
        style.paragraph_format.keep_with_next = True
        doc.add_paragraph("观", style=style)
        table = doc.add_table(rows=2, cols=1)
        table.cell(0, 0).text = "1"
        doc.add_paragraph("2")
        res = self.render_docx(doc, 34)
        self.assertFalse(res.truncated)
        self.assertEqual(len(res.pages), 2)
        self.assertEqual(len(res.pages[0]), 4)
        caption, first_rule, *_ = res.pages[1]
        gap = min(y for _, y in res.pages[1][-1].points) - res.pages[1][3].points[0][1]
        self.assertLess(max(y for _, y in caption.points), first_rule.points[0][1])
        self.assertGreater(gap, 2)

    def test_merged_cells_keep_only_visible_edges_and_draw_text_once(self):
        table = Document().add_table(rows=3, cols=3)
        table.cell(0, 0).merge(table.cell(1, 1)).text = "观"
        table.cell(2, 0).text = "1"
        table.cell(2, 1).text = "2"
        ctx = Ctx(SampleFont())
        layout_table(ctx, table, 0, 10, 40)
        top, horizontal_gap, full_middle, bottom, left, vertical_gap, *_ = [s.points for s in ctx.strokes]
        self.assertEqual(len(ctx.strokes), 11)
        self.assertGreater(horizontal_gap[0][0], left[0][0])
        self.assertEqual(horizontal_gap[-1][0], top[-1][0])
        self.assertEqual(vertical_gap[0][1], full_middle[0][1])
        self.assertEqual(vertical_gap[1][1], bottom[0][1])

    def test_long_table_breaks_between_rows_and_retains_merged_groups(self):
        doc = Document()
        table = doc.add_table(rows=7, cols=2)
        table.cell(1, 0).merge(table.cell(2, 0)).text = "观"
        for row in table.rows:
            row.cells[1].text = "1"
        res = self.render_docx(doc, 20)
        self.assertFalse(res.truncated)
        glyphs_per_page = [sum(x0 != x1 and y0 != y1 for ((x0, y0), (x1, y1)) in (s.points for s in page))
                           for page in res.pages]
        self.assertEqual(glyphs_per_page, [1, 3, 2, 2])
        self.assertTrue(all(5 <= y <= 25 for s in res.strokes for _, y in s.points))

    def test_page_field_uses_current_page_number_and_stays_on_paper(self):
        class PageFont(SampleFont):
            def glyph(self, char):
                width = 25 if char == "1" else 50
                return Glyph(char, [[(0, -50), (width, 0)]], max_x=width)

        doc = Document()
        footer = doc.sections[0].footer.paragraphs[0]
        field = OxmlElement("w:fldSimple")
        field.set(qn("w:instr"), "PAGE")
        footer._p.append(field)
        for _ in range(16):
            doc.add_paragraph("内")

        font = PageFont()
        ctx = Ctx(font, page_w=100, page_h=100)
        with TemporaryDirectory() as temp:
            path = Path(temp) / "带页码.docx"
            doc.save(path)
            result = layout_docx(path, font, ctx, max_pages=2, boxes=[(10, 5, 50, 90)] * 2)
        self.assertEqual(result.pages_used, 2)
        for page, width in zip(result.pages, (0.8, 1.6)):
            (x0, y0), (x1, y1) = page[0].points
            self.assertAlmostEqual(x1 - x0, width)
            self.assertTrue(95 < y0 < y1 < 100)

    def test_compacted_grid_cannot_extend_past_the_writing_area(self):
        table = Document().add_table(rows=1, cols=4)
        for cell in table.rows[0].cells:
            cell.text = "观" * 16
        ctx = Ctx(SampleFont())
        layout_table(ctx, table, 5, 10, 14)
        self.assertAlmostEqual(ctx.strokes[0].points[-1][0], 24)
        self.assertTrue(all(10 <= x <= 24 + 1e-8 for s in ctx.strokes for x, _ in s.points))

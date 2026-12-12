from hashlib import sha256
import json
from pathlib import Path
from struct import pack
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from docx import Document
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "scripts" / "headless")]
import kenjoy_common as kc
import kenjoy_transcribe
import musicxml
from layout import Ctx


class ConversionCacheTest(unittest.TestCase):
    def test_writes_distinct_caches_for_same_named_sources_and_reuses_them(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            sources = [root / folder / "同名报告.txt" for folder in ("原稿", "修改稿")]
            for i, source in enumerate(sources):
                source.parent.mkdir()
                source.write_text(f"报告版本 {i}", encoding="utf-8")
            converted = [kc.ensure_docx(source, root / "cache") for source in sources]
            self.assertNotEqual(*converted)
            for i, (src, dst) in enumerate(zip(sources, converted)):
                self.assertIn(f"报告版本 {i}", "\n".join(p.text for p in Document(dst).paragraphs))
                self.assertEqual(kc.ensure_docx(src, root / "cache"), dst)
            sources[0].write_text("再次修改", encoding="utf-8")
            updated = kc.ensure_docx(sources[0], root / "cache")
            self.assertNotEqual(updated, converted[0])
            self.assertEqual(Document(updated).paragraphs[0].text, "再次修改")

    def test_repairs_dangling_docx_relationship_only_in_cached_copy(self):
        with TemporaryDirectory() as temp:
            base = Path(temp)
            seed, source = base / "seed.docx", base / "原件.docx"
            doc = Document()
            doc.add_paragraph("报告")
            doc.save(seed)
            with ZipFile(seed) as old, ZipFile(source, "w") as new:
                for item in old.infolist():
                    data = old.read(item)
                    if item.filename == "word/_rels/document.xml.rels":
                        data = data.replace(b"</Relationships>", b'<Relationship Id="rId900" '
                                            b'Type="http://schemas.openxmlformats.org/officeDocument/2006/'
                                            b'relationships/image" Target="../NULL"/></Relationships>')
                    new.writestr(item, data)
            original = source.read_bytes()
            with self.assertRaises(KeyError):
                Document(source)
            cached = kc.ensure_docx(source, base / "cache")
            self.assertNotEqual(cached, source)
            self.assertEqual(source.read_bytes(), original)
            self.assertEqual(Document(cached).paragraphs[0].text, "报告")


def _sample_gfont(path: Path):
    with path.open("wb") as stream:
        stream.write(b"gfont-v1")
        with ZipFile(stream, "w") as z:
            for char in "AB":
                z.writestr(str(ord(char)), pack(">HHH4fI2B", ord(char), 0, 4, 0, -50, 35, 0, 2, 0, 1))


class PreviewQueueTest(unittest.TestCase):
    def test_title_must_be_printed_before_skipping_first_paragraph(self):
        doc = Document()
        p = doc.add_paragraph("一、实验目的")
        tpl = kenjoy_transcribe.PaperTemplate.from_dict({
            "paper_w": 190, "paper_h": 263, "slots": {
                k: {"x": 25, "y": 20} for k in ("实验编号", "题目")
            },
        })
        fields = {"实验编号": "实验9", "题目": "烟草的植物学形态观察"}
        self.assertFalse(kenjoy_transcribe.title_in_header(doc, tpl, fields))
        self.assertEqual(kenjoy_transcribe.report_title(doc, "原稿"), "原稿")
        p.text = "实验9 烟草的植物学形态观察"
        self.assertEqual(kenjoy_transcribe.report_title(doc, "原稿"), p.text)
        self.assertTrue(kenjoy_transcribe.title_in_header(doc, tpl, fields))
        tpl.slots["题目"].enabled = False
        self.assertFalse(kenjoy_transcribe.title_in_header(doc, tpl, fields))

    def test_incremental_preview_keeps_same_name_files_at_their_queue_positions(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            font = root / "sample.gfont"
            _sample_gfont(font)
            first, second = root / "one" / "同名.docx", root / "two" / "同名.docx"
            for path, text in ((first, "A"), (second, "BBBBB")):
                path.parent.mkdir()
                doc = Document()
                doc.add_paragraph(text)
                doc.save(path)
            base_template = json.loads((kenjoy_transcribe.TEMPLATES / "scau-report-16k.json").read_text(encoding="utf-8"))
            base_template.update(font=str(font), fallback_font="none", font_mix=[], slots={})
            live = root / "live.json"
            live.write_text(json.dumps(base_template), encoding="utf-8")
            alt = root / ".KenjoyDraw" / "mimo-outbox" / "templates" / "smaller.json"
            alt.parent.mkdir(parents=True)
            alt.write_text(json.dumps({**base_template, "paper_w": 175, "paper_h": 245}), encoding="utf-8")
            out = root / "out"
            manifest = out / "pages" / "manifest.json"
            args = ["kenjoy_transcribe", "--live-template", str(live), "--out", str(out),
                    "--dry-run", "--preview-fast", "--jitter", "0"]
            # A missing first entry may be skipped, but it must not shift
            # the paper template or index of the valid files after it.
            full = ["--file", str(root / "missing.docx"), "--file", str(first), "--file", str(second),
                    "--file-idx", "1,2,3", "--tpl-list", ",,smaller"]
            with patch.object(Path, "home", return_value=root), patch.object(sys, "argv", args + full):
                self.assertEqual(kenjoy_transcribe.main(), 0)
            page_two, page_three = (out / "pages" / f"f{idx}p1.png" for idx in (2, 3))
            with Image.open(page_two) as one, Image.open(page_three) as two:
                self.assertEqual(one.size, (2280, 3156))
                self.assertEqual(two.size, (2100, 2940))
            before = sha256(page_two.read_bytes()).digest()
            partial = ["--file", str(second), "--file-idx", "3", "--tpl-list", "smaller", "--merge-manifest"]
            with patch.object(Path, "home", return_value=root), patch.object(sys, "argv", args + partial):
                self.assertEqual(kenjoy_transcribe.main(), 0)
            records = json.loads(manifest.read_text(encoding="utf-8"))["files"]
            self.assertEqual([(r["idx"], r["source"]) for r in records], [(2, str(first)), (3, str(second))])
            self.assertEqual(sha256(page_two.read_bytes()).digest(), before)


class MusicPaginationTest(unittest.TestCase):
    def test_following_pages_restart_inside_their_own_writing_area(self):
        score = {"parts": [{"measures": [{"notes": [], "attrs": {}} for _ in range(30)]}]}
        pages, truncated = musicxml.draw_score_pages(Ctx(None), score, 5, 8, 65, 42, 30)
        self.assertGreater(len(pages), 1)
        self.assertFalse(truncated)
        self.assertTrue(all(page for page in pages))
        for page in pages:
            self.assertTrue(all(8 <= y <= 50 for s in page for _, y in s.points))
        limited, truncated = musicxml.draw_score_pages(Ctx(None), score, 5, 8, 65, 42, 2)
        self.assertEqual(len(limited), 2)
        self.assertTrue(truncated)

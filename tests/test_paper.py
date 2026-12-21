"""纸张迁移、文件队列、只读导出和预览的集成回归。"""

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "scripts" / "headless")]

import kenjoy_fixed
import kenjoy_server as server
from paper import A4, REPORT, paper_fields, queue_template, with_presets, writing_box


def legacy():
    return dict(paper_w=190, paper_h=263, body=dict(x=25, y=32, w=150, h=200),
                slots={"题目": dict(x=25, y=28, value="title", mode="formula")},
                font="personal.gfont", z_on=5.75, z_off=4.75, offset_y=2, flush_numbered=True,
                default_queue_template="默认")


def select(design, name):
    rest = dict(design["paper_profiles"])
    active = rest.pop(name)
    rest[design["paper_profile"]] = paper_fields(design)
    return {**design, **active, "paper_profile": name, "paper_profiles": rest}


class PaperProfilesTest(unittest.TestCase):
    def test_legacy_migration_and_round_trip(self):
        old = legacy()
        doc = with_presets(old)
        self.assertNotIn("paper_profile", old)
        self.assertEqual(writing_box(old, True), (5, 5, 180, 253))
        self.assertEqual(doc["paper_profile"], REPORT)
        a = select(doc, A4)
        self.assertEqual((a["paper_w"], a["paper_h"]), (210, 297))
        self.assertEqual(a["slots"], {})
        self.assertFalse(a["flush_numbered"])
        self.assertEqual(a["layout_mode"], "fixed")
        self.assertEqual(writing_box(a, True), (20, 12, 170, 270))
        a["body"]["y"] = 8.5
        report = select(a, REPORT)
        self.assertEqual(writing_box(report, False), (25, 32, 150, 200))
        self.assertEqual(report["slots"], old["slots"])
        self.assertNotIn("font", report["paper_profiles"][A4])
        restored = select(with_presets(json.loads(json.dumps(report))), A4)
        self.assertEqual(writing_box(restored, False), (20, 8.5, 170, 270))

    def test_custom_legacy_not_overwritten(self):
        original = dict(legacy(), paper_w=210, paper_h=297)
        d = with_presets(original)
        self.assertEqual(d["paper_profile"], "原有设计")
        self.assertEqual(set(d["paper_profiles"]), {A4, REPORT})
        self.assertEqual(d["slots"], original["slots"])
        self.assertEqual(d["paper_profiles"][A4]["slots"], {})

    def test_save_paper_does_not_touch_machine_or_fonts(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "user.json"
            target.write_text(json.dumps(legacy()), encoding="utf-8")
            data = select(with_presets(legacy()), A4)
            data.update(font="changed", z_on=9, offset_y=40)
            with (patch.object(server, "TEMPLATE", target), patch.object(server, "OUTBOX", root),
                  patch.object(server.Handler, "_json") as reply):
                handler = server.Handler.__new__(server.Handler)
                handler._post("save-paper", data)
                reply.assert_called_once_with({"ok": True})
                saved = server._load_template()
            self.assertEqual(saved["paper_profile"], A4)
            for k in ("font", "z_on", "offset_y"):
                self.assertEqual(saved[k], legacy()[k])
            self.assertEqual(json.loads(next((root / "backups").glob("*.json")).read_text()), legacy())

    def test_invalid_or_unsafe_profile_rejected_before_write(self):
        for bad in (-1, 300, float("nan"), float("inf")):
            d = with_presets(legacy())
            d["paper_profiles"][A4]["body"]["y"] = bad
            self.assertIsNotNone(server._valid_template(d))
        d = with_presets(legacy())
        d["paper_profiles"][A4]["z_on"] = 1
        self.assertIsNotNone(server._valid_template(d))

    def test_queue_preserves_explicit_overrides(self):
        doc = with_presets(legacy())
        self.assertEqual(queue_template({"tpl": ""}, doc), "")
        self.assertEqual(queue_template({"tpl": "默认"}, {**doc, "default_queue_template": ""}), "默认")
        q = [dict(path="a", tpl="", follow_paper=True), dict(path="b", tpl="独立"),
             dict(path="c", tpl="", follow_paper=False)]
        with patch.object(server, "_queue_load", return_value=q):
            self.assertEqual(server._task_args({"tpl": doc})[-1], "默认,独立,")
            self.assertEqual(server._task_args({"tpl": {**doc, "default_queue_template": ""}})[-1],
                             ",独立,")

    def test_pdf_cache_uses_an_isolated_copy_and_invalidates_on_edit(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "作业 (1) !&.docx"
            source.write_bytes(b"first")
            def export(copy, target):
                self.assertNotEqual(copy, source)
                target.write_bytes(b"pdf:" + copy.read_bytes())
            with patch.object(kenjoy_fixed, "_export_pdf", side_effect=export) as renderer:
                first = kenjoy_fixed.fixed_pdf(source, root / "cache")
                self.assertEqual(kenjoy_fixed.fixed_pdf(source, root / "cache"), first)
                self.assertEqual(source.read_bytes(), b"first")
                source.write_bytes(b"again")
                second = kenjoy_fixed.fixed_pdf(source, root / "cache")
                self.assertEqual(renderer.call_count, 2)
                self.assertNotEqual(first, second)
                self.assertEqual(second.read_bytes(), b"pdf:again")
                self.assertEqual(kenjoy_fixed.fixed_pdf(second), second)

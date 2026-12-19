import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "headless"))

from gcode import GCodeConfig, estimate_pages_seconds, estimate_seconds
from orderstrokes import reorder, travel_mm
from layout import Stroke


def hatch_rows(rows=8, width=40.0, gap=2.0, flip=False):
    """逐行左→右的排线（flip=True 时每行反向，模拟已蛇形）。"""
    out = []
    for r in range(rows):
        y = 10.0 + r * gap
        pts = [(0.0, y), (width, y)]
        out.append(list(reversed(pts)) if flip and r % 2 else pts)
    return out


class OrderStrokesTest(unittest.TestCase):
    def test_reorder_cuts_travel_for_plain_rows(self):
        rows = hatch_rows()
        before = travel_mm(rows)
        after = travel_mm(reorder(rows))
        self.assertLess(after, before * 0.5)
        self.assertLess(after, 20.0)   # 蛇形≈ 行距 2mm × 7

    def test_reorder_keeps_all_points(self):
        rows = [Stroke(p) for p in hatch_rows(5)]
        out = reorder(rows)
        self.assertEqual(len(out), 5)
        keyed = sorted(tuple(sorted(s.points)) for s in out)
        self.assertEqual(keyed, sorted(tuple(sorted(s.points)) for s in rows))

    def test_reorder_respects_start_position(self):
        rows = hatch_rows(3, width=10.0, gap=1.0)
        out = reorder(rows, start=(10.0, 10.0))   # 右端起笔 → 首条应翻转为右→左
        self.assertEqual(out[0][0], (10.0, 10.0))
        self.assertEqual(out[0][-1], (0.0, 10.0))


class EstimateTimeTest(unittest.TestCase):
    def cfg(self, **kw):
        base = dict(feed=6000.0, travel=6000.0, z_on=4.0, z_off=3.0,
                    machine_w=190.0, machine_h=263.0, origin=(0.0, 0.0),
                    park_x=180.0, park_y=-3.0)
        base.update(kw)
        return GCodeConfig(**base)

    def test_straight_line_time_is_draw_time(self):
        # 从停靠点起笔的 10mm 直线：耗时≈ 画线 0.1s + 落笔/抬笔
        stroke = Stroke([(180.0, -3.0), (190.0, -3.0)])
        t = estimate_seconds([stroke], self.cfg(), include_preheat=False, end_park=False)
        self.assertGreaterEqual(t, 0.1)
        self.assertLess(t, 0.5)

    def test_time_scales_with_feed(self):
        stroke = Stroke([(10.0, 10.0), (110.0, 10.0)])   # 100mm
        slow = estimate_seconds([stroke], self.cfg(feed=3000.0), include_preheat=False, end_park=False)
        fast = estimate_seconds([stroke], self.cfg(feed=6000.0), include_preheat=False, end_park=False)
        self.assertGreater(slow, fast)
        self.assertLess(fast, slow)

    def test_preheat_adds_time(self):
        stroke = Stroke([(10.0, 10.0), (20.0, 10.0)])
        with_p = estimate_seconds([stroke], self.cfg(), include_preheat=True, end_park=False)
        without = estimate_seconds([stroke], self.cfg(), include_preheat=False, end_park=False)
        self.assertGreater(with_p, without)

    def test_pages_list(self):
        page = [Stroke([(10.0, 10.0), (20.0, 10.0)])]
        secs = estimate_pages_seconds([page, page, page], self.cfg())
        self.assertEqual(len(secs), 3)
        self.assertTrue(all(s > 0 for s in secs))
        self.assertGreater(secs[0], secs[1])   # 首页含预热
        self.assertGreater(secs[2], secs[1])   # 末页含收尾停靠

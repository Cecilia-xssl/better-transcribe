"""抬笔空程最小化：笔画重排。

排线逐行左→右、线稿碎笔按种子序、统计图按图元序——都会产生大跨度往返。
这里统一做：①按行分组蛇形排序（相邻行反向，天然消除"回扫"）；
②组内窗口贪心取最近端点（可翻转笔画方向）。视觉结果不变，只改绘制顺序。

适用对象：点列表（img2stroke 出口）与 layout.Stroke（chartxml/musicxml 出口）。
"""

from __future__ import annotations

import math

ROW_MM = 2.0      # 行分组高度（mm）
WINDOW = 32       # 贪心候选窗口（排序后向前看多少条）


def _points(item):
    return item.points if hasattr(item, "points") else item


def _reversed(item):
    if hasattr(item, "points"):
        item.points = list(reversed(item.points))
        return item
    return list(reversed(item))


def travel_mm(items, start=None) -> float:
    """抬笔空程总长（mm）：按实际绘制方向计（不做翻转），用于对比优化前后。"""
    total = 0.0
    pos = start
    for it in items:
        pts = _points(it)
        if not pts:
            continue
        if pos is not None:
            total += math.dist(pos, pts[0])
        pos = pts[-1]
    return total


def reorder(items, start=None):
    """重排 items（原列表不被修改；返回新列表，元素可被就地翻转）。

    start=(x, y) 起笔位置（机器纸面坐标），缺省从第一条的起点开始。
    """
    n = len(items)
    if n <= 2:
        return list(items)

    meta = []
    for it in items:
        pts = _points(it)
        if not pts:
            meta.append(None)
            continue
        ys = [p[1] for p in pts]
        meta.append((pts[0], pts[-1], min(ys)))
    live = [i for i, m in enumerate(meta) if m is not None]
    if len(live) <= 2:
        return list(items)

    # ① 蛇形行排序：行号按最小 y 分组，偶数行 x 升序、奇数行 x 降序
    def row_of(i):
        return int(meta[i][2] / ROW_MM)

    rows = {}
    for i in live:
        rows.setdefault(row_of(i), []).append(i)
    ordered = []
    for r in sorted(rows):
        band = rows[r]
        band.sort(key=lambda i: meta[i][0][0] if r % 2 == 0 else -meta[i][0][0])
        ordered.extend(band)

    # ② 窗口贪心：在接下来 WINDOW 条里挑离当前笔尖最近的端点（可翻转）
    out = []
    remaining = ordered[:]
    pos = start
    while remaining:
        window = remaining[:WINDOW]
        best_i, best_rev, best_d = 0, False, None
        for k, idx in enumerate(window):
            s, e, _ = meta[idx]
            ds = math.dist(pos, s) if pos is not None else 0.0
            de = math.dist(pos, e) if pos is not None else 0.0
            d = min(ds, de)
            if best_d is None or d < best_d - 1e-9:
                best_d, best_i, best_rev = d, k, de < ds - 1e-9
        idx = remaining.pop(best_i)
        item = items[idx]
        if best_rev:
            item = _reversed(item)
            s, e, _ = meta[idx]
            meta[idx] = (e, s, meta[idx][2])
        out.append(item)
        pos = meta[idx][1]
    return out

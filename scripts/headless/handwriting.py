"""在换行和缩放完成后调整字迹。一个连写数字组视作一个字，不增删或拆分笔画。"""

from __future__ import annotations

from dataclasses import dataclass
from random import Random
from statistics import median

PLAIN = {"size": 100, "tighten": 0, "variation": 0}
NATURAL = {"size": 107, "tighten": 2, "variation": 65}


def handwriting_for(design):
    mode = design.get("layout_mode")
    default = NATURAL if mode == "fixed" else PLAIN
    values = design.get("handwriting", default)
    if not isinstance(values, dict):
        raise ValueError("手写设置须为字形大小、字距收紧和起伏三个数值")
    result = {}
    for key, label, low, high in (("size", "字形大小", 95, 112), ("tighten", "字距收紧", 0, 6),
                                  ("variation", "起伏", 0, 100)):
        value = values.get(key, default[key])
        if type(value) not in (int, float) or not low <= value <= high:
            raise ValueError(f"{label}须在 {low}–{high}% 之间")
        result[key] = value
    return result if mode in ("fixed", "flow") else PLAIN.copy()


@dataclass
class Letter:
    text: str
    em: float
    strokes: list

    def measure(self):
        xs, ys = zip(*(pt for st in self.strokes for pt in st.points))
        self.left, self.top, self.right, self.bottom = min(xs), min(ys), max(xs), max(ys)
        self.x = (self.left + self.right) / 2
        self.y = (self.top + self.bottom) / 2


def _limit(value, low, high):
    return max(low, min(value, high))


def _motion(rng):
    """几个相邻字共享一次提按和左右移动，间隔不固定，避免周期性波浪。"""
    a, b = rng.uniform(-1, 1), rng.uniform(-1, 1)
    while True:
        c, d = rng.uniform(-1, 1), rng.uniform(-1, 1)
        n = rng.randint(3, 7)
        for step in range(n):
            t = step / n
            yield a + t * (c - a), b + t * (d - b)
        a, b = c, d


def _shape(letter, zoom, strength, rng):
    """所有笔画共享连续的坐标变换。交叉点不分离，原始字库不变。"""
    x0, y0 = letter.x, letter.y
    size = zoom * (1 + strength * rng.uniform(-.057, .057))
    width = size * (1 + strength * rng.uniform(-.039, .039))
    turn = strength * rng.uniform(-.033, .033)
    lean = strength * rng.uniform(-.043, .043) - turn
    bend_x = strength * rng.uniform(-.064, .064) / letter.em
    bend_y = strength * rng.uniform(-.055, .055) / letter.em
    for stroke in letter.strokes:
        local = []
        for px, py in stroke.points:
            x, y = px - x0, py - y0
            local.append((width * (x + y * (lean + bend_x * y)),
                          size * (y + x * (turn + bend_y * x))))
        stroke.points = local
    letter.measure()


def _adjust_line(letters, bounds, style, seed, page_center):
    x_min, y_min, x_max, y_max = bounds
    em = median(g.em for g in letters)
    original = [(g.left, g.right, g.x, g.y) for g in letters]
    left, right = letters[0].left, letters[-1].right
    length = right - left
    # 标题、短行及落款保留原稿的对齐方向。
    anchor = .5 if abs((left + right) / 2 - page_center) < em and length < 26 * em else 0.
    if left > page_center:
        anchor = 1.
    rng = Random(seed)
    motion = _motion(rng)
    strength = style["variation"] / 65
    if len(letters) < 6 or anchor:
        strength *= .6
    zoom = style["size"] / 100
    tighten = style["tighten"] / 100
    pitch = tighten + strength * rng.uniform(-.014, .014)
    slope = rng.uniform(-.07, .07)
    rise = rng.uniform(-.035, .035)
    target, gaps = [], []
    drift = 0.
    for i, g in enumerate(letters):
        l, r, cx, cy = original[i]
        dx, dy = next(motion)
        # 数字连写、英文单词和小标点使用更小的变化幅度。
        weight = .56 if g.text.isascii() or r - l < .35 * em else 1.
        pulse = strength * weight
        if i:
            gap = l - original[i - 1][1]
            # 窄字和标点后的大空隙多收一点，密字之间让出笔尖宽度。
            drift = .90 * drift + pulse * (_limit((.28 * em - gap) * .19, -.075 * em, .065 * em)
                                              + rng.uniform(-.085, .085) * em)
            drift = _limit(drift, -.32 * em, .32 * em)
            if not g.text.isascii() and not letters[i - 1].text.isascii():
                gaps.append(min(.56, .14 * min(g.em, letters[i - 1].em)))
            else:
                gaps.append(min(.42, .10 * em, max(.12, gap)))
        fraction = i / max(1, len(letters) - 1)
        shift_x = drift + strength * em * (.155 * dx + weight * rng.uniform(-.033, .033))
        shift_y = strength * em * (rise + slope * (fraction - .5) + .059 * dy
                                   + weight * rng.uniform(-.046, .046))
        _shape(g, zoom, pulse, rng)
        target.append((cx - pitch * (cx - left - anchor * length) + shift_x, cy + shift_y))

    # 按变换后的墨迹包围盒限位。先从左向右让出间隙，再从右向左消除行尾溢出。
    free = x_max - x_min
    total_gaps = sum(gaps)
    if total_gaps > free * .35:
        gaps = [v * free * .35 / total_gaps for v in gaps]
    sx = min(1., (free - sum(gaps)) / max(1e-9, sum(g.right - g.left for g in letters)))
    widths = [(g.right - g.left) * sx for g in letters]
    starts = []
    for i, ((x, _), w) in enumerate(zip(target, widths)):
        minimum = starts[i - 1] + widths[i - 1] + gaps[i - 1] if i else x_min
        starts.append(max(minimum, x - w / 2))
    stop = x_max
    for i in reversed(range(len(letters))):
        g = letters[i]
        x = min(starts[i], stop - widths[i])
        stop = x - gaps[i - 1] if i else x
        sy = min(1., (y_max - y_min) / max(1e-9, g.bottom - g.top))
        y = _limit(target[i][1], y_min - sy * g.top, y_max - sy * g.bottom)
        for st in g.strokes:
            st.points = [(x + (u - g.left) * sx, y + v * sy) for u, v in st.points]


def style_page(lines, box, style, page_index, scale=1., rules=(), reserved=()):
    """仅移动文字。相邻行、分栏和分隔线之间最多各使用一半净空。"""
    if not style or style == PLAIN:
        return
    bx, by, bw, bh = box
    rows = []
    for line in lines:
        for g in line:
            g.em *= scale
            g.measure()
        if line:
            rows.append((line, (min(g.left for g in line), min(g.top for g in line),
                                max(g.right for g in line), max(g.bottom for g in line))))
    obstacles = [rect for _, rect in rows]
    obstacles.extend(reserved)
    for st in rules:
        if st.points:
            xs, ys = zip(*st.points)
            obstacles.append((min(xs), min(ys), max(xs), max(ys)))
    for index, (line, rect) in enumerate(rows):
        l, t, r, b = rect
        if l > r or any(a.x >= z.x for a, z in zip(line, line[1:])):
            continue
        pad = .19 * median(g.em for g in line)
        x0, y0 = max(bx, l - pad), max(by, t - pad)
        x1, y1 = min(bx + bw, r + pad), min(by + bh, b + pad)
        for j, (u, v, w, h) in enumerate(obstacles):
            if j == index or u > r + 2 * pad or w < l - 2 * pad or v > b + 2 * pad or h < t - 2 * pad:
                continue
            if h <= t:
                y0 = max(y0, min(t, (t + h) / 2 + .22))
            elif v >= b:
                y1 = min(y1, max(b, (b + v) / 2 - .22))
            elif w <= l:
                x0 = max(x0, min(l, (l + w) / 2 + .22))
            elif u >= r:
                x1 = min(x1, max(r, (r + u) / 2 - .22))
            else:
                break  # 与已有图形相交，保留原始坐标
        else:
            if x0 < x1 and y0 < y1:
                seed = f"{page_index}/{index}/" + "".join(g.text for g in line)
                _adjust_line(line, (x0, y0, x1, y1), style, seed, bx + bw / 2)

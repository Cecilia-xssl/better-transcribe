"""笔画（页面 mm）→ GRBL G-code。

笔控模型（与 default.properties 对齐，可配置）：
- Stepper Z：抬笔 G0 Z{zOff}，落笔 G0 Z{zOn}
- 或舵机：M280 P0 S{penUp/penDown}（备用）
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from math import isfinite

from layout import Stroke

MAX_CONTACT_MM = 15.0  # 连续落笔上限：超过即抬笔微移再续（长线/长曲线均适用，防纸面扭曲）


@dataclass
class GCodeConfig:
    feed: float = 4800.0        # 画线速度 mm/min（机器上限 $110=5000）
    travel: float = 5000.0      # 空程速度（机器上限；左移自动 85%）
    z_on: float = 5.0           # 落笔 Z（mm）
    z_off: float = 0.0          # 抬笔 Z
    z_speed: float = 3500.0     # Z 移动速度（过快会抬笔不到位拖笔）
    z_down_speed: float = 1500.0  # 落笔速度（慢落笔控深，防首冲过浅）
    use_z: bool = True
    pen_up_cmd: str = ""        # 非 Z 模式时的抬笔指令（如 M280 P0 S50）
    pen_down_cmd: str = ""
    origin: tuple[float, float] = (0.0, 0.0)  # 纸张左上角在机器坐标的位置
    flip_x: bool = False        # 实测本机：纸坐标=机器坐标 1:1（原点左上，+X 右，+Y 下）
    flip_y: bool = False
    machine_w: float = 210.0
    machine_h: float = 297.0
    park_x: float = 180.0       # 收尾停靠点（机器坐标，可经模板 park_x/park_y 自定义）
    park_y: float = -3.0
    corner_x: float = 150.0     # 换纸停靠点（右下角）：每页写完停这里，松电机等推回
    corner_y: float = 225.0
    tilt_x: float = 0.0         # 立体补偿：右缘落笔修正 mm（+ 加深 / − 变浅），基准左上角
    tilt_y: float = 0.0         # 立体补偿：下缘落笔修正 mm（+ 加深 / − 变浅）
    dot_x: float | None = None  # 触纸预热点（纸上定位轻点位）；None=退化为空中预热
    dot_y: float | None = None
    z_mesh: list[list[float]] | None = None  # 五行三列，叠加于倾斜平面的局部修正

    def __post_init__(self):
        if not all(isfinite(n) and n > 0 for n in (self.machine_w, self.machine_h)):
            raise ValueError("纸张尺寸必须是正数")
        low, high = compensation_range(self.tilt_x, self.tilt_y, self.z_mesh)
        if self.use_z:
            if not (-2 <= self.z_off + low < self.z_on + low and self.z_on + high <= 15):
                raise ValueError("补偿后 Z 超出 -2 至 15 mm 或抬笔净空不足")
            if self.dot_x is not None and self.dot_y is not None:
                if self.z_on + self.correction(self.dot_x, self.dot_y) + 0.35 > 15:
                    raise ValueError("定位点预热深度超过 15 mm")

    def correction(self, x: float, y: float) -> float:
        """纸面坐标，超出边缘时采用最近的边界值，不外推。"""
        u = min(1., max(0., x / self.machine_w))
        v = min(1., max(0., y / self.machine_h))
        plane = self.tilt_x * u + self.tilt_y * v
        if not self.z_mesh:
            return plane
        col, row = min(1, int(u * 2)), min(3, int(v * 4))
        dx, dy = u * 2 - col, v * 4 - row
        a, b = self.z_mesh[row], self.z_mesh[row + 1]
        top = a[col] + dx * (a[col + 1] - a[col])
        bottom = b[col] + dx * (b[col + 1] - b[col])
        return plane + top + dy * (bottom - top)


def compensation_range(tx, ty, mesh):
    """双线性曲面在每格的极值必在角点，包括纸面内部的节点。"""
    if mesh is None:
        mesh = [[0.] * 3 for _ in range(5)]
    if not isinstance(mesh, list) or len(mesh) != 5 or not all(
            isinstance(row, list) and len(row) == 3 for row in mesh):
        raise ValueError("高度网格须为 5 行 3 列")
    values = [tx, ty, *(z for row in mesh for z in row)]
    if any(type(z) not in (int, float) or not -2 <= z <= 2 for z in values):
        raise ValueError("高度补偿须为 ±2 mm 内的有限数")
    nodes = [z + tx * i / 2 + ty * j / 4
             for j, row in enumerate(mesh) for i, z in enumerate(row)]
    if min(nodes) < -2 or max(nodes) > 2:
        raise ValueError("倾斜与网格叠加后须在 ±2 mm 内")
    return min(nodes), max(nodes)


def to_machine(x: float, y: float, cfg: GCodeConfig) -> tuple[float, float]:
    mx = cfg.origin[0] + (cfg.machine_w - x if cfg.flip_x else x)
    my = cfg.origin[1] + (cfg.machine_h - y if cfg.flip_y else y)
    return mx, my


def safe_lift_z(cfg: GCodeConfig) -> float:
    """全平面安全抬笔 Z（本机 +Z=落笔方向）。

    抬笔若按位置补偿，从补偿大的一侧（触纸深）平移到浅侧时会低于浅侧触纸面
    拖出轨迹线（补偿差 ≥ 抬笔行程即触纸）。取补偿最小值（全平面触纸最浅面）
    统一抬笔：任意方向平移净空恒 = 抬笔行程 + 补偿差 ≥ 抬笔行程，双向安全。
    """
    comp_min = min(0., compensation_range(cfg.tilt_x, cfg.tilt_y, cfg.z_mesh)[0])
    return cfg.z_off + comp_min


def strokes_to_gcode(strokes: list[Stroke], cfg: GCodeConfig | None = None,
                     final: bool = True) -> list[str]:
    """final=False：页间段落——收尾停右下角 + 松电机 + 换纸标记（不加 M2）。"""
    cfg = cfg or GCodeConfig()
    out: list[str] = []
    out.append("G21")           # mm
    out.append("G90")           # 绝对坐标

    cur_x, cur_y = cfg.park_x, cfg.park_y

    def z_comp(mx: float, my: float) -> float:
        x, y = mx - cfg.origin[0], my - cfg.origin[1]
        return cfg.correction(cfg.machine_w - x if cfg.flip_x else x,
                              cfg.machine_h - y if cfg.flip_y else y)

    # 在网格边界切分长线。格内斜线上的双线性高度是二次函数，
    # 中点与弦的偏差即本段最大误差，超过 0.01 mm 时二分。
    def crossing(start, end, cuts):
        if abs(end - start) < 1e-8:
            return None
        for cut in cuts:
            t = (cut - start) / (end - start)
            if 1e-7 < t < 1 - 1e-7:
                return t
        return None

    nx, ny = (2, 4) if cfg.z_mesh else (1, 1)
    xs = [cfg.origin[0] + cfg.machine_w * i / nx for i in range(nx + 1)]
    ys = [cfg.origin[1] + cfg.machine_h * i / ny for i in range(ny + 1)]

    def trace(x, y, z, ex, ey, ez):
        cut = crossing(x, ex, xs) or crossing(y, ey, ys)
        if cut or cfg.z_mesh:
            t = cut or 0.5
            sx, sy = x + (ex - x) * t, y + (ey - y) * t
            sz = z_comp(sx, sy)
            if cut or abs(sz - (z + ez) / 2) > 0.01:
                trace(x, y, z, sx, sy, sz)
                trace(sx, sy, sz, ex, ey, ez)
                return
        end_z = f"{cfg.z_on + ez:.2f}"
        extra = f" Z{end_z}" if end_z != f"{cfg.z_on + z:.2f}" else ""
        out.append(f"G1 X{ex:.2f} Y{ey:.2f}{extra}")

    # 全平面安全抬笔：抬笔用统一高度（不按位置补偿），落笔仍按位置补偿
    z_lift = safe_lift_z(cfg)

    def pen_up() -> None:
        if cfg.use_z:
            out.append(f"G1 F{cfg.z_speed:.0f} Z{z_lift:.2f}")
        elif cfg.pen_up_cmd:
            out.append(cfg.pen_up_cmd)

    def pen_down() -> None:
        if cfg.use_z:
            out.append(f"G1 F{cfg.z_down_speed:.0f} Z{cfg.z_on + z_comp(cur_x, cur_y):.2f}")
        elif cfg.pen_down_cmd:
            out.append(cfg.pen_down_cmd)

    # 开场高抬（Z-2）：从停靠点/上一任务位置出发的首段路程保持最高点，
    # 防低抬笔净空（0.8mm）跨纸刮纸——到目标点后再降。
    out.append(f"G1 F{cfg.z_speed:.0f} Z-2")
    # （已取消：每页开头先移动到停靠点——无意义路径）

    # 落笔预热：触纸 3 次慢速起落 + 压实（排墨 + 吃掉松电后 Z 空程）。
    # 必须触纸才有效——先前在停靠点空中起落，笔内弹簧不压缩、笔尖不出墨，
    # 首笔必浅（用户实报"启动后第一次落笔深度严重不足"）。
    if cfg.dot_x is not None and cfg.dot_y is not None:
        dx, dy = to_machine(cfg.dot_x, cfg.dot_y, cfg)
        out.append(f"G1 F{cfg.travel:.0f} X{dx:.2f} Y{dy:.2f}")
        cur_x, cur_y = dx, dy
    for _ in range(3):
        pen_down()
        out.append("G4 P0.5")
        pen_up()
        out.append("G4 P0.3")
    if cfg.dot_x is not None and cfg.dot_y is not None:
        # 压实一笔（略深 0.35mm 短驻留）：把残余空程一次性吃掉
        out.append(f"G1 F{cfg.z_down_speed:.0f} Z{cfg.z_on + z_comp(cur_x, cur_y) + 0.35:.2f}")
        out.append("G4 P0.2")
        pen_up()
        out.append("G4 P0.3")

    down = False
    last_mx, last_my = cfg.park_x, cfg.park_y  # 起点近似（首个空程方向判断用）
    for st in strokes:
        if len(st.points) < 2:
            continue
        x0, y0 = to_machine(*st.points[0], cfg)
        # 抬笔移到起点
        if down:
            pen_up()
            down = False
        trav = cfg.travel * (0.85 if x0 < last_mx - 1.0 else 1.0)  # 左移空程降速防震
        # 长空程（回行首/跨段）：升到最高点跨纸，防低抬笔刮纸
        _dist = ((x0 - last_mx) ** 2 + (y0 - last_my) ** 2) ** 0.5
        if _dist > 40.0:
            out.append(f"G1 F{cfg.z_speed:.0f} Z-2")
        out.append(f"G1 F{trav:.0f} X{x0:.2f} Y{y0:.2f}")
        if _dist > 40.0:
            out.append(f"G1 F{cfg.z_speed:.0f} Z{z_lift:.2f}")
        last_mx, last_my = x0, y0
        cur_x, cur_y = x0, y0   # 先定位再落笔：立体补偿按起点采样
        pen_down()
        if st.dwell_ms > 0:     # 标记/轻点类：驻留出墨（书写笔画不驻留）
            out.append(f"G4 P{st.dwell_ms / 1000.0:.3f}")
        out.append(f"G1 F{cfg.feed:.0f}")
        down = True
        run = 0.0  # 本笔连续落笔距离（直线/曲线统一按此抬笔，防长拖纸面扭曲）
        for px, py in st.points[1:]:
            mx, my = to_machine(px, py, cfg)
            seg = ((mx - cur_x) ** 2 + (my - cur_y) ** 2) ** 0.5
            if seg < 1e-9:
                continue
            ux, uy = (mx - cur_x) / seg, (my - cur_y) / seg
            remain = seg
            while remain > 1e-9:
                if run >= MAX_CONTACT_MM - 1e-9:
                    # 落笔行程到限：抬笔→沿方向微移→落笔再续（微移防定点积墨）
                    pen_up()
                    sh = min(0.3, remain)
                    out.append(f"G1 F{cfg.travel:.0f} X{cur_x + ux * sh:.2f} Y{cur_y + uy * sh:.2f}")
                    cur_x += ux * sh
                    cur_y += uy * sh
                    remain -= sh
                    pen_down()
                    out.append(f"G1 F{cfg.feed:.0f}")
                    run = 0.0
                    continue
                step = min(remain, MAX_CONTACT_MM - run)
                prev_x, prev_y = cur_x, cur_y
                cur_x += ux * step
                cur_y += uy * step
                remain -= step
                run += step
                if cfg.use_z and (cfg.z_mesh or cfg.tilt_x or cfg.tilt_y):
                    trace(prev_x, prev_y, z_comp(prev_x, prev_y), cur_x, cur_y, z_comp(cur_x, cur_y))
                else:
                    out.append(f"G1 X{cur_x:.2f} Y{cur_y:.2f}")
            last_mx, last_my = mx, my

    if down:
        pen_up()
    if final:
        out.append(f"G1 F{cfg.travel:.0f} X{cfg.park_x:.2f} Y{cfg.park_y:.2f}")
        out.append("M2")  # 程序结束（GRBL 忽略/结束）
    else:
        # 页间换纸：停右下角 → 电机空闲 25ms 自动松开（$1=25，无需 M18）→ 等推回左上角
        out.append(f"G1 F{cfg.travel:.0f} X{cfg.corner_x:.2f} Y{cfg.corner_y:.2f}")
        out.append("; @swap-page")
    return out


def pages_to_gcode(pages: list[list[Stroke]], cfg: GCodeConfig | None = None) -> list[str]:
    """多页笔画 → 一段 G-code；页间自动走换纸流程（停右下角+松电机+等推回）。"""
    cfg = cfg or GCodeConfig()
    out: list[str] = []
    for i, page in enumerate(pages):
        out.extend(strokes_to_gcode(page, cfg, final=(i == len(pages) - 1)))
    return out


def estimate_seconds(strokes, cfg: GCodeConfig | None = None, *,
                     include_preheat: bool = True, end_park: bool = True) -> float:
    """估算一页的机器耗时（秒）。

    与 strokes_to_gcode 的运动模型一致：抬笔空程 travel、长空程升顶、落笔/抬笔 Z
    速度、长笔 15mm 抬落续写、驻留、开场预热与收尾停靠。**不含人工换纸时间**。
    """
    cfg = cfg or GCodeConfig()
    z_lift = safe_lift_z(cfg)
    travel_mm_s = cfg.travel / 60.0
    feed_mm_s = cfg.feed / 60.0

    def z_sec(a: float, b: float, down: bool) -> float:
        speed = cfg.z_down_speed if down else cfg.z_speed
        return abs(a - b) / max(speed / 60.0, 1e-6)

    def pen_at(px: float, py: float) -> float:
        return cfg.z_on + cfg.correction(px, py)

    t = 0.0
    x, y = cfg.park_x, cfg.park_y
    z_cur = z_lift

    if include_preheat:
        # 开场高抬 → 移到预热点 → 触纸 3 次慢速起落 → 压实（见 strokes_to_gcode）
        t += z_sec(z_cur, -2.0, False) + z_sec(-2.0, z_lift, True)
        z_cur = z_lift
        px, py = x, y
        if cfg.dot_x is not None and cfg.dot_y is not None:
            px, py = cfg.dot_x, cfg.dot_y
            t += math.hypot(px - x, py - y) / travel_mm_s
            x, y = px, py
        dz = pen_at(px, py)
        for _ in range(3):
            t += z_sec(z_cur, dz, True) + 0.5 + z_sec(dz, z_lift, False) + 0.3
            z_cur = z_lift
        if cfg.dot_x is not None:
            t += z_sec(z_cur, dz + 0.35, True) + 0.2 + z_sec(dz + 0.35, z_lift, False) + 0.3
            z_cur = z_lift

    for st in strokes:
        pts = st.points if hasattr(st, "points") else st
        if not pts:
            continue
        if len(pts) < 2:   # 单点=驻留轻点
            sx, sy = pts[0]
            d = math.hypot(sx - x, sy - y)
            t += d / travel_mm_s
            zc = pen_at(sx, sy)
            t += z_sec(z_cur, zc, True) + (getattr(st, "dwell_ms", 0) or 0) / 1000.0 \
                 + z_sec(zc, z_lift, False)
            z_cur = z_lift
            x, y = sx, sy
            continue
        sx, sy = pts[0]
        d = math.hypot(sx - x, sy - y)
        t += d / travel_mm_s
        if d > 40.0:      # 长空程：升顶跨纸，到位后降回抬笔高度
            t += z_sec(z_cur, -2.0, False) + z_sec(-2.0, z_lift, True)
            z_cur = z_lift
        zc = pen_at(sx, sy)
        t += z_sec(z_cur, zc, True)     # 落笔
        length = 0.0
        for i in range(len(pts) - 1):
            length += math.dist(pts[i], pts[i + 1])
        t += length / feed_mm_s
        n_lift = int(length // MAX_CONTACT_MM)   # 长笔：抬笔→微移→再落
        if n_lift:
            t += n_lift * (z_sec(zc, z_lift, False) + 0.3 / travel_mm_s + z_sec(z_lift, zc, True))
        t += z_sec(zc, z_lift, False)   # 抬笔
        z_cur = z_lift
        x, y = pts[-1]
        dwell = getattr(st, "dwell_ms", 0) or 0
        if dwell:
            t += dwell / 1000.0

    if end_park:
        t += math.hypot(cfg.park_x - x, cfg.park_y - y) / travel_mm_s
    return t


def estimate_pages_seconds(pages, cfg: GCodeConfig | None = None) -> list[float]:
    """逐页机器耗时（秒）；首页含预热，收尾停靠算进最后一页。"""
    cfg = cfg or GCodeConfig()
    out = []
    for i, page in enumerate(pages):
        out.append(estimate_seconds(page, cfg,
                                    include_preheat=(i == 0),
                                    end_park=(i == len(pages) - 1)))
    return out

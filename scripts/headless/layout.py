"""docx 排版引擎 —— 段落/表格/图片 → 页面 mm 坐标笔画。

只做与笔迹相关的版式：段落流式排版、对齐、缩进、字号、行距、表格线框与单元格文字、
图片（描摹轮廓）。页眉页脚/页码不做。
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from itertools import accumulate, groupby
from pathlib import Path
from random import Random

from docx import Document
from docx.document import Document as WordDocument
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph
from docx.text.run import Run

from gfont import EM_UNITS, GFont
from handwriting import Letter, style_page

PT2MM = 25.4 / 72.0
EMU2MM = 1.0 / 36000.0
# 「字号」模板项的基准：文档内每段字号按 body_pt/REF_PT 等比缩放，
# 保留标题/正文层级，同时让字号旋钮真正生效（此前 docx 自带字号完全覆盖该值）
REF_PT = 11.0
# gfont 字身：顶 -450，基线 0，底 +21（单位）
EM_TOP = 450.0


@dataclass
class Stroke:
    points: list[tuple[float, float]]
    dwell_ms: float = 0.0   # 落笔后驻留毫秒（标记/轻点类笔画出墨用；普通书写 0）


@dataclass
class LayoutResult:
    width: float
    height: float
    strokes: list[Stroke] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    pages_used: int = 1
    truncated: bool = False
    pages: list[list[Stroke]] = field(default_factory=list)


class Ctx:
    """一次排版的共享状态。"""

    def __init__(self, font: GFont, page_w: float = 210.0, page_h: float = 297.0,
                 margin_l: float = 25.4, margin_r: float = 25.4,
                 margin_t: float = 25.4, margin_b: float = 25.4,
                 word_fidelity: bool = False):
        self.font = font
        self.page_w = page_w
        self.page_h = page_h
        self.ml, self.mr = margin_l, margin_r
        self.mt, self.mb = margin_t, margin_b
        self.strokes: list[Stroke] = []
        self.missing: list[str] = []
        self.jitter_pct: float = 0.0   # 0~10，逐字随机偏移/缩放/旋转
        self.handwriting = None
        self.flush_numbered = False
        self.word_fidelity = word_fidelity  # 按原文样式和分页排版，旧表单保持原有行距与字宽
        self._word_gutter = 0.0
        self.char_spacing_mm: float = 0.0
        self.punctuation_spacing_mm: float = 0.0
        self._rng = None
        self._table_rng = Random(47)
        self.ink_counts = defaultdict(int)
        self.fallback = None  # 兜底仿手写字库（缺字自动取字形，GFont 或兼容对象）
        self.fallback2 = None  # 二级兜底（骨架笔顺库，可联网拉取）
        self._fb_stats: dict = {}  # 兜底补字计数 {id(字库): 字数}
        self.font_mix = None  # [(GFont, weight), ...] 多字库组合（空=单库）
        self.draw_charts: bool = False  # 描摹图表类图（统计图表/CAD/SVG 线稿）
        self.draw_images: bool = False  # 描摹照片类图（素描化排线）

    @property
    def content_w(self) -> float:
        return self.page_w - self.ml - self.mr


# ---------- 字符度量与落笔 ----------

# 常见排版符号 → 可写字形（无对应字库时的归一化）
_CHAR_MAP = {
    "·": "•", "•": ".", "—": "-", "–": "-", "－": "-",
    "‘": "'", "’": "'", "“": '"', "”": '"',
    "¹": "1", "²": "2", "³": "3", "⁴": "4", "⁵": "5",
    "⁶": "6", "⁷": "7", "⁸": "8", "⁹": "9", "⁰": "0",
    "⁻": "-", "⁺": "+", "½": "1/2", "×": "x",
    "①": "(1)", "②": "(2)", "③": "(3)", "④": "(4)", "⑤": "(5)",
    "⑥": "(6)", "⑦": "(7)", "⑧": "(8)", "⑨": "(9)", "⑩": "(10)",
}


_ASCII_ALNUM = None  # 惰性编译
_PUNCT_SMALL = set(".,;:!?')]")


def adv_floor_units(ch: str, em: float = EM_UNITS) -> float:
    """步进下限（单位）：数字/字母 0.55em、半角标点 0.30em。纯包围盒宽度会挤叠重字。"""
    global _ASCII_ALNUM
    if _ASCII_ALNUM is None:
        import re as _re
        _ASCII_ALNUM = _re.compile(r"[A-Za-z0-9]")
    if _ASCII_ALNUM.match(ch):
        return em * 0.55
    if ch in _PUNCT_SMALL:
        return em * 0.30
    return 0.0


def adv_units(glyph, ch: str, em: float = EM_UNITS) -> float:
    # 设计宽优先：floor 仅兜底零宽（曾把数字等窄字形撑到 0.55em→间距过大）
    if glyph.advance > 1.0:
        return glyph.advance * (1.10 if ch.isdigit() else 1.0)   # 数字微加宽（默认过紧）
    return adv_floor_units(ch, em) or em * 0.12


def normalize_char(ch: str, ctx: Ctx | None = None) -> str:
    replacement = _CHAR_MAP.get(ch)
    if replacement is None:
        return ch
    if ctx is not None and (
        ch in ctx.font
        or any(weight and ch in font for font, weight in ctx.font_mix or ())
        or any(font is not None and ch in font for font in (ctx.fallback, ctx.fallback2))
    ):
        return ch
    return replacement


def expand_chars(s: str, ctx: Ctx | None = None) -> str:
    """文本级展开替换（支持一对多，如 ①→(1)），供排版前调用。"""
    return "".join(normalize_char(c, ctx) for c in s)


def _pick_font(ctx: Ctx, ch: str, hint=None):
    """多字库组合选库。hint=已分配字体（token 级传递，测量/绘制同源）；
    无 hint 时按权重随机（同字可不同库——重复文字可见混排）。
    font_mix = [(GFont, weight), ...]。"""
    if hint is not None:
        return hint
    mix = getattr(ctx, "font_mix", None)
    if not mix:
        return ctx.font
    cands = [(f, max(0.0, float(w))) for f, w in mix if w and ch in f]
    if not cands:
        return ctx.font if ch in ctx.font else (cands[0][0] if cands else ctx.font)
    total = sum(w for _, w in cands)
    if total <= 0:
        return cands[0][0]
    if ctx._rng is None:
        import random
        ctx._rng = random.Random(42)
    r = ctx._rng.random() * total   # 逐字随机：重复文字可见不同字形
    acc = 0.0
    for f, w in cands:
        acc += w
        if r <= acc:
            st = getattr(ctx, "_mix_stats", None)
            if st is not None:
                st[id(f)] = st.get(id(f), 0) + 1
            return f
    return cands[-1][0]


def _owner_with(ctx: Ctx, ch: str, hint=None):
    """解析字形及其所属字库：(字体, 字形|None)。

    顺序：混排/主字库 → ctx.font → 兜底仿手写字库(ctx.fallback) → 骨架兜底(ctx.fallback2)。
    度量必须用**字形所属**字库的 em——各库单位尺度差百倍，用主库 em 量兜底字
    会让补出来的字忽大忽小。
    """
    f = _pick_font(ctx, ch, hint)
    if f is not None and ch in f:
        return f, f.glyph(ch)
    if ch in ctx.font:
        return ctx.font, ctx.font.glyph(ch)
    for fb in (getattr(ctx, "fallback", None), getattr(ctx, "fallback2", None)):
        if fb is None:
            continue
        try:
            if ch not in fb:
                continue
            g = fb.glyph(ch)
        except Exception:
            continue
        st = getattr(ctx, "_fb_stats", None)
        if st is not None:
            st[id(fb)] = st.get(id(fb), 0) + 1
        return fb, g
    return f, None


def _lookup(ctx: Ctx, ch: str, hint=None):
    """兼容旧接口：只取字形（度量请用 _owner_with 拿所属字库）。"""
    return _owner_with(ctx, ch, hint)[1]


def punctuation_bearing_mm(ctx: Ctx, ch: str) -> float:
    if len(ch) != 1 or unicodedata.category(ch)[0] not in "PS":
        return 0.0
    # 小数点、时间冒号等符号在数字组合里留较短的间隔。
    return ctx.punctuation_spacing_mm * (0.5 if ch in ".,:/-" else 1.0)


def glyph_advance_mm(ctx: Ctx, ch: str, size_mm: float, font, glyph) -> float:
    if ch.isspace():
        return size_mm * {"\u3000": 1.0, "\t": 1.4}.get(ch, 0.35)
    em = getattr(font, "em", EM_UNITS)
    ink_width = adv_units(glyph, ch, em) * (size_mm / em) if glyph is not None else size_mm * 0.9
    return ink_width + ctx.char_spacing_mm + 2 * punctuation_bearing_mm(ctx, ch)


def char_advance_mm(ctx: Ctx, ch: str, size_mm: float, hint=None) -> float:
    ch = normalize_char(ch, ctx)
    if ch.isspace():
        return glyph_advance_mm(ctx, ch, size_mm, None, None)
    f, g = _owner_with(ctx, ch, hint)
    if g is None:
        ctx.missing.append(ch)
    return glyph_advance_mm(ctx, ch, size_mm, f, g)


def digit_advance(ctx, c, nxt, size, font, original):
    if getattr(font, "ink_forms", None) and nxt:
        if c.isdecimal() and nxt == ".":
            return original - min(0.5 * ctx.char_spacing_mm, 0.08 * size)
        if c == "." and nxt.isdecimal():
            return original - min(0.5 * ctx.char_spacing_mm, 0.08 * size)
        if ("一" <= c <= "鿿" and nxt in "0123456789") or (c in "0123456789" and "一" <= nxt <= "鿿"):
            # 数字与正文之间留白，日期和编号单位略收紧。
            ratio = 0.145 if nxt in "年月日号级" else 0.245
            return original + max(0.0, size * ratio - ctx.char_spacing_mm)

    if not getattr(font, "ink_forms", None) or c not in "0123456789" or c not in font:
        return original
    if not nxt or nxt not in "0123456789" or nxt not in font:
        return original
    # 数字对按实际墨迹宽度加 em 比例间距。
    gap = {
        "10": 0.140,
        "00": 0.132,
        "66": 0.065,
        "08": 0.125,
        "88": 0.115,
        "30": 0.085,
        "01": 0.135,
        "20": 0.050,
    }.get(c + nxt, 0.103)
    return font.glyph(c).advance * size / font.em + gap * size


def digit_run(ctx, items, i, x0, baseline):
    """按同一行、同字号、同字库最长匹配，复用已测量的总宽度。"""
    _, ch, size, off, font = items[i]
    forms = getattr(font, "ink_forms", None)
    if not forms or ch not in "0123456789" or ch not in font:
        return 0
    seq = ""
    for item in items[i : i + 3]:
        if item[0] != "c" or item[2] != size or item[4] is not font or item[1] not in "0123456789":
            break
        seq += item[1]
    while seq and seq not in forms:
        seq = seq[:-1]
    if not seq:
        return 0
    options = forms[seq]
    key = (id(font), seq)
    step = int(seq == "20" and i + 2 < len(items) and items[i + 2][1] == "2")
    if i and items[i - 1][0] == "c":
        previous = items[i - 1][1]
        if (seq == "0" and previous == "3") or (seq == "1" and previous == "0"):
            step = 1
    strokes = options[(ctx.ink_counts[key] + step) % len(options)]
    ctx.ink_counts[key] += 1
    left = min(x for st in strokes for x, y in st)
    right = max(x for st in strokes for x, y in st)
    span = items[i + len(seq) - 1][3] - off + font.glyph(seq[-1]).advance * size / font.em
    sx = span / max(right - left, 1e-6)
    if len(seq) == 1:
        sx = min(sx, size / font.em)
        off += (span - (right - left) * sx) * 0.5
    for st in strokes:
        ctx.strokes.append(
            Stroke([(x0 + off + (x - left) * sx, baseline + y * size / font.em) for x, y in st])
        )
    return len(seq)


def draw_char(ctx: Ctx, ch: str, x: float, baseline_y: float, size_mm: float, hint=None) -> float:
    """在基线位置画一个字，返回占用宽度 mm。"""
    st = getattr(ctx, "_mix_stats", None)
    if st is not None:
        k = "draw_hint" if hint is not None else "draw_nohint"
        st[k] = st.get(k, 0) + 1
    import math
    import random

    ch = normalize_char(ch, ctx)
    if ch.isspace():
        return glyph_advance_mm(ctx, ch, size_mm, None, None)
    f, g = _owner_with(ctx, ch, hint)
    adv = glyph_advance_mm(ctx, ch, size_mm, f, g)
    if g is None:
        ctx.missing.append(ch)
        return adv
    s = size_mm / getattr(f, "em", EM_UNITS)
    x += punctuation_bearing_mm(ctx, ch)
    # 字身居中：把 [min_x, max_x] 映射到 [x, x+宽]
    off = -g.min_x * s
    j = ctx.jitter_pct / 100.0
    if j > 0:
        if ctx._rng is None:
            ctx._rng = random.Random(42)
        r = ctx._rng
        dx, dy = r.uniform(-j, j) * size_mm * 0.25, r.uniform(-j, j) * size_mm * 0.25
        k = 1.0 + r.uniform(-j, j) * 0.08
        rot = r.uniform(-j, j) * 0.06  # rad
    else:
        dx = dy = rot = 0.0
        k = 1.0
    cos_a, sin_a = math.cos(rot), math.sin(rot)
    for st in g.strokes:
        pts = []
        for px, py in st:
            ux = (off + px * s) * k
            uy = (py * s) * k
            rx = ux * cos_a - uy * sin_a
            ry = ux * sin_a + uy * cos_a
            pts.append((x + rx + dx, baseline_y + ry + dy))
        ctx.strokes.append(Stroke(pts))
    return adv


# ---------- 文本换行 ----------

_TOKEN_RE = re.compile(r"[A-Za-z0-9]+[.,;:!?%]*|\s+|.", re.S)
_LINE_OPENERS = frozenset("（〔【《〈「『〖“‘([{")
_LINE_CLOSERS = frozenset("，。！？；：、）〕】》〉」』〗”’％‰…℃℉)]},.!?;:%")


def _tokens(text: str) -> list[str]:
    return _TOKEN_RE.findall(text)


def wrap_runs(runs: list[tuple[str, float]], width_mm: float, ctx: Ctx) -> list[list[tuple[str, float, float]]]:
    """runs: [(text, size_mm)] → 行列表，每行 [(ch, size_mm, x_offset)]。"""
    tokens = [("text", text, size) for text, size in runs]
    return [[(c, sz, off) for _, c, sz, off, _ in ln["items"]]
            for ln in _flow_lines(ctx, tokens, width_mm, 1.3)]


# ---------- 流式 token（文本/图片/形状/公式混排） ----------

def _image_polylines(ctx: Ctx, blob: bytes, w: float, h: float, *, fixed_page=False):
    """图片 → 折线（SVG 矢量/图表线稿/地图排线/照片素描）；不画返回 None。"""
    try:
        import img2stroke as i2s
        if i2s.is_svg(blob):
            if not ctx.draw_charts:
                return None
            return i2s.svg_to_strokes(blob, w, h)
        import io as _io
        from PIL import Image as _Image
        im = _Image.open(_io.BytesIO(blob))
        im.load()
        kind = i2s.classify_raster(im)
        # Word 导出的彩色证件照常带纯色背景，不能因大色块被当作地图排线。
        if (fixed_page and kind == "map" and im.format == "JPEG"
                and im.convert("RGB").getcolors(4096) is None):
            kind = "sketch"
        if kind == "sketch":
            if not ctx.draw_images:
                return None
        elif not ctx.draw_charts:  # chart / map 同属线条图类
            return None
        return i2s.raster_to_strokes(im, w, h, kind)
    except Exception:
        return None


def _vml_style_box(el):
    """VML style 属性 → (w, h, left, top) mm；缺项为 None。"""
    st = el.get("style") or ""
    d = {}
    for part in st.split(";"):
        if ":" in part:
            k, v = part.split(":", 1)
            d[k.strip().lower()] = v.strip()

    def mm(key):
        v = d.get(key)
        if not v:
            return None
        m = re.match(r"(-?[\d.]+)\s*(pt|mm|px|in)?", v)
        if not m:
            return None
        n = float(m.group(1))
        return {"pt": PT2MM, "mm": 1.0, "px": 25.4 / 96.0, "in": 25.4}.get(m.group(2) or "pt", PT2MM) * n

    return mm("width"), mm("height"), mm("left"), mm("top")


def _anchor_pos(anchor):
    """wp:anchor → 页面绝对 (x,y) mm；仅支持 relativeFrom=page，其余回落流式。"""
    def pos(tag):
        n = anchor.find(qn(tag))
        if n is None or n.get("relativeFrom") != "page":
            return None
        po = n.find(qn("wp:posOffset"))
        return int(po.text) * EMU2MM if po is not None and po.text else None

    x, y = pos("wp:positionH"), pos("wp:positionV")
    return (x, y) if x is not None and y is not None else None


def _atom(kind, w, h, ascent=None, descent=0.0, polylines=None, txbx=None, **extra):
    a = {"kind": kind, "w": w, "h": h,
         "ascent": h if ascent is None else ascent, "descent": descent,
         "polylines": polylines or [], "txbx": txbx or []}
    a.update(extra)
    return a


def _graphic_atom(ctx: Ctx, d, para, w: float, h: float):
    """原生图表（chart XML 部件）与 SmartArt（diagram 数据部件）→ atom 或 None。"""
    for e in d.iter():
        if not e.tag.endswith("}graphicData"):
            continue
        uri = (e.get("uri") or "").lower()
        if uri.endswith("/chart"):
            rid = None
            for ch in e.iter():
                if ch.tag.endswith("}chart"):
                    rid = ch.get(qn("r:id"))
                    break
            part = para.part.related_parts.get(rid) if rid else None
            return _atom("chart", w, h, data=part.blob) if part is not None else None
        if uri.endswith("diagram"):
            rid = None
            for ch in e.iter():
                if ch.tag.endswith("}relIds"):
                    rid = ch.get(qn("r:dm"))
                    break
            part = para.part.related_parts.get(rid) if rid else None
            if part is None:
                return None
            try:
                import mindmap
                return _atom("mindmap", w, h, tree=mindmap.parse_smartart(part.blob))
            except Exception:
                ctx.missing.append("[SmartArt 跳过]")
                return None
    return None


def _ole_atom(ctx: Ctx, el, para, max_w=None):
    """w:object → 内嵌 Excel 工作表原子；无 xlsx 时用预览图兜底。"""
    shape = None
    for e in el.iter():
        if e.tag.endswith("}shape"):
            shape = e
            break
    w, h = _vml_style_box(shape)[:2] if shape is not None else (None, None)
    w, h = _fit_box(w or 80.0, h or 45.0, max_w)
    ole_rid, prog = None, ""
    for e in el.iter():
        if e.tag.endswith("}OLEObject"):
            ole_rid = e.get(qn("r:id"))
            prog = (e.get("ProgID") or "").lower()
            break
    if ole_rid and "excel" in prog:
        part = para.part.related_parts.get(ole_rid)
        if part is not None:
            try:
                import sheetconv
                rows = sheetconv.rows_from_xlsx(part.blob)
                if rows:
                    hh = sheetconv.estimate_sheet_h(rows, w)
                    return ("atom", _atom("sheet", w, hh, rows=rows))
            except Exception as e:
                ctx.missing.append(f"[内嵌表格提取失败 {e}]")
    imd = None
    for e in el.iter():
        if e.tag.endswith("}imagedata"):
            imd = e
            break
    if imd is not None:
        rid = imd.get(qn("r:id"))
        part = para.part.related_parts.get(rid) if rid else None
        if part is not None:
            polys = _image_polylines(ctx, part.blob, w, h)
            if polys is None:
                ctx.missing.append(f"[图片留白 {w:.0f}x{h:.0f}mm]")
            return ("atom", _atom("image", w, h, polylines=polys or []))
    return None


def _fit_box(w: float, h: float, max_w):
    if max_w and w > max_w:
        h = h * max_w / w
        w = max_w
    return w, h


def _drawing_atom(ctx: Ctx, d, para, max_w=None):
    """w:drawing（wp:inline/wp:anchor 内 wps:wsp 或 a:blip）→ token 或 None。"""
    inline = d.find(".//" + qn("wp:inline"))
    anchor = d.find(".//" + qn("wp:anchor"))
    node = inline if inline is not None else anchor
    if node is None:
        return None
    ext = node.find(qn("wp:extent"))
    if ext is not None:
        w, h = int(ext.get("cx")) * EMU2MM, int(ext.get("cy")) * EMU2MM
    else:
        w, h = 60.0, 45.0
    txbx = []
    for tc in d.findall(".//" + qn("w:txbxContent")):
        txbx.extend(tc.findall(qn("w:p")))
    # 原生图表 / SmartArt：数据部件（非图片非形状）
    g = _graphic_atom(ctx, d, para, w, h)
    if g is not None:
        if anchor is not None:
            pos = _anchor_pos(anchor)
            if pos:
                g["x"], g["y"] = pos
                return ("anchor", g)
        return ("atom", g)
    blip = d.find(".//" + qn("a:blip"))
    if blip is not None:
        rid = blip.get(qn("r:embed"))
        for e in blip.iter():
            if e.tag.endswith("}svgBlip"):
                rid = e.get(qn("r:embed")) or rid
        part = para.part.related_parts.get(rid) if rid else None
        if part is None:
            return None
        w, h = _fit_box(w, h, max_w)
        polys = _image_polylines(ctx, part.blob, w, h)
        if polys is None:
            ctx.missing.append(f"[图片留白 {w:.0f}x{h:.0f}mm]")
        atom = _atom("image", w, h, polylines=polys or [], txbx=txbx)
    else:
        sh = None
        try:
            import drawml
            sh = drawml.parse_shape(d)
        except Exception:
            sh = None
        if sh:
            if sh.get("w"):
                w, h = float(sh["w"]), float(sh["h"])
            atom = _atom("shape", w, h, polylines=sh.get("polylines") or [], txbx=sh.get("txbx") or txbx)
            if sh.get("x") is not None and sh.get("y") is not None:
                atom["x"], atom["y"] = float(sh["x"]), float(sh["y"])
                return ("anchor", atom)
        elif txbx:
            atom = _atom("shape", w, h, polylines=[], txbx=txbx)  # 至少写框内文字
        else:
            return None
    if anchor is not None:
        pos = _anchor_pos(anchor)
        if pos:
            atom["x"], atom["y"] = pos
            return ("anchor", atom)
    return ("atom", atom)


def _vml_atom(ctx: Ctx, pict, para, max_w=None):
    """w:pict（VML v:shape / v:imagedata）→ token 或 None。"""
    w, h, left, top = _vml_style_box(pict)
    w, h = _fit_box(w or 60.0, h or 45.0, max_w)
    imd = pict.find(".//" + qn("v:imagedata"))
    if imd is not None:
        rid = imd.get(qn("r:id"))
        part = para.part.related_parts.get(rid) if rid else None
        if part is None:
            return None
        polys = _image_polylines(ctx, part.blob, w, h)
        if polys is None:
            ctx.missing.append(f"[图片留白 {w:.0f}x{h:.0f}mm]")
        atom = _atom("image", w, h, polylines=polys or [])
    else:
        sh = None
        try:
            import drawml
            sh = drawml.parse_shape(pict)
        except Exception:
            sh = None
        if not sh:
            return None
        atom = _atom("shape", w, h, polylines=sh.get("polylines") or [],
                     txbx=sh.get("txbx") or [])
        if sh.get("w"):
            atom["w"], atom["h"], atom["ascent"] = float(sh["w"]), float(sh["h"]), float(sh["h"])
    if left is not None and top is not None:
        atom["x"], atom["y"] = left, top
        return ("anchor", atom)
    return ("atom", atom)


def _emit(tok, flow, anchors):
    if tok is None:
        return
    (anchors if tok[0] == "anchor" else flow).append(tok)


def _collect_run_tokens(ctx: Ctx, r_el, para, default_pt: float, flow, anchors, max_w=None):
    size = _run_size_mm(Run(r_el, para), default_pt, ctx.word_fidelity)
    buf: list[str] = []

    def flush_text():
        if buf:
            flow.append(("text", "".join(buf), size))
            buf.clear()

    for child in r_el:
        tag = child.tag.split("}")[-1]
        if tag == "t":
            buf.append(child.text or "")
        elif tag == "tab":
            buf.append("\t")
        elif tag in ("br", "cr"):
            is_page = child.get(qn("w:type")) == "page" and ctx.word_fidelity
            buf.append("\f" if is_page else "\n")
        elif tag == "drawing":
            flush_text()
            _emit(_drawing_atom(ctx, child, para, max_w), flow, anchors)
        elif tag == "pict":
            flush_text()
            _emit(_vml_atom(ctx, child, para, max_w), flow, anchors)
        elif tag == "object":
            flush_text()
            _emit(_ole_atom(ctx, child, para, max_w), flow, anchors)
    flush_text()


_INLINE_WRAP = {"hyperlink", "ins", "smartTag", "fldSimple", "sdt", "sdtContent"}


def _walk_inline(el, seq):
    for child in el:
        tag = child.tag.split("}")[-1]
        if tag == "r":
            seq.append(("r", child))
        elif tag in ("oMath", "oMathPara", "drawing", "pict"):
            seq.append((tag, child))
        elif tag in _INLINE_WRAP:
            _walk_inline(child, seq)  # 递归保序（超链接/修订/域里的 run 不丢）


def _para_tokens(ctx: Ctx, para: Paragraph, default_pt: float, max_w=None):
    """段落 → (流式 tokens, 绝对定位 tokens)。token: ('text',s,size)|('atom',atom)|('anchor',atom)"""
    flow: list = []
    anchors: list = []
    seq: list = []
    _walk_inline(para._p, seq)
    for kind, el in seq:
        if kind == "r":
            _collect_run_tokens(ctx, el, para, default_pt, flow, anchors, max_w)
        elif kind in ("oMath", "oMathPara"):
            for sub in ([el] if kind == "oMath" else el.findall(qn("m:oMath"))):
                try:
                    import ommath
                    size = default_pt * PT2MM
                    w, asc, desc = ommath.measure_math(sub, size)
                    flow.append(("atom", _atom("math", w, asc + desc, ascent=asc,
                                               descent=desc)))
                    flow[-1][1]["el"] = sub
                    flow[-1][1]["size"] = size
                except Exception:
                    ctx.missing.append("[公式跳过]")
        elif kind == "drawing":
            _emit(_drawing_atom(ctx, el, para, max_w), flow, anchors)
        elif kind == "pict":
            _emit(_vml_atom(ctx, el, para, max_w), flow, anchors)
    return flow, anchors


def _flow_lines(ctx: Ctx, tokens, width_mm: float, lf: float,
                first_width_mm: float | None = None, *, word_body=False, tab_stops=False):
    """混排流 → 行列表：{items,width,ascent,advance}；item=('c',c,size,off)|('atom',atom,off)"""
    lines: list[dict] = []
    items: list = []
    cur_w = 0.0
    line_width = width_mm if first_width_mm is None else first_width_mm
    keep_leading_space = True

    def flush(explicit=False, page_break=False):
        nonlocal items, cur_w, line_width, keep_leading_space
        lines.append({"items": items, "width": cur_w, "explicit": explicit, "page_break": page_break})
        items, cur_w = [], 0.0
        line_width = width_mm
        keep_leading_space = explicit

    def put_char(c, size, adv, font=None):
        nonlocal cur_w
        items.append(("c", c, size, cur_w, font))
        cur_w += adv

    def wrap_before(ch, advance):
        nonlocal items, cur_w
        split = len(items)
        if ch in _LINE_CLOSERS:
            split -= 1
            while split > 0 and items[split][0] == "c":
                trailing = items[split][1]
                if trailing not in _LINE_CLOSERS and not trailing.isspace():
                    break
                split -= 1
        else:
            while split > 0 and items[split - 1][0] == "c" and items[split - 1][1] in _LINE_OPENERS:
                split -= 1
        if 0 < split < len(items):
            start = items[split][3]
            carry_width = cur_w - start
            if carry_width + advance <= width_mm:
                carry = [(kind, value, size, x - start, *rest)
                         for kind, value, size, x, *rest in items[split:]]
                items, cur_w = items[:split], start
                flush()
                items, cur_w = carry, carry_width
                return
        flush()

    for tok in tokens:
        if tok[0] == "atom":
            a, aw = tok[1], tok[1]["w"]
            if cur_w + aw > line_width and items:
                flush()
            items.append(("atom", a, None, cur_w))
            cur_w += aw
            continue
        _, text, size = tok
        for seg in re.split(r"([\n\f])", text):
            if seg in ("\n", "\f"):
                flush(explicit=True, page_break=seg == "\f")
                continue
            for t in _tokens(expand_chars(seg, ctx)):
                is_space = t.isspace()
                if is_space and not items and not keep_leading_space:
                    continue
                _fonts = [_pick_font(ctx, c) for c in t]
                advs = [char_advance_mm(ctx, c, size, f) for c, f in zip(t, _fonts)]
                if word_body:
                    for k, c in enumerate(t):
                        if c == "\t" and tab_stops:
                            # 先度量文字，整行排好后才知道右制表位前应留多少空白。
                            advs[k] = 0.0
                        elif not c.isspace() and unicodedata.east_asian_width(c) in ("W", "F"):
                            # 字库记录的是墨迹宽度，按它排“一、二”会比 Word 窄很多。
                            advs[k] = max(advs[k], size * 0.90 + ctx.char_spacing_mm)
                for k in range(len(t) - 1):
                    if _fonts[k] is _fonts[k + 1]:
                        advs[k] = digit_advance(ctx, t[k], t[k + 1], size, _fonts[k], advs[k])
                tw = sum(advs)
                boundary = 0.0
                if items and items[-1][0] == "c" and t:
                    _, prev, ps, _, pf = items[-1]
                    if pf is _fonts[0]:
                        boundary = (
                            digit_advance(ctx, prev, t[0], ps, pf, 0.0)
                            if not (prev in "0123456789" and t[0] in "0123456789")
                            else 0.0
                        )
                if cur_w + boundary + tw > line_width and items and (is_space or tw <= width_mm):
                    if is_space:
                        flush()
                        continue
                    wrap_before(t[0], advs[0])
                elif cur_w + boundary + advs[0] <= line_width:
                    cur_w += boundary
                for c, a, f in zip(t, advs, _fonts):
                    if cur_w + a > line_width and items:
                        if is_space:
                            flush()
                            break
                        wrap_before(c, a)
                    put_char(c, size, a, f)
    if items:
        flush()

    out = []
    for ln in lines:
        asc = desc = 0.0
        for i, it in enumerate(ln["items"]):
            if it[0] == "c":
                sz = it[2]
                if word_body and not it[1].isspace() and unicodedata.east_asian_width(it[1]) in ("W", "F"):
                    gap = sz * 0.90 + ctx.char_spacing_mm - char_advance_mm(ctx, it[1], sz, it[4])
                    if gap > 0:
                        ln["items"][i] = (*it[:3], it[3] + gap / 2, it[4])
                a = EM_TOP * sz / EM_UNITS
                asc, desc = max(asc, a), max(desc, sz * lf - a)
            else:
                at = it[1]
                asc = max(asc, at.get("ascent", at["h"]))
                desc = max(desc, at.get("descent", 0.0))
        ln["ascent"], ln["advance"] = asc, asc + desc
        out.append(ln)
    return out


def _draw_atom(ctx: Ctx, atom, x: float, baseline: float):
    y_top = baseline - atom.get("ascent", atom["h"])
    kind = atom.get("kind")
    if kind == "math":
        try:
            import ommath
            ommath.draw_math(ctx, atom["el"], x, baseline, atom.get("size", 4.0))
        except Exception:
            pass
    elif kind == "chart":
        try:
            import chartxml
            chartxml.draw_chart(ctx, atom["data"], x, y_top, atom["w"], atom["h"])
        except Exception:
            ctx.missing.append("[图表绘制失败]")
    elif kind == "mindmap":
        try:
            import mindmap
            mindmap.draw_tree(ctx, atom["tree"], x, y_top, atom["w"], atom["h"])
        except Exception:
            ctx.missing.append("[结构图绘制失败]")
    elif kind == "sheet":
        try:
            import sheetconv
            sheetconv.draw_sheet(ctx, atom["rows"], x, y_top, atom["w"])
        except Exception:
            ctx.missing.append("[表格绘制失败]")
    for pts in atom.get("polylines") or []:
        if len(pts) >= 2:
            ctx.strokes.append(Stroke([(x + px, y_top + py) for px, py in pts]))
    for p_el in atom.get("txbx") or []:
        try:
            inner = Paragraph(p_el, atom.get("parent") or None)
            layout_paragraph(ctx, inner, y_top + 1.0, x + 1.0, max(atom["w"] - 2.0, 5.0))
        except Exception:
            pass


# ---------- 段落 ----------

def _run_size_mm(run, default_pt: float = 12.0, word_fidelity: bool = False) -> float:
    """run 字号(mm)。文档自带字号按「字号」旋钮等比缩放（无字号则直接用旋钮值）。"""
    size = run.font.size
    if word_fidelity and size is None:
        # Word 常把整篇字号定义在「正文」或标题样式，run 本身没有 w:sz。
        for style in (*_style_chain(run.style), *_style_chain(run._parent.style)):
            size = style.font.size
            if size is not None:
                break
        if size is None:
            defaults = run.part.package.main_document_part.styles.element.find(
                f"{qn('w:docDefaults')}/{qn('w:rPrDefault')}/{qn('w:rPr')}/{qn('w:sz')}"
            )
            if defaults is not None:
                size = defaults.val
    pt = size.pt * (default_pt / REF_PT) if size is not None else default_pt
    return pt * PT2MM


def _style_chain(style):
    seen = set()
    while style is not None and style.style_id not in seen:
        seen.add(style.style_id)
        yield style
        style = style.base_style


def _paragraph_properties(para: Paragraph):
    properties = [para._p.pPr]
    properties.extend(style.element.find(qn("w:pPr")) for style in _style_chain(para.style))
    defaults = para.part.package.main_document_part.styles.element.find(
        f"{qn('w:docDefaults')}/{qn('w:pPrDefault')}/{qn('w:pPr')}"
    )
    properties.append(defaults)
    return [p for p in properties if p is not None]


def _paragraph_geometry(para: Paragraph, size_mm: float):
    """解析正文、段落样式及文档默认值中的缩进和对齐。"""
    properties = _paragraph_properties(para)

    def indent_value(element, names):
        for name in names:
            val = element.get(qn(f"w:{name}"))
            if val is not None:
                try:
                    return float(val) * (size_mm / 100 if name.endswith("Chars") else PT2MM / 20)
                except ValueError:
                    continue
        return None

    left = right = first = align = rtl = None
    for pp in properties:
        if align is None and pp.jc is not None:
            align = pp.jc.get(qn("w:val"))
        if rtl is None:
            bidi = pp.find(qn("w:bidi"))
            if bidi is not None:
                rtl = bidi.get(qn("w:val"), "1") not in ("0", "false", "off")
        ind = pp.find(qn("w:ind"))
        if ind is None:
            continue
        if left is None:
            left = indent_value(ind, ("startChars", "leftChars", "start", "left"))
        if right is None:
            right = indent_value(ind, ("endChars", "rightChars", "end", "right"))
        if first is None:
            hanging = indent_value(ind, ("hangingChars", "hanging"))
            first = -hanging if hanging is not None else indent_value(ind, ("firstLineChars", "firstLine"))
    left_align, right_align = WD_ALIGN_PARAGRAPH.LEFT, WD_ALIGN_PARAGRAPH.RIGHT
    alignments = {
        "left": left_align, "right": right_align, "center": WD_ALIGN_PARAGRAPH.CENTER,
        "start": right_align if rtl else left_align, "end": left_align if rtl else right_align,
        "both": WD_ALIGN_PARAGRAPH.JUSTIFY, "distribute": WD_ALIGN_PARAGRAPH.DISTRIBUTE,
    }
    return left or 0.0, right or 0.0, first or 0.0, alignments.get(align)


_SECTION_NUMBER = re.compile(
    r"^(?:[一二三四五六七八九十百〇零]+、|[（(](?:[一二三四五六七八九十百〇零]+|\d{1,3})[）)]"
    r"|\d{1,3}(?:、|[.．](?!\d)))"
)


def _flush_section(flow):
    """匹配跨 run 的编号，仅去掉编号前的水平空白。"""
    prefix = ""
    for index, token in enumerate(flow):
        if token[0] != "text":
            break
        if not prefix:
            text = token[1].lstrip(" \t\u3000\xa0")
            if not text:
                continue
            start = index
            first = ("text", text, token[2])
        else:
            text = token[1]
        prefix += text[:16]
        if len(prefix) >= 16:
            break
    if _SECTION_NUMBER.match(prefix):
        return [first, *flow[start + 1:]]
    return None


def _shared_gutter(doc):
    """全篇用对称的左右缩进模拟纸边时，将公共部分交给预设，保留各段差值。"""
    if doc.tables:
        return 0.0
    insets = []
    for p in doc.paragraphs:
        if not p.text.strip():
            continue
        pf = p.paragraph_format
        if not pf.left_indent or not pf.right_indent:
            return 0.0
        insets.append((pf.left_indent.mm, pf.right_indent.mm))
    if len(insets) < 2:
        return 0.0
    left, right = map(min, zip(*insets))
    return left if left == right and left > 0 else 0.0


def _tab_stops(para):
    stops = {}
    for pp in reversed(_paragraph_properties(para)):
        for tab in pp.findall(f"{qn('w:tabs')}/{qn('w:tab')}"):
            pos = tab.pos.mm
            mode = tab.get(qn("w:val"))
            if mode == "clear":
                stops.pop(pos, None)
            elif mode in ("left", "right", "center", "start", "end"):
                stops[pos] = mode
    return sorted(stops.items())


def _apply_tabs(line, stops, origin, width):
    """定位连续制表符后的一段文字，右/中制表位须扣除这段文字的宽度。"""
    items = line["items"]
    indexes = [i for i, it in enumerate(items) if it[0] == "c" and it[1] == "\t"]
    offset = 0.0
    for index, end in zip(indexes, indexes[1:] + [len(items)]):
        x = items[index][3]
        run_width = (items[end][3] if end < len(items) else line["width"]) - x
        target = next(((pos - origin, mode) for pos, mode in stops if pos > origin + x + offset + 0.01), None)
        if target is None:
            shift = items[index][2] * 1.4
        else:
            pos, mode = target
            fraction = {"center": 0.5, "right": 1, "end": 1}.get(mode, 0)
            shift = pos - x - offset - fraction * run_width
        offset += max(0.0, min(shift, width - line["width"] - offset))
        for i in range(index + 1, end):
            it = items[i]
            items[i] = (*it[:3], it[3] + offset, *it[4:])
    line["width"] += offset


def _justify_line(line, slack):
    """只拉开字间或词间空白，避免把连续数字、英文单词拆开。"""
    items = line["items"]
    gaps = [i for i in range(1, len(items))
            if items[i][0] == items[i - 1][0] == "c" and (
                items[i - 1][1].isspace()
                or unicodedata.east_asian_width(items[i - 1][1]) in ("W", "F")
                or unicodedata.east_asian_width(items[i][1]) in ("W", "F"))]
    if not gaps:
        return
    gap = slack / len(gaps)
    for n, (start, stop) in enumerate(zip(gaps, gaps[1:] + [len(items)]), 1):
        for i in range(start, stop):
            it = items[i]
            items[i] = (*it[:3], it[3] + n * gap, *it[4:])
    line["width"] += slack


def _paragraph_lines(ctx: Ctx, para: Paragraph, flow, box_w: float,
                     default_pt: float, line_factor: float, *, body=False):
    size = next((tok[2] for tok in flow if tok[0] == "text" and tok[1].strip()), default_pt * PT2MM)
    left, right, first, align = _paragraph_geometry(para, size)
    word_body = body and ctx.word_fidelity
    if word_body:
        left -= ctx._word_gutter
        right -= ctx._word_gutter
    if body and ctx.flush_numbered:
        section = _flush_section(flow)
        if section is not None:
            flow = section
            left = first = 0.0
            align = WD_ALIGN_PARAGRAPH.LEFT
    width = box_w - left - right
    stops = _tab_stops(para) if word_body and any(t[0] == "text" and "\t" in t[1] for t in flow) else []
    lines = _flow_lines(ctx, flow, max(width, 1.0), line_factor, max(width - first, 1.0),
                        word_body=word_body, tab_stops=bool(stops))
    for index, line in enumerate(lines):
        inset = first if index == 0 else 0.0
        if stops:
            _apply_tabs(line, stops, left + inset + ctx._word_gutter, width - inset)
        slack = max(0.0, width - inset - line["width"])
        if align == WD_ALIGN_PARAGRAPH.CENTER:
            inset += slack / 2
        elif align == WD_ALIGN_PARAGRAPH.RIGHT:
            inset += slack
        elif word_body and not stops and (
            align == WD_ALIGN_PARAGRAPH.DISTRIBUTE or
            (align == WD_ALIGN_PARAGRAPH.JUSTIFY and not line["explicit"] and index < len(lines) - 1)
        ):
            _justify_line(line, slack)
        line["left"] = left + inset
    return lines


def _paragraph_flag(para: Paragraph, name: str) -> bool:
    for pp in _paragraph_properties(para):
        elem = pp.find(qn("w:" + name))
        if elem is not None:
            return elem.get(qn("w:val"), "1") not in ("0", "off", "false")
    return False


def _keep_with_next(para: Paragraph) -> bool:
    return _paragraph_flag(para, "keepNext")


def _word_spacing(para, line_factor):
    # w:spacing 是逐个属性覆盖。只写了段后的段落仍继承样式里的固定行距。
    attrs = {}
    border = None
    for pp in reversed(_paragraph_properties(para)):
        spacing = pp.find(qn("w:spacing"))
        if spacing is not None:
            attrs.update(spacing.attrib)
        rule = pp.find(f"{qn('w:pBdr')}/{qn('w:bottom')}")
        if rule is not None:
            border = (float(rule.get(qn("w:space"), "0")) * PT2MM
                      if rule.get(qn("w:val")) not in ("nil", "none") else None)
    before = float(attrs.get(qn("w:before"), 0)) * PT2MM / 20
    after = float(attrs.get(qn("w:after"), 0)) * PT2MM / 20
    line = float(attrs.get(qn("w:line"), 0))
    mode = attrs.get(qn("w:lineRule"), "auto")
    minimum = 0.0
    if line > 0:
        if mode == "auto":
            # Word 的单倍行距含字体上下留白，手写字库只有笔画高。
            line_factor = 1.2 * line / 240
        else:
            minimum = line * PT2MM / 20
            if mode == "exact":
                line_factor = 1.0
    return before, after, max(1.0, line_factor), minimum, border


@dataclass
class _ParagraphPlan:
    before: float
    after: float
    anchors: list
    lines: list
    height: float
    border: float | None = None
    min_lines: int = 0

    @property
    def initial_height(self):
        if not self.min_lines:
            return self.height
        return self.before + sum(ln["advance"] for ln in self.lines[:self.min_lines])


def _plan_paragraph(ctx, para, width, default_pt, line_factor=1.6):
    if ctx.word_fidelity:
        before, after, lf, minimum, border = _word_spacing(para, line_factor)
    else:
        pf = para.paragraph_format
        before = pf.space_before.pt * PT2MM if pf.space_before else 0.
        after = pf.space_after.pt * PT2MM if pf.space_after else 0.
        lf = pf.line_spacing if isinstance(pf.line_spacing, float) else line_factor
        minimum, border = 0., None
    flow, anchors = _para_tokens(ctx, para, default_pt, width)
    lines = _paragraph_lines(ctx, para, flow, width, default_pt, lf, body=True) if flow else []
    empty = max(minimum, default_pt * PT2MM * lf)
    min_lines = 0
    if ctx.word_fidelity:
        # 发文字号行的浮动分隔线随文字一起移动，避免修改起笔位置后穿过标题。
        if anchors and "\t" in para.text:
            remaining = []
            for kind, atom in anchors:
                if (atom["kind"] == "shape" and atom["h"] < 0.1
                        and atom["w"] > width / 2 and atom["polylines"]):
                    border = max(border or 0, 2 * PT2MM)
                else:
                    remaining.append((kind, atom))
            anchors = remaining
        for ln in lines:
            if ln["items"]:
                ln["advance"] = max(ln["advance"], minimum)
            elif not ln["page_break"]:
                ln["advance"] = empty
        if border is not None:
            after = max(after, border)
        if lines and not _paragraph_flag(para, "keepLines"):
            min_lines = 2 if _paragraph_flag(para, "widowControl") else 1
        if lines and lines[-1]["page_break"]:
            after = 0.
            following = para._p.getnext()
            if following is None or following.tag == qn("w:sectPr"):
                lines[-1]["page_break"] = False  # 末尾分页符没有要写的下一页
    advance = sum(ln["advance"] for ln in lines) if flow else empty
    return _ParagraphPlan(before, after, anchors, lines, before + after + advance, border, min_lines)


def estimate_para_height(ctx: Ctx, para: Paragraph, box_w: float,
                         default_pt: float = 12.0, line_factor: float = 1.6) -> float:
    return _plan_paragraph(ctx, para, box_w, default_pt, line_factor).height


def layout_paragraph(ctx: Ctx, para: Paragraph, y: float, box_l: float, box_w: float,
                     default_pt: float = 12.0, line_factor: float = 1.6,
                     place_line=None, plan=None, page_break=None, record_line=None) -> float:
    """测量与绘制共享换行、图片和字体选择，避免重复解析。"""
    plan = plan or _plan_paragraph(ctx, para, box_w, default_pt, line_factor)
    for _, a in plan.anchors:
        _draw_atom(ctx, a, a.get("x", box_l), a.get("y", y) + a.get("ascent", a["h"]))
    if not plan.lines:
        return y + plan.height

    y += plan.before
    for line_index, ln in enumerate(plan.lines):
        start = len(ctx.strokes)
        x0 = box_l + ln["left"]
        baseline = y + ln["ascent"]
        skip = 0
        groups = [[]]
        track = record_line and all(it[0] == "c" for it in ln["items"])
        for index, it in enumerate(ln["items"]):
            if index < skip:
                continue
            if it[0] == "c":
                mark = len(ctx.strokes)
                n = digit_run(ctx, ln["items"], index, x0, baseline)
                if n:
                    skip = index + n
                else:
                    draw_char(ctx, it[1], x0 + it[3], baseline, it[2], it[4] if len(it) > 4 else None)
                if track and it[1] in ("\t", "\u3000"):
                    groups.append([])
                elif track and mark < len(ctx.strokes):
                    text = "".join(c[1] for c in ln["items"][index:index + (n or 1)])
                    groups[-1].append(Letter(text, it[2], ctx.strokes[mark:]))
            else:
                _draw_atom(ctx, it[1], x0 + it[3], baseline)
        if plan.border is not None and line_index == len(plan.lines) - 1:
            left, right, _, _ = _paragraph_geometry(para, default_pt * PT2MM)
            left -= ctx._word_gutter
            right -= ctx._word_gutter
            edge = y + ln["advance"] + plan.border
            ctx.strokes.append(Stroke([(box_l + left, edge), (box_l + box_w - right, edge)]))
        if place_line and ln["items"]:
            need = ln["advance"]
            if plan.min_lines == 2 and line_index == len(plan.lines) - 2 and not ln["page_break"]:
                need += plan.lines[-1]["advance"]  # 不让段尾的最后一行单独翻页
            placed = place_line(start, box_l, y, need)
            if placed is None:
                return y
            y = placed
        if track:
            record_line(groups)
        y += ln["advance"]
        if ln["page_break"] and page_break:
            origin = page_break()
            if origin is None:
                return y
            box_l, y = origin
    return y + plan.after


# ---------- 表格 ----------

def _vary_table_digit(strokes: list[Stroke], rng: Random, strength: float, spacing: float) -> None:
    if not strokes:
        return
    xs, ys = zip(*(point for stroke in strokes for point in stroke.points))
    left, right = min(xs), max(xs)
    top, bottom = min(ys), max(ys)
    half_width, half_height = (right - left) / 2, (bottom - top) / 2
    cx, cy = left + half_width, top + half_height
    scale_x = 1 + rng.uniform(-0.12, 0.08) * strength
    scale_y = 1 + rng.uniform(-0.10, 0.10) * strength
    slant = rng.uniform(-0.15, 0.15) * strength
    # 横向变化最多借用一小部分字距，给相邻数字留足空隙。
    extent = half_width * scale_x + half_height * abs(slant)
    limit = half_width + min(0.16, max(0, spacing) / 3)
    if extent > limit:
        scale_x *= limit / extent
        slant *= limit / extent
    for stroke in strokes:
        stroke.points = [(cx + (x - cx) * scale_x + (y - cy) * slant, cy + (y - cy) * scale_y)
                         for x, y in stroke.points]


def _offset_table_cell(strokes: list[Stroke], rng: Random, strength: float,
                       left: float, top: float, right: float, bottom: float) -> None:
    if not strokes:
        return
    xs, ys = zip(*(point for stroke in strokes for point in stroke.points))
    margin = 0.35
    # 整格轻移，保留同行数字的相对位置，以及多行文字的行距。
    dx = rng.uniform(-0.50, 0.50) * strength
    dy = rng.uniform(-0.40, 0.40) * strength
    room_left, room_right = max(0, min(xs) - left - margin), max(0, right - max(xs) - margin)
    room_up, room_down = max(0, min(ys) - top - margin), max(0, bottom - max(ys) - margin)
    dx = max(-room_left, min(dx, room_right))
    dy = max(-room_up, min(dy, room_down))
    for stroke in strokes:
        stroke.points = [(x + dx, y + dy) for x, y in stroke.points]


@dataclass
class _TableCellPlan:
    cell: _Cell
    row_start: int
    row_stop: int
    col_start: int
    col_stop: int
    lines: list[dict] = field(default_factory=list)
    pad_x: float = 0.0


@dataclass
class _TablePlan:
    x: float
    columns: list[float]
    rows: list[float]
    cells: list[_TableCellPlan]
    breaks: list[int]


_CELL_PAD = 0.8
_TABLE_AFTER = 2.5


def _table_alignment(tbl: Table) -> WD_TABLE_ALIGNMENT:
    properties = [tbl._tbl.tblPr]
    properties.extend(style.element.find(qn("w:tblPr")) for style in _style_chain(tbl.style))
    for props in properties:
        align = props.find(qn("w:jc")) if props is not None else None
        if align is not None:
            value = align.get(qn("w:val"))
            if value == "center":
                return WD_TABLE_ALIGNMENT.CENTER
            if value in ("right", "end"):
                return WD_TABLE_ALIGNMENT.RIGHT
            if value in ("left", "start"):
                break
    return WD_TABLE_ALIGNMENT.LEFT


def _measure_table(ctx: Ctx, tbl: Table, box_l: float, box_w: float,
                   default_pt: float) -> _TablePlan:
    # python-docx returns the same XML cell for each slot of a merged cell.
    # Use its full rectangle for measurement and draw its text only once.
    cells: dict[object, _TableCellPlan] = {}
    rows = list(tbl.rows)
    n_cols = 0
    for ri, row in enumerate(rows):
        # Older python-docx versions do not expose grid_cols_before.
        leading = row._tr.find(f"{qn('w:trPr')}/{qn('w:gridBefore')}")
        first_col = int(leading.get(qn("w:val"), "0")) if leading is not None else 0
        for ci, cell in enumerate(row.cells, first_col):
            n_cols = max(n_cols, ci + 1)
            if cell._tc in cells:
                item = cells[cell._tc]
                item.row_stop = ri + 1
                item.col_stop = max(item.col_stop, ci + 1)
            else:
                cells[cell._tc] = _TableCellPlan(cell, ri, ri + 1, ci, ci + 1)
    if not cells:
        return _TablePlan(box_l, [0.0], [0.0], [], [])

    min_size = 3.2 * default_pt / REF_PT
    need = [2 * _CELL_PAD] * n_cols
    merged_widths = []
    for item in cells.values():
        cell_width = 2 * _CELL_PAD
        for paragraph in item.cell.paragraphs:
            runs = [r for r in paragraph.runs if r.text]
            size = max(_run_size_mm(runs[0], default_pt), min_size) if runs else min_size
            left, right, first, _ = _paragraph_geometry(paragraph, size)
            line_width = 0.0
            for run in runs:
                size = max(_run_size_mm(run, default_pt), min_size)
                text = expand_chars(run.text, ctx)
                for index, ch in enumerate(text):
                    if ch == "\n":
                        cell_width = max(cell_width, line_width + left + right + first + 2 * _CELL_PAD)
                        line_width = 0.0
                        first = 0.0
                    else:
                        adv = char_advance_mm(ctx, ch, size)
                        if not ctx.font_mix or len(ctx.font_mix) == 1:
                            adv = digit_advance(ctx, ch, text[index + 1 : index + 2], size, ctx.font, adv)
                        line_width += adv
            cell_width = max(cell_width, line_width + left + right + first + 2 * _CELL_PAD)
        start, stop = item.col_start, item.col_stop
        if stop == start + 1:
            need[start] = max(need[start], cell_width)
        else:
            merged_widths.append((start, stop, cell_width))

    for start, stop, cell_width in merged_widths:
        extra = (cell_width - sum(need[start:stop])) / (stop - start)
        if extra > 0:
            for col in range(start, stop):
                need[col] += extra

    table_width = sum(need)
    if table_width > box_w:
        minimum = [min(width, 2 * _CELL_PAD + min_size) for width in need]
        min_width = sum(minimum)
        if min_width >= box_w:
            need = [width * box_w / min_width for width in minimum]
        else:
            ratio = (box_w - min_width) / (table_width - min_width)
            need = [low + (width - low) * ratio for low, width in zip(minimum, need)]
    columns = list(accumulate(need, initial=0.0))
    slack = max(0.0, box_w - columns[-1])
    align = _table_alignment(tbl)
    x = box_l
    if align == WD_TABLE_ALIGNMENT.CENTER:
        x += slack / 2
    elif align == WD_TABLE_ALIGNMENT.RIGHT:
        x += slack

    row_heights = [default_pt * PT2MM * 1.6 + 2 * _CELL_PAD] * len(rows)
    for item in cells.values():
        cell_width = columns[item.col_stop] - columns[item.col_start]
        item.pad_x = min(_CELL_PAD, cell_width / 4)
        width = cell_width - 2 * item.pad_x
        for paragraph in item.cell.paragraphs:
            flow = [("text", run.text, max(_run_size_mm(run, default_pt), min_size))
                    for run in paragraph.runs if run.text]
            if flow:
                item.lines.extend(_paragraph_lines(ctx, paragraph, flow, width + 0.05, default_pt, 1.3))

    # Measure single rows first. A taller merged cell then extends its last
    # row only if its combined rows still cannot contain the text.
    for item in sorted(cells.values(), key=lambda cell: cell.row_stop - cell.row_start):
        height = sum(line["advance"] for line in item.lines) + 2 * _CELL_PAD
        room = sum(row_heights[item.row_start:item.row_stop])
        row_heights[item.row_stop - 1] += max(0.0, height - room)
    blocked = {ri for cell in cells.values() for ri in range(cell.row_start + 1, cell.row_stop)}
    breaks = [ri for ri in range(1, len(rows) + 1) if ri not in blocked]
    return _TablePlan(x, columns, list(accumulate(row_heights, initial=0.0)), list(cells.values()), breaks)


def _draw_table_rows(ctx: Ctx, plan: _TablePlan, y: float, start: int, stop: int) -> float:
    cells = [cell for cell in plan.cells if start <= cell.row_start and cell.row_stop <= stop]
    xs = [plan.x + x for x in plan.columns]
    ys = [y + offset - plan.rows[start] for offset in plan.rows]
    horizontal = defaultdict(set)
    vertical = defaultdict(set)
    for cell in cells:
        across = range(cell.col_start, cell.col_stop)
        down = range(cell.row_start, cell.row_stop)
        horizontal[cell.row_start].update(across)
        horizontal[cell.row_stop].update(across)
        vertical[cell.col_start].update(down)
        vertical[cell.col_stop].update(down)

    # Join contiguous edges and draw shared boundaries only once.
    for edges, fixed, along, swap in ((horizontal, ys, xs, False), (vertical, xs, ys, True)):
        for idx, edges_at_idx in sorted(edges.items()):
            for _, run in groupby(enumerate(sorted(edges_at_idx)), key=lambda pair: pair[1] - pair[0]):
                segment = [edge for _, edge in run]
                a, b = along[segment[0]], along[segment[-1] + 1]
                points = [(fixed[idx], a), (fixed[idx], b)] if swap else [(a, fixed[idx]), (b, fixed[idx])]
                ctx.strokes.append(Stroke(points))

    # 表格用单独的随机序列，反复预览可复现，正文的抖动也不受影响。
    strength = min(1.5, max(0.0, ctx.jitter_pct / 3))
    for cell in cells:
        x0, x1 = xs[cell.col_start], xs[cell.col_stop]
        y0, y1 = ys[cell.row_start], ys[cell.row_stop]
        ty = y0 + _CELL_PAD
        cell_start = len(ctx.strokes)
        available = y1 - y0 - 2 * _CELL_PAD - sum(line["advance"] for line in cell.lines)
        align = cell.cell.vertical_alignment
        if align == WD_CELL_VERTICAL_ALIGNMENT.CENTER:
            ty += available / 2
        elif align == WD_CELL_VERTICAL_ALIGNMENT.BOTTOM:
            ty += available
        for line in cell.lines:
            baseline = ty + line["ascent"]
            skip = 0
            start_x = x0 + cell.pad_x + line["left"]
            for index, (_, ch, size, off, font) in enumerate(line["items"]):
                if index < skip:
                    continue
                glyph_start = len(ctx.strokes)
                n = digit_run(ctx, line["items"], index, start_x, baseline)
                if n:
                    skip = index + n
                else:
                    draw_char(ctx, ch, start_x + off, baseline, size, font)
                if strength and ch.isdecimal():
                    _vary_table_digit(
                        ctx.strokes[glyph_start:],
                        ctx._table_rng,
                        strength * (0.48 if getattr(font, "ink_forms", None) else 1),
                        ctx.char_spacing_mm,
                    )
            ty += line["advance"]
        if strength:
            _offset_table_cell(ctx.strokes[cell_start:], ctx._table_rng, strength, x0, y0, x1, y1)
    return ys[stop]


def layout_table(ctx: Ctx, tbl: Table, y: float, box_l: float, box_w: float,
                 default_pt: float = 11.0) -> float:
    plan = _measure_table(ctx, tbl, box_l, box_w, default_pt)
    return _draw_table_rows(ctx, plan, y, 0, len(plan.rows) - 1)


# ---------- 入口 ----------

_PAGE_FIELD = "\0PAGE\0"


def _hf_paragraph_text(para: Paragraph) -> str:
    text = para.text.strip()
    if text and not text.isdecimal():
        return text
    complex_field = "".join(node.text or "" for node in para._p.xpath(".//w:instrText"))
    simple_fields = [node.get(qn("w:instr"), "") for node in para._p.xpath(".//w:fldSimple")]
    for instruction in (complex_field, *simple_fields):
        if instruction.strip().upper().split()[:1] == ["PAGE"]:
            return _PAGE_FIELD
    return text


def _hf_text(doc) -> tuple[str, str]:
    """提取页眉/页脚文本（各 section 的 header/footer 合并去重）。"""
    hs: list[str] = []
    fs: list[str] = []
    for sec in doc.sections:
        for part in (sec.header, sec.first_page_header, sec.even_page_header):
            try:
                for p in part.paragraphs:
                    if text := _hf_paragraph_text(p):
                        hs.append(text)
            except Exception:
                pass
        for part in (sec.footer, sec.first_page_footer, sec.even_page_footer):
            try:
                for p in part.paragraphs:
                    if text := _hf_paragraph_text(p):
                        fs.append(text)
            except Exception:
                pass
    return " ".join(dict.fromkeys(hs)), " ".join(dict.fromkeys(fs))


def _draw_centered(ctx: Ctx, text: str, cx: float, baseline: float, size: float) -> None:
    text = expand_chars(text, ctx)
    w = sum(char_advance_mm(ctx, c, size) for c in text)
    x = cx - w / 2.0
    for c in text:
        x += draw_char(ctx, c, x, baseline, size)


def _draw_hf(ctx: Ctx, box: tuple[float, float, float, float],
             htxt: str, ftxt: str, page_no: int) -> None:
    """页眉画在区域上方居中，页脚画在区域下方居中。"""
    bx, by, bw, bh = box
    cx = bx + bw / 2.0
    if htxt:
        _draw_centered(ctx, htxt.replace(_PAGE_FIELD, str(page_no)), cx, max(4.0, by - 4.0), 3.2)
    if ftxt:
        baseline = min(ctx.page_h - 1.0, by + bh + 6.0)
        _draw_centered(ctx, ftxt.replace(_PAGE_FIELD, str(page_no)), cx, baseline, 3.2)


def layout_docx(docx_path: str | Path | WordDocument, font: GFont, ctx: Ctx | None = None,
                potrace_exe: Path | None = None, max_pages: int = 1,
                boxes: list[tuple[float, float, float, float]] | None = None,
                skip_first_para: bool = False, with_headers: bool = True,
                default_pt: float = 11.0) -> LayoutResult:
    """boxes: 逐页书写区域 (x, y, w, h) 列表（同一纸面坐标系）；None=按 ctx 边距单页。

    第 1 区域（如表纸正文区）写满后进入下一区域（换纸页），页与页之间由调用方插换纸暂停。
    """
    ctx = ctx or Ctx(font)
    doc = docx_path if isinstance(docx_path, WordDocument) else Document(str(docx_path))
    ctx._word_gutter = _shared_gutter(doc) if ctx.word_fidelity else 0.0
    if boxes is None:
        boxes = [(ctx.ml, ctx.mt, ctx.content_w, ctx.page_h - ctx.mt - ctx.mb)]
    boxes = list(boxes)[:max_pages]
    page_no = 0
    truncated = False
    bx, by, bw, bh = boxes[0]
    y = by
    marks = [len(ctx.strokes)]  # ctx.strokes 中各页起始下标（相对本次调用，ctx 可能已累积内容）
    htxt, ftxt = ("", "")
    if with_headers:
        htxt, ftxt = _hf_text(doc)
        _draw_hf(ctx, boxes[0], htxt, ftxt, 1)

    def overflow(force: bool = False) -> bool:
        """超出当前区域时翻到下一区域；无后续区域则截断。"""
        nonlocal y, page_no, truncated, bx, by, bw, bh
        if not force and y <= by + bh:
            return False
        if page_no >= len(boxes) - 1:
            truncated = True
            return True
        page_no += 1
        bx, by, bw, bh = boxes[page_no]
        y = by
        marks.append(len(ctx.strokes))
        if with_headers:
            _draw_hf(ctx, boxes[page_no], htxt, ftxt, page_no + 1)
        return False

    def place_line(start, left, top, advance):
        """整行移至下一页，保留已选字形和随机笔迹，绝不在红线处切字。"""
        nonlocal truncated
        line = ctx.strokes[start:]
        ink_end = max((py for st in line for _, py in st.points), default=top)
        if max(top + advance, ink_end) <= by + bh + 1e-8:
            if left != bx:
                for st in line:
                    st.points = [(x + bx - left, py) for x, py in st.points]
            return top
        if ink_end <= by + bh and top <= by:
            return top  # 只有行后空白超界
        del ctx.strokes[start:]
        if ink_end - top > bh and top <= by:
            truncated = True
            return None
        if overflow(force=True):
            return None
        if ink_end - top > bh:
            truncated = True
            return None
        for st in line:
            st.points = [(x + bx - left, py + by - top) for x, py in st.points]
        ctx.strokes.extend(line)
        return by

    def page_break():
        return None if overflow(force=True) else (bx, by)

    lettering = defaultdict(list)

    def record_line(groups):
        lettering[page_no].extend(groups)

    pending_table = None

    def table_plan(element):
        nonlocal pending_table
        if pending_table is None or pending_table[0] is not element or pending_table[1] != (bx, bw):
            pending_table = element, (bx, bw), _measure_table(ctx, Table(element, doc), bx, bw, default_pt)
        return pending_table[2]

    pending_para = None
    para_seen = 0
    caption_table = None
    previous_after = 0.0
    for child in doc.element.body.iterchildren():
        if truncated:
            break
        if child.tag == qn("w:p"):
            para = Paragraph(child, doc)
            if skip_first_para and para_seen == 0 and para.text.strip():
                para_seen += 1
                continue  # 跳过首段（标题，表头题目栏已写）
            para_seen += 1
            caption_table = None
            if ctx.word_fidelity and y > by and _paragraph_flag(para, "pageBreakBefore"):
                if overflow(force=True):
                    break
                previous_after = 0.0
            if pending_para and pending_para[0] is child and pending_para[1] == bw:
                current = pending_para[2]
            else:
                current = _plan_paragraph(ctx, para, bw, default_pt)
            pending_para = None
            if ctx.word_fidelity:
                # 起笔位置已经由纸张预设指定。相邻段落按 Word 取段前与段后的较大值。
                overlap = current.before if y == by else min(previous_after, current.before)
                current.before -= overlap
                current.height -= overlap
                if (not current.anchors and current.border is None
                        and not any(ln["page_break"] for ln in current.lines)
                        and all(it[0] == "c" and it[1].isspace() for ln in current.lines for it in ln["items"])):
                    y += current.height
                    previous_after = current.after
                    continue
            est = current.height
            need = current.initial_height
            following = child.getnext()
            if following is not None and following.tag == qn("w:p") and _keep_with_next(para):
                next_para = Paragraph(following, doc)
                if not ctx.word_fidelity or not _paragraph_flag(next_para, "pageBreakBefore"):
                    upcoming = _plan_paragraph(ctx, next_para, bw, default_pt)
                    pending_para = following, bw, upcoming
                    next_need = upcoming.initial_height
                    if est + next_need <= bh:
                        need = est + next_need
            if following is not None and following.tag == qn("w:tbl") and _keep_with_next(para):
                plan = table_plan(following)
                if plan.breaks:
                    full = est + plan.rows[-1]
                    first_rows = est + plan.rows[plan.breaks[0]]
                    if first_rows <= bh:
                        need = full if full <= bh else first_rows
                        caption_table = following
            if need <= bh and y + need > by + bh and y > by:
                old_width = bw
                if overflow(force=True):
                    break
                if old_width != bw:
                    current = _plan_paragraph(ctx, para, bw, default_pt)
                if ctx.word_fidelity:
                    current.height -= current.before
                    current.before = 0.0
            y = layout_paragraph(ctx, para, y, bx, bw, default_pt=default_pt,
                                 place_line=place_line, plan=current, page_break=page_break,
                                 record_line=record_line if ctx.handwriting else None)
            previous_after = current.after
        elif child.tag == qn("w:tbl"):
            previous_after = 0.0
            start = 0
            while not truncated:
                plan = table_plan(child)
                if start == len(plan.rows) - 1:
                    if start:
                        y += _TABLE_AFTER
                    break
                available = by + bh - y
                # A table that fits on a fresh page stays together. Larger
                # tables continue at row boundaries without cutting merges.
                whole = plan.rows[-1] - plan.rows[start]
                if start == 0 and child is not caption_table and available < whole <= bh and y > by:
                    overflow(force=True)
                    continue
                stop = max((end for end in plan.breaks
                            if end > start and plan.rows[end] - plan.rows[start] <= available + 1e-8),
                           default=start)
                if stop == start:
                    if y > by:
                        overflow(force=True)
                        continue
                    # Even a fresh page cannot fit this row or merged group.
                    # Report truncation instead of drawing beyond the body.
                    truncated = True
                    break
                y = _draw_table_rows(ctx, plan, y, start, stop)
                start = stop
                if start < len(plan.rows) - 1:
                    overflow(force=True)

    # 拆页 → 逐页纸面裁剪（超出页底/页外的笔画丢弃，防悬空/撞机）
    marks.append(len(ctx.strokes))
    pages: list[list[Stroke]] = []
    for i in range(len(marks) - 1):
        seg = ctx.strokes[marks[i] : marks[i + 1]]
        if i in lettering:
            # 段落边线、表格和图文混排行保持原位，也给相邻的手写行留出边界。
            written = {id(st) for line in lettering[i] for g in line for st in g.strokes}
            fixed = (st for st in seg if id(st) not in written)
            style_page(lettering[i], boxes[i], ctx.handwriting, i, rules=fixed)
        clipped: list[Stroke] = []
        for st in seg:
            pts = [(x, yy) for x, yy in st.points
                   if -200.0 <= x <= ctx.page_w + 1.0 and yy <= ctx.page_h + 1.0]
            if len(pts) >= 2:
                clipped.append(Stroke(pts))
            elif len(st.points) != len(pts):
                truncated = True
        if len(clipped) != len(seg):
            truncated = True
        pages.append(clipped)
    all_strokes = [st for p in pages for st in p]

    return LayoutResult(width=ctx.page_w, height=ctx.page_h,
                        strokes=all_strokes, missing=sorted(set(ctx.missing)),
                        pages_used=page_no + 1, truncated=truncated, pages=pages)

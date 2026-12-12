"""gfont 字库读取 —— 奎享雕刻 .gfont 格式（实测）。

结构：[8字节头][字形数据段][ZIP]
ZIP 条目名 = Unicode 码点十进制字符串，值为：
    [u16 BE 码点][u16 0][u16 BE 浮点数个数][float32 BE x,y,...][u32 BE flags数][flags 字节]
flags 每点一字节：0x00 = 笔画起点（抬笔移过去再落笔），0x01 = 连笔。
坐标系：x 向右，y 向下，基线 y=0，字身约 y∈[-450,+21]（em≈470 单位）。
"""

from __future__ import annotations

import io
import json
import math
import struct
import zipfile
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path

EM_UNITS = 470.0  # 字身高度兜底（单位）：量测失败时才用
# em 标定参考字集：覆盖高低/宽窄字形，避免按 ZIP 条目顺序抽样（顺序取决于打包工具）
EM_REF_CHARS = "永国字文一张威特报告实验专业班次一二三四五六七八九十口日月田中人大小上下"
BASELINE = 0.0


@dataclass
class Glyph:
    char: str
    strokes: list[list[tuple[float, float]]] = field(default_factory=list)
    max_x: float = 0.0
    min_x: float = 0.0

    @property
    def advance(self) -> float:
        return self.max_x - self.min_x


class GFont:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        raw = self.path.read_bytes()
        self.header = raw[:8]
        # ZipFile 根据中央目录定位 ZIP，允许 gfont 在 ZIP 前附加数据。
        try:
            self._zf = zipfile.ZipFile(io.BytesIO(raw))
        except zipfile.BadZipFile as exc:
            raise ValueError(f"不是有效的 gfont（ZIP 段损坏）: {self.path}") from exc
        self._entries: dict[str, str] = {}
        for name in self._zf.namelist():
            code = name.rsplit("/", 1)[-1]
            if not (code.isascii() and code.isdecimal()):
                continue
            digits = code.lstrip("0") or "0"
            if len(digits) > 7 or int(digits) > 0x10ffff:
                continue
            ch = chr(int(digits))
            if ch not in self._entries or name == digits:
                self._entries[ch] = name
        self._cache: dict[str, Glyph] = {}
        self.ink_forms = self._read_ink_forms(self._zf.comment)

    def _read_ink_forms(self, comment: bytes) -> dict:
        """可选扩展只携带数字轨迹，普通字库和无关 ZIP 注释仍走原流程。"""
        tag = b"BT-INK-1:"
        if not comment.startswith(tag):
            return {}
        try:
            forms = json.loads(comment[len(tag):])
            if not isinstance(forms, dict):
                raise ValueError("数字变体须为映射")
            for key, choices in forms.items():
                if not (1 <= len(key) <= 3 and key.isascii() and key.isdigit()
                        and all(c in self for c in key) and isinstance(choices, list) and choices):
                    raise ValueError("数字变体名或字形无效")
                for strokes in choices:
                    if not isinstance(strokes, list) or not strokes:
                        raise ValueError("数字变体缺少笔画")
                    for stroke in strokes:
                        if not isinstance(stroke, list) or len(stroke) < 2:
                            raise ValueError("数字变体笔画不完整")
                        for point in stroke:
                            if not isinstance(point, list) or len(point) != 2:
                                raise ValueError("数字变体坐标格式错误")
                            x, y = point
                            if (type(x) not in (int, float) or type(y) not in (int, float)
                                    or not (-10 <= x <= 200 and -78 <= y <= 4)):
                                raise ValueError("数字变体坐标超界")
            return forms
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValueError(f"字库数字变体无效：{exc}") from exc

    @property
    def em(self) -> float:
        """字身高度（单位）：按参考字集量测（缺字时退回抽样）。

        各字库单位尺度差 200 倍（blood8≈570、苏一诺≈78、奎享手写体2≈3），
        只做相对归一，不设绝对下限——曾有 max(100.0,…) 把苏一诺压到名义尺寸
        0.67 倍（blood8 是 0.81 倍），表现为"该字体怎么调都偏小"。
        """
        if getattr(self, "_em", None) is None:
            hs = self._em_samples(EM_REF_CHARS)
            if len(hs) < 6:   # 参考字缺失太多（生僻小字库）→ 退回条目抽样
                hs = self._em_samples(self.chars()[:120])
            if hs:
                hs.sort()
                # p85：中位会被稀疏小字库拉低→其余字相对爆大（自制库实证）
                self._em = max(1.0, hs[int(len(hs) * 0.85)] * 1.05)
            else:
                self._em = EM_UNITS
        return self._em

    def _em_samples(self, chars) -> list[float]:
        hs = []
        for ch in chars:
            if ch not in self._entries:
                continue
            try:
                g = self.glyph(ch)
            except Exception:
                continue
            ys = [y for st in g.strokes for _x, y in st]
            if ys:
                hs.append(max(ys) - min(ys))
        return hs

    def chars(self) -> list[str]:
        return list(self._entries)

    def preview_chars(self, limit: int = 6) -> str:
        """优先预览常用样字，小字库按实际可绘制字形补足。"""
        sample = []
        for ch in chain("测试文本段落", self._entries):
            if ch in self and ch not in sample and ch.isprintable() and not ch.isspace():
                if any(len(stroke) >= 2 for stroke in self.glyph(ch).strokes):
                    sample.append(ch)
                    if len(sample) == limit:
                        break
        return "".join(sample)

    def __contains__(self, ch: str) -> bool:
        return ch in self._entries

    def glyph(self, ch: str) -> Glyph:
        if ch in self._cache:
            return self._cache[ch]
        if ch not in self._entries:
            raise KeyError(f"字库无此字: {ch!r}")
        g = self._decode(ch, self._zf.read(self._entries[ch]))
        self._cache[ch] = g
        return g

    @staticmethod
    def _decode(ch: str, raw: bytes) -> Glyph:
        if len(raw) < 6:
            raise ValueError(f"字形 {ch!r} 的数据头不完整")
        cp, zero, nfloat = struct.unpack(">HHH", raw[:6])
        if nfloat % 2 or len(raw) < 10 + 4 * nfloat:
            raise ValueError(f"字形 {ch!r} 的坐标数据不完整")
        floats = struct.unpack(f">{nfloat}f", raw[6 : 6 + nfloat * 4])
        off = 6 + nfloat * 4
        (nflags,) = struct.unpack(">I", raw[off : off + 4])
        if nflags > len(raw) - off - 4 or not all(map(math.isfinite, floats)):
            raise ValueError(f"字形 {ch!r} 的笔画标记或坐标无效")
        flags = raw[off + 4 : off + 4 + nflags]
        points = [(floats[i], floats[i + 1]) for i in range(0, nfloat, 2)]
        strokes: list[list[tuple[float, float]]] = []
        cur: list[tuple[float, float]] = []
        for i, pt in enumerate(points):
            start = i < len(flags) and flags[i] == 0x00
            if start and cur:
                strokes.append(cur)
                cur = []
            cur.append(pt)
        if cur:
            strokes.append(cur)
        # 排版与 G-code 以两点为最短笔画。零长度线段保留单点落笔的位置。
        for stroke in strokes:
            if len(stroke) == 1:
                stroke.append(stroke[0])
        xs = [p[0] for s in strokes for p in s] or [0.0]
        return Glyph(char=ch, strokes=strokes, max_x=max(xs), min_x=min(xs))

    def close(self) -> None:
        self._zf.close()



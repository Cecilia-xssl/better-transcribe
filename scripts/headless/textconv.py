"""纯文本 / Markdown → docx（排版管线复用）。

只做"能写在纸上"的最小转换：去掉 Markdown 语法标记，标题按级别放大字号，
列表保留圆点，表格行压成空格分隔（去掉 |---| 分隔行）。正文一律 11pt，
与模板「字号」基准一致（layout 会按 body_pt/11 等比缩放）。
"""

from __future__ import annotations

import re
from pathlib import Path

# 标题级别 → 字号(pt)；正文 11pt 与 REF_PT 对齐，默认不改版面大小
_HEAD_PT = {1: 16.0, 2: 14.0, 3: 12.5, 4: 12.0, 5: 11.5, 6: 11.0}
_BODY_PT = 11.0

_INLINE = [
    (re.compile(r"`([^`]*)`"), r"\1"),
    (re.compile(r"\*\*([^*]+)\*\*"), r"\1"),
    (re.compile(r"(?<!\*)\*([^*]+)\*(?!\*)"), r"\1"),
    (re.compile(r"__([^_]+)__"), r"\1"),
    (re.compile(r"~~([^~]+)~~"), r"\1"),
    (re.compile(r"!\[[^\]]*\]\([^)]*\)"), ""),          # 图片 → 丢弃（纸上写不了）
    (re.compile(r"\[([^\]]*)\]\([^)]*\)"), r"\1"),      # 链接 → 文字
]

_HR = re.compile(r"^\s*([-*_])\1{2,}\s*$")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_ATX = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_UL = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_OL = re.compile(r"^(\s*)(\d{1,3})[.)]\s+(.*)$")
_QUOTE = re.compile(r"^\s{0,3}>\s?(.*)$")


def _read_text(src: Path) -> str:
    raw = src.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030", "utf-16", "utf-16-le"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, UnicodeError):
            continue
    return raw.decode("utf-8", errors="replace")


def _strip_inline(s: str) -> str:
    for pat, rep in _INLINE:
        s = pat.sub(rep, s)
    return s.replace("\\", "")


def md_lines(text: str) -> list[tuple[int, str]]:
    """→ [(级别, 文本)]；级别 0=正文，1..6=标题。空行保留为空正文（段落间距）。"""
    out: list[tuple[int, str]] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.rstrip()
        if _HR.match(line) or _TABLE_SEP.match(line):
            continue
        if line.strip().startswith("```") or line.strip().startswith("~~~"):
            continue                      # 代码围栏标记本身不写，内容照写
        m = _ATX.match(line)
        if m:
            out.append((len(m.group(1)), _strip_inline(m.group(2))))
            continue
        if line.strip().startswith("|") and line.count("|") >= 2:
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            out.append((0, _strip_inline("  ".join(c for c in cells if c))))
            continue
        m = _QUOTE.match(line)
        if m:
            out.append((0, _strip_inline(m.group(1))))
            continue
        m = _OL.match(line)
        if m:
            out.append((0, f"{m.group(2)}. {_strip_inline(m.group(3))}"))
            continue
        m = _UL.match(line)
        if m:
            out.append((0, "· " + _strip_inline(m.group(2))))
            continue
        out.append((0, _strip_inline(line)))
    return out


def text_to_docx(src: str | Path, dst: str | Path) -> Path:
    """把 .txt/.md 写成 docx（覆盖已有 dst）。返回 dst。"""
    from docx import Document
    from docx.shared import Pt

    src, dst = Path(src), Path(dst)
    body = md_lines(_read_text(src))
    doc = Document()
    # 去掉 python-docx 默认模板带来的空段落
    for p in list(doc.paragraphs):
        p._p.getparent().remove(p._p)
    for level, txt in body:
        para = doc.add_paragraph()
        run = para.add_run(txt)
        if level:
            run.bold = True
        run.font.size = Pt(_HEAD_PT.get(level, _BODY_PT) if level else _BODY_PT)
    dst.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(dst))
    return dst

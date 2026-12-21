"""从 Word 导出的 PDF 读取定稿坐标，用手写字库替换字形，保留换行、分页和栏线。"""

from __future__ import annotations

from math import isfinite

from handwriting import Letter, style_page
from layout import (Ctx, LayoutResult, PT2MM, Stroke, _image_polylines, _pick_font,
                    digit_run, draw_char, expand_chars)


def _rules(page):
    """Word 的表格线、段落边线和下划线可能是描边，也可能是填充的窄长矩形。"""
    seen = set()
    for group in page.get_drawings():
        stroke = group.get("color")
        if stroke is not None and min(stroke) < .97 and group.get("stroke_opacity", 1):
            for op, *args in group["items"]:
                if op == "l":
                    points = args[:2]
                elif op == "re":
                    rect = args[0]
                    points = [rect.tl, rect.tr, rect.br, rect.bl, rect.tl]
                else:
                    continue
                for a, b in zip(points, points[1:]):
                    key = tuple(sorted((tuple(a), tuple(b))))
                    if key not in seen and a != b:
                        seen.add(key)
                        yield key
        elif (group.get("fill") and min(group["fill"]) < .97
              and group.get("fill_opacity", 1)):
            # 大块底色、文字框背景和白色装饰不描边。窄条取中线，防止重复走笔。
            for op, *args in group["items"]:
                if op != "re":
                    continue
                r = args[0]
                if min(r.width, r.height) > 3 or max(r.width, r.height) < 4:
                    continue
                if r.width > r.height:
                    y = (r.y0 + r.y1) / 2
                    key = ((r.x0, y), (r.x1, y))
                else:
                    x = (r.x0 + r.x1) / 2
                    key = ((x, r.y0), (x, r.y1))
                if key not in seen:
                    seen.add(key)
                    yield key


def _cells(ctx, line):
    """字格的起点沿用原稿。Word 挤压标点时，右边界以后一字实际起点为限。"""
    if line["dir"] != (1.0, 0.0):
        raise ValueError("固定版式暂不支持旋转或竖排文字")
    chars = [(c, span["size"]) for span in line["spans"] if span.get("alpha", 255)
             for c in span["chars"] if c["c"].strip() and c["c"] not in "\u200b\ufeff"]
    for i, (c, size) in enumerate(chars):
        x, y = c["origin"]
        width = c["bbox"][2] - x
        if i + 1 < len(chars):
            dx = chars[i + 1][0]["origin"][0] - x
            if dx > 0:
                width = min(width, dx)
        text = expand_chars(c["c"], ctx)
        width = (width if width > 0 else size) / len(text)
        for j, ch in enumerate(text):
            yield ch, (x + j * width) * PT2MM, y * PT2MM, width * PT2MM, size * PT2MM


def _line(ctx, line):
    cells = list(_cells(ctx, line))
    runs = []
    previous_end = None
    items = [("c", ch, .94 * em, x, _pick_font(ctx, ch)) for ch, x, _, _, em in cells]
    i = 0
    while i < len(cells):
        ch, x, y, w, em = cells[i]
        _, _, size, _, font = items[i]
        start = len(ctx.strokes)
        n = 0
        if ch.isdecimal() and getattr(font, "ink_forms", None):
            # 仅允许同一基线相邻数字连笔，不能横跨空格或制表位。
            stop = i + 1
            while stop < min(i + 3, len(cells)):
                prev, cur = cells[stop - 1], cells[stop]
                if abs(cur[2] - y) > .01 or abs(cur[1] - prev[1] - prev[3]) > .1 * em:
                    break
                stop += 1
            n = digit_run(ctx, items[i:stop], 0, 0, 0)
        if not n:
            draw_char(ctx, ch, 0, 0, size, font)
            n = 1
        end = cells[i + n - 1]
        i += n
        ink = ctx.strokes[start:]
        if not ink:
            continue
        w = end[1] + end[3] - x
        xs = [px for st in ink for px, _ in st.points]
        if not xs:
            continue
        # 字形只向本格内收窄，不让宽字挤到下一格。保留字库的基线和标点高低。
        left, right = min(xs), max(xs)
        sx = min(1., .91 * w / max(right - left, 1e-6))
        align = .5
        if w > .7 * em:
            if ch in "、，。；：！？》」】）〕”’":
                align = .22
            elif ch in "《「【（〔“‘":
                align = .78
        x += (w - (right - left) * sx) * align
        baseline = y + .06 * em
        for st in ink:
            st.points = [(x + (px - left) * sx, baseline + py) for px, py in st.points]
        if ctx.handwriting:
            # 留出制表位和分栏，数字连笔整组保留。
            first = cells[i - n]
            if previous_end is None or first[1] - previous_end > .6 * em:
                runs.append([])
            runs[-1].append(Letter("".join(c[0] for c in cells[i - n:i]), em, ink))
            previous_end = end[1] + end[3]
    return runs


def _page(ctx, page):
    if page.rotation:
        raise ValueError("固定版式暂不支持旋转页面")
    blocks = page.get_text("rawdict")["blocks"]
    # Word 有时先写入页脚对象。按纸面次序绘制，进度定位不从页脚开始。
    parts = [(ln["bbox"][1], ln["bbox"][0], "line", ln)
             for b in blocks for ln in b.get("lines", ())]
    parts.extend((min(a[1], b[1]), a[0], "rule", (a, b)) for a, b in _rules(page))
    parts.extend((b["bbox"][1], b["bbox"][0], "image", b) for b in blocks if b["type"] == 1)
    reserved, runs, rules = [], [], []
    for _, _, kind, item in sorted(parts, key=lambda part: part[:2]):
        if kind == "line":
            runs.extend(_line(ctx, item))
        elif kind == "rule":
            rule = Stroke([(x * PT2MM, y * PT2MM) for x, y in item])
            ctx.strokes.append(rule)
            rules.append(rule)
        else:
            x, y, r, bottom = (v * PT2MM for v in item["bbox"])
            # 关闭图片时仍保留原图位置，避免页首照片被挤出正文框。
            reserved.extend([(x, y), (r, bottom)])
            paths = (_image_polylines(ctx, item["image"], r - x, bottom - y, fixed_page=True)
                     if ctx.draw_images or ctx.draw_charts else None)
            if not paths:
                ctx.missing.append("[图片留白]")
            for pts in paths or ():
                if len(pts) >= 2:
                    ctx.strokes.append(Stroke([(x + u, y + v) for u, v in pts]))
    return reserved, runs, rules


def layout_fixed(pdf_path, ctx: Ctx, box, max_pages: int) -> LayoutResult:
    """将全稿用统一比例放入书写框。保留每页的纸张中轴和原稿相对行位。"""
    try:
        import pymupdf as fitz
    except ImportError:
        import fitz

    bx, by, bw, bh = box
    if (max_pages < 1 or not all(isfinite(v) for v in box) or min(bw, bh) <= 0
            or min(bx, by) < 0 or bx + bw > ctx.page_w + 1e-6 or by + bh > ctx.page_h + 1e-6):
        raise ValueError("书写区超出纸张或页数无效")
    pages = []
    lettering = []
    centers = []
    reserved = []
    first = len(ctx.strokes)
    with fitz.open(pdf_path) as doc:
        truncated = len(doc) > max_pages
        for i in range(min(len(doc), max_pages)):
            page = doc[i]
            start = len(ctx.strokes)
            center = page.rect.width * PT2MM / 2
            pictures, runs, rules = _page(ctx, page)
            reserved.extend((x - center, y) for x, y in pictures)
            lettering.append((runs, rules, pictures))
            pages.append(ctx.strokes[start:])
            centers.append(center)
    strokes = ctx.strokes[first:]
    if not strokes:
        if any(len(ch) == 1 for ch in ctx.missing):
            # 仍须把缺字交给调用方，供二级字库重绘。
            return LayoutResult(ctx.page_w, ctx.page_h, missing=list(ctx.missing),
                                pages_used=len(pages), pages=pages, truncated=truncated)
        raise ValueError("未找到可誊抄的文字或线条，请检查文档和绘图选项")
    top = min(y for st in strokes for _, y in st.points)
    bottom = max(y for st in strokes for _, y in st.points)
    half = max(abs(x - center) for items, center in zip(pages, centers)
               for st in items for x, _ in st.points)
    for dx, y in reserved:
        top, bottom, half = min(top, y), max(bottom, y), max(half, abs(dx))
    # 短信函、单个标题等不应因内容少而被放大至满页。
    scale = min(1.10, bw / max(2 * half, 1e-6), bh / max(bottom - top, 1e-6))
    for i, (items, center) in enumerate(zip(pages, centers)):
        def project(x, y):
            return bx + bw / 2 + (x - center) * scale, by + (y - top) * scale

        for st in items:
            st.points = [project(x, y) for x, y in st.points]
        runs, rules, pictures = lettering[i]
        regions = [(*project(*a), *project(*b)) for a, b in zip(pictures[::2], pictures[1::2])]
        style_page(runs, box, ctx.handwriting, i, scale, rules, regions)
    return LayoutResult(ctx.page_w, ctx.page_h, strokes=strokes, missing=list(ctx.missing),
                        pages_used=len(pages), pages=pages, truncated=truncated)

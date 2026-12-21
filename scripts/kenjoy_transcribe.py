"""kenjoy_transcribe.py —— 批量誊抄实验报告：每份 = 表头栏位 + 正文（仅跳过已写入表头的标题段）。

页面构成：第 1 页 = 表纸（表头 y≈17-30 + 正文区 y40-225），续页 = 换纸整页。
页间流程：停右下角 → 电机松开 → 换纸（不要移动笔架）→ 按回车继续。

用法（建议在独立控制台窗口运行）：
  python -u kenjoy_transcribe.py --report-dir "实验报告"
  python -u kenjoy_transcribe.py --report-dir ... --dry-run      # 只出预览和 gcode
  python -u kenjoy_transcribe.py --report-dir ... --skip "附件"
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL / "scripts" / "headless"))

import kenjoy_common as kc  # noqa: E402
from gcode import (GCodeConfig, strokes_to_gcode, safe_lift_z,  # noqa: E402
                   compensation_range, estimate_pages_seconds)
from gfont import GFont  # noqa: E402
from layout import Ctx, Stroke, layout_docx  # noqa: E402
from template import PaperTemplate, fill_sheet, pages_match  # noqa: E402
from paper import check_presets, writing_box
from handwriting import PLAIN, handwriting_for
import formula as fx  # noqa: E402

TEMPLATES = Path(__file__).resolve().parent.parent / "scripts" / "headless" / "templates"


def render_pages(pages, width: float, height: float, out_png: Path, scale: int = 2) -> None:
    from PIL import Image, ImageDraw

    gap = 8
    W = int(width * scale)
    H = int((height + gap) * len(pages) * scale)
    im = Image.new("L", (W, H), 200)
    dr = ImageDraw.Draw(im)
    for si, strokes in enumerate(pages):
        oy = int((height + gap) * si * scale)
        dr.rectangle([0, oy, W - 1, oy + int(height * scale) - 1], fill=255, outline=120)
        for s in strokes:
            pts = [(x * scale, oy + y * scale) for x, y in s.points]
            if len(pts) >= 2:
                dr.line(pts, fill=0, width=2)
    im.save(out_png)


def render_one_page(strokes, width: float, height: float, out_png: Path, scale: int = 12) -> None:
    """高清渲染：scale=像素/mm（12 ≈ 300dpi）。"""
    from PIL import Image, ImageDraw

    W = int(width * scale)
    H = int(height * scale)
    im = Image.new("L", (W, H), 255)
    dr = ImageDraw.Draw(im)
    dr.rectangle([0, 0, W - 1, H - 1], outline=120)
    lw = max(2, scale // 3)   # 线宽随分辨率缩放（防高 dpi 下笔画纤细）
    for s in strokes:
        pts = [(x * scale, y * scale) for x, y in s.points]
        if len(pts) >= 2:
            dr.line(pts, fill=0, width=lw)
    im.save(out_png)


def locate_stroke(batch_pages, tx: float, ty: float):
    """按内容坐标最近邻定位 → (页索引, 笔索引, 匹配距离mm)。"""
    best = (1e18, 0, 0)
    for pi, pg in enumerate(batch_pages):
        for si, s in enumerate(pg):
            for (px, py) in s.points:
                d = (px - tx) ** 2 + (py - ty) ** 2
                if d < best[0]:
                    best = (d, pi, si)
    return best[1], best[2], best[0] ** 0.5


def enrich_stop_state(full_pages, full_labels, full_meta,
                      off_x: float, off_y: float, state_path=None) -> None:
    """断点机器坐标 → （第几份文件/文件内第几页/页内进度%），供网页自动回填起点。

    full_* 必须是未裁剪的完整页列表：进度%按整页绝对口径（下取整到 0.001%）。
    若传裁剪后的列表，手动起点后的分母只剩余量，回填值会整体偏小。
    """
    st_path = Path(state_path) if state_path else (
        Path.home() / ".KenjoyDraw" / "mimo-outbox" / "GRBL_STOP_STATE.json")
    if not st_path.exists() or not full_pages:
        return
    try:
        st = json.loads(st_path.read_text(encoding="utf-8"))
        mpos = st.get("mpos")
        if not mpos:
            return
        pi, si, dist = locate_stroke(full_pages,
                                     float(mpos[0]) - off_x, float(mpos[1]) - off_y)
        ri, rp = full_meta[pi]
        pct_milli = si * 100000 // max(len(full_pages[pi]), 1)  # 下取整到 0.001%
        st["report_idx"] = int(ri)
        st["report_page"] = int(rp)
        st["progress_pct"] = pct_milli / 1000.0
        st["label"] = full_labels[pi] if pi < len(full_labels) else ""
        st_path.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"断点已记录起点：{st['label']}（页内 {st['progress_pct']:.3f}%，匹配 {dist:.2f}mm）")
    except Exception:
        pass


def report_title(doc, stem):
    """只将明确的报告标题注入公式，普通正文和章节标题均保留。"""
    if doc is not None and doc.paragraphs:
        first = doc.paragraphs[0]
        text = first.text.strip()
        if text and (first.style.style_id == "Title" or text == stem or
                     re.match(r"^实验[一二三四五六七八九十\d]+[\s、：:._-]", text)):
            return text
    return stem


def title_in_header(doc, tpl, fields):
    if doc is None or not doc.paragraphs:
        return False
    first = doc.paragraphs[0]
    if first._p.xpath(".//w:drawing|.//w:pict|.//w:object|.//m:oMath"):
        return False
    title = re.sub(r"\s+", "", first.text)
    printed = "".join(str(fields.get(key, "")) for key in ("实验编号", "题目")
                      if key in tpl.slots and tpl.slots[key].enabled and pages_match(tpl.slots[key].pages, 1))
    return bool(title) and title == re.sub(r"\s+", "", printed)


def main() -> int:
    cfg = kc.load_config()
    ap = argparse.ArgumentParser(description="批量誊抄实验报告")
    ap.add_argument("--report-dir", required=False,
                    help="报告目录（与 --file 二选一）")
    ap.add_argument("--file", action="append", default=None,
                    help="显式文件（可多次）：按给出顺序誊抄，不扫描目录、不受跳过过滤")
    ap.add_argument("--name", default=None)
    ap.add_argument("--class", dest="klass", default=None)
    ap.add_argument("--date", default=None, help="留空=不写日期")
    ap.add_argument("--skip", action="append", default=None,
                    help="文件名含此串的跳过（可多次）；缺省取配置文件 skip")
    ap.add_argument("--font")
    ap.add_argument("--jitter", type=float, default=3.0)
    ap.add_argument("--pages-per-report", type=int, default=6)
    ap.add_argument("--file-idx", dest="file_idx", default=None,
                    help="队列序号（1 起，逗号分隔，与 --file 顺序对应）：增量预览按真实队列位置命名页图")
    ap.add_argument("--merge-manifest", dest="merge_manifest", action="store_true",
                    help="增量预览：保留本次未重排文件的旧页图记录")
    ap.add_argument("--feed", type=float, default=None, help="画线速度 mm/min（默认取模板）")
    ap.add_argument("--z-on", type=float, dest="z_on", default=None, help="落笔 Z mm（默认取模板）")
    ap.add_argument("--z-off", type=float, dest="z_off", default=None, help="抬笔 Z mm（默认取模板）")
    ap.add_argument("--tilt-x", type=float, dest="tilt_x", default=None,
                    help="立体补偿：右缘落笔修正 mm ±2（含网格合计，默认取模板）")
    ap.add_argument("--tilt-y", type=float, dest="tilt_y", default=None,
                    help="立体补偿：下缘落笔修正 mm ±2（含网格合计，默认取模板）")
    ap.add_argument("--port", default="COM5")
    ap.add_argument("--offset-x", type=float, default=None,
                    help="整体 X 偏移补偿 mm（默认取模板 offset_x；L 顶点偏右时用负值）")
    ap.add_argument("--offset-y", type=float, default=None,
                    help="整体 Y 偏移补偿 mm（默认取模板 offset_y；L 顶点偏下时用负值）")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--from-report", type=int, default=0,
                    help="从第 N 份文件开始写（1 起）")
    ap.add_argument("--report-page", type=int, default=0,
                    help="该文件的第 M 页（1 起）")
    ap.add_argument("--progress", type=float, default=None,
                    help="从该页进度 P%% 处继续（0-100，按笔画比例）")
    ap.add_argument("--skip-strokes", type=int, default=0,
                    help="高级：页内直接跳过 N 笔（与 --progress 互斥，优先）")
    ap.add_argument("--resume", action="store_true",
                    help="从上次暂停/中断位置继续（读 GRBL_STOP_STATE.json 自动定位断点）")
    ap.add_argument("--auto-confirm", action="store_true",
                    help="跳过启动前的人工确认（网页/自动化用）")
    ap.add_argument("--verify-dot", action=argparse.BooleanOptionalAction, default=None,
                    help="开始前画定位点并暂停校验（默认取模板 verify_dot）")
    ap.add_argument("--tpl-list", default="",
                    help="每份文件的模板名（逗号分隔，与 --file 顺序对齐；空项=照抄）")
    ap.add_argument("--live-template", default="",
                    help="实时模板 JSON（覆盖「默认」模板——预览所见即所得）")
    ap.add_argument("--preview-fast", action="store_true",
                    help="预览快速模式：按指定页数排版，跳过 G-code 生成")
    ap.add_argument("--out")
    args = ap.parse_args()
    if args.pages_per_report < 1:
        ap.error("每份报告至少需要一页")

    # 模板与字库（默认模板=机器参数/纸张基准；逐文件可换模板库里的其他模板）
    TPL_LIB = Path.home() / ".KenjoyDraw" / "mimo-outbox" / "templates"

    _live = Path(args.live_template) if args.live_template else None

    def load_tpl_named(name: str) -> dict:
        if name in ("", "默认", "default"):
            p = _live if (_live and _live.exists()) else (TEMPLATES / "scau-report-16k.json")
        else:
            p = TPL_LIB / (name + ".json")
        return json.loads(p.read_text(encoding="utf-8"))

    tpath = (Path(args.live_template) if (args.live_template and Path(args.live_template).exists())
             else (TEMPLATES / "scau-report-16k.json"))
    td = json.loads(tpath.read_text(encoding="utf-8"))
    check_presets(td)
    err = fx.validate_slots(td)  # 公式先校验（防写到纸上才发现语法错）
    if err:
        print(err, file=sys.stderr)
        return 2
    machine = td
    # 整体偏移补偿：命令行 > 模板 offset_x/offset_y（试写标定值，已固化）
    off_x = args.offset_x if args.offset_x is not None else float(td.get("offset_x", 0.0))
    off_y = args.offset_y if args.offset_y is not None else float(td.get("offset_y", 0.0))
    pk_x = float(td.get("park_x", off_x))   # 停靠位置（机器坐标，可自定义）
    pk_y = float(td.get("park_y", off_y))
    font_name = args.font or str(td.get("font") or "") or cfg.get("default_font") or ""
    font_path = kc.find_font(font_name, cfg)
    if not font_path:
        tried = "；".join(str(d) for d in kc.font_search_dirs(cfg)) or "(无字库目录)"
        print(f"字体不可用：{font_name}（已查：{tried}）", file=sys.stderr)
        return 1
    _gfont_cache: dict[str, GFont] = {}

    def _load_gfont(path, name=""):
        key = str(path)
        if key not in _gfont_cache:
            g = GFont(path)
            g._kenjoy_name = name
            _gfont_cache[key] = g
        return _gfont_cache[key]

    font = _load_gfont(font_path, font_name)

    _fb_cache: dict = {}

    def fallback_gfont(design: dict | None):
        """缺字兜底字库：模板 fallback_font > 配置 fallback_font > 机器默认字库。

        留空 = 用默认字库自动兜底；"none"/"off"/"无" = 关闭兜底。
        """
        raw = (str((design or {}).get("fallback_font") or "").strip()
               or str(cfg.get("fallback_font") or cfg.get("default_font") or "").strip())
        if not raw or raw.lower() in ("none", "off", "no", "无", "关闭"):
            return None
        if raw in _fb_cache:
            return _fb_cache[raw]
        p = kc.find_font(raw, cfg)
        if not p:
            print(f"  兜底字库不可用：{raw}（缺字将留空）", file=sys.stderr)
            _fb_cache[raw] = None
            return None
        fb = _load_gfont(p, raw)
        _fb_cache[raw] = fb
        print(f"  缺字兜底字库：{Path(p).name}")
        return fb

    # 报告清单：显式 --file（按给定顺序，不受跳过过滤）优先；否则扫描目录
    if args.file:
        reports = [Path(p) for p in args.file]
        if not any(p.is_file() for p in reports):
            print("--file 指定的文件都不存在。", file=sys.stderr)
            return 1
        print(f"显式文件 {len(reports)} 份（按给定顺序）")
    else:
        if not args.report_dir:
            print("需要 --report-dir 或 --file。", file=sys.stderr)
            return 1
        reports = sorted(
            r for r in Path(args.report_dir).iterdir()
            if r.suffix.lower() in {".docx", ".doc", ".pdf", ".xlsx", ".xlsm", ".xmind",
                                    ".musicxml", ".mxl", ".xml", ".md", ".markdown", ".txt"}
            and r.is_file()
        )
        skips = args.skip if args.skip is not None else [str(s) for s in (td.get("skip") or [])]
        skips = [s for s in skips if s]
        print(f"跳过关键词：{'、'.join(skips) if skips else '无'}"
              f"（{'命令行' if args.skip is not None else '配置文件'}）")
        reports = [r for r in reports if not any(s in r.stem for s in skips)]
    if not reports:
        print("没有可誊抄的报告。", file=sys.stderr)
        return 1

    # 队列序号（增量预览只跑子集时，页图/清单仍按真实队列位置编号，避免覆盖别的文件）
    _idx_of = list(range(1, len(reports) + 1))
    if args.file_idx:
        try:
            _given = [int(x) for x in str(args.file_idx).replace(" ", "").split(",") if x != ""]
        except ValueError:
            _given = []
        if len(_given) == len(reports) and len(set(_given)) == len(_given) and all(i > 0 for i in _given):
            _idx_of = _given
        else:
            print("--file-idx 必须为每份文件提供一个不同的正整数，改按顺序编号", file=sys.stderr)

    outdir = Path(args.out) if args.out else kc.new_outbox(cfg)
    outdir.mkdir(parents=True, exist_ok=True)

    # 逐份排版：表头 + 正文（每份独立 ctx，避免缺失项/笔画累积串扰）
    def make_ctx(fmix=None) -> Ctx:
        c = Ctx(font, page_w=tpl.paper_w, page_h=tpl.paper_h,
                margin_l=0, margin_r=0, margin_t=0, margin_b=0,
                word_fidelity=td.get("layout_mode") == "flow")
        c.jitter_pct = args.jitter
        c.handwriting = style if style != PLAIN else None
        c.flush_numbered = not copy_mode and td.get("flush_numbered") is True
        c.char_spacing_mm = float(td.get("char_spacing_mm", 0.55))
        c.punctuation_spacing_mm = float(td.get("punctuation_spacing_mm", 0.35))
        c.draw_charts = bool(td.get("draw_charts", True))
        c.draw_images = bool(td.get("draw_images", True))
        c.font_mix = fmix   # 显式传参（闭包读全局 font 曾致混排失效）
        c._mix_stats = {}
        c.fallback = fallback_gfont(td)   # 逐文件模板可各自指定兜底字库
        return c

    batch_pages = []
    page_labels = []  # 每页的人类标签（换纸提示）
    page_meta = []    # 每页 (报告序号, 报告内页号)，手动定位用
    rendered = []  # (队列序号, 源路径, 页列表, 纸宽, 纸高)
    print(f"共 {len(reports)} 份报告，默认字库 {font_path.name}（各文件可按模板覆盖），抖动 {args.jitter}\n")
    truncated_files = set()
    details = {}
    incomplete = set()
    _tpl_names = ([x.strip() for x in args.tpl_list.split(",")] if args.tpl_list
                  else [""] * len(reports))
    for ri, rp0 in enumerate(reports, 1):
        # “照抄”只跳过表头，已选择的纸张预设仍决定正文起点。
        tname = _tpl_names[ri - 1] if ri - 1 < len(_tpl_names) else "默认"
        copy_mode = (tname == "")
        td_i = machine if copy_mode else load_tpl_named(tname)
        if not copy_mode:
            err_i = fx.validate_slots(td_i)
            if err_i:
                print(f"模板「{tname}」公式错：{err_i}（跳过 {rp0.name}）", file=sys.stderr)
                continue
        td, tpl = td_i, PaperTemplate.from_dict(td_i)
        boxes = [writing_box(td, copy_mode)] * args.pages_per_report
        fixed = (td.get("layout_mode") == "fixed" and rp0.suffix.lower() in (".doc", ".docx", ".pdf"))
        label = "原版式" if fixed else ("照抄" if copy_mode else f"模板「{tname}」")
        print(f"  模式：{label}，正文区 {boxes[0]} mm")
        idx = _idx_of[ri - 1]
        style = handwriting_for(td)
        if args.jitter == 0:
            style["variation"] = 0
        details[idx] = dict(handwriting=style, paper_w=tpl.paper_w, paper_h=tpl.paper_h, box=boxes[0],
                            paper_profile=td.get("paper_profile"), template=tname, layout=label,
                            layout_mode=td.get("layout_mode"),
                            draw_charts=bool(td.get("draw_charts", True)),
                            draw_images=bool(td.get("draw_images", True)))
        # 逐文件字体：模板 font 字段 > --font > 配置默认
        _fname_i = args.font or str(td_i.get("font") or "") or (cfg.get("default_font") or "")
        if _fname_i != getattr(font, "_kenjoy_name", None):
            _fp_i = kc.find_font(_fname_i, cfg)
            if not _fp_i:
                print(f"模板字体不可用：{_fname_i}（跳过 {rp0.name}）", file=sys.stderr)
                continue
            font = _load_gfont(_fp_i, _fname_i)
            print(f"  字体：{_fname_i}")
        # 多字库组合（模板 font_mix=[{name,w}…]，按权重混排）
        _mix_i = []
        for _mi in (td_i.get("font_mix") or []):
            # 空名=配置默认字库（勿回落 td font——曾致「默认+其他」两段同库无混排）
            _mn = str(_mi.get("name") or "").strip() or str(cfg.get("default_font") or "")
            _mp = kc.find_font(_mn, cfg)
            if _mp:
                _mix_i.append((_load_gfont(_mp, _mn), float(_mi.get("w") or 1)))
        if len(_mix_i) > 1:
            font.font_mix = _mix_i
            print(f"  字库组合：{len(_mix_i)} 种")
        else:
            font.font_mix = _mix_i or None   # 单库即主字库，不另计组合

        try:
            doc = None
            if fixed:
                from kenjoy_fixed import fixed_pdf
                from pageink import layout_fixed
                rp = fixed_pdf(rp0)
            elif rp0.suffix.lower() not in (".musicxml", ".mxl", ".xml", ".xmind"):
                from docx import Document
                doc = Document(str(kc.ensure_docx(rp0)))
                if td.get("layout_mode") == "flow" and doc.element.body.xpath(".//w:txbxContent"):
                    raise ValueError("文档含浮动文本框，请选择「原版式」保留其内容和位置")
        except Exception as e:
            print(f"转换失败 {rp0.name}：{e}（跳过，继续下一份）", file=sys.stderr)
            continue
        fctx = fx.make_ctx(stem=rp0.stem, name=rp0.name, idx=_idx_of[ri - 1])

        fctx["title"] = report_title(doc, rp0.stem)

        def build_fields(page_no: int) -> dict:
            f = fx.resolve_slots(td, fctx, page_no)  # text=字面 / formula=公式按页求值
            if args.name is not None:
                f["姓名"] = args.name
            if args.klass is not None:
                f["专业班次"] = args.klass
            if args.date is not None:
                f["日期"] = args.date
            if "题目" in tpl.slots and not f.get("题目"):
                f["题目"] = rp0.stem  # 兼容：题目留空=文件名
            return f

        if not copy_mode:
            used_fields = {k: v for k, v in build_fields(1).items() if v}
            if used_fields:
                print(f"  栏位[{ri}] {used_fields}")

        _sfx = rp0.suffix.lower()
        if _sfx in (".musicxml", ".mxl") or (_sfx == ".xml"):
            # 乐谱按完整谱表换页，每页从当前正文框顶部重新排。
            import musicxml
            if _sfx == ".xml" and not musicxml.is_musicxml(rp0):
                print(f"  {ri}. {rp0.stem}：XML 非乐谱格式，跳过", file=sys.stderr)
                continue
            ctx_r = make_ctx(getattr(font, 'font_mix', None))
            bx, by, bw, bh = boxes[0]
            try:
                score = musicxml.parse_musicxml(rp0)
                score_pages, truncated = musicxml.draw_score_pages(ctx_r, score, bx, by, bw, bh,
                                                                    args.pages_per_report)
            except Exception as exc:
                print(f"乐谱排版失败 {rp0.name}：{exc}（跳过）", file=sys.stderr)
                continue
            if not score_pages:
                print(f"{rp0.name} 没有可写的谱表（跳过）", file=sys.stderr)
                continue
            if not copy_mode:
                score_pages = [
                    fill_sheet(tpl, make_ctx(getattr(font, 'font_mix', None)), build_fields(pi),
                               jitter=args.jitter, page_no=pi) + page
                    for pi, page in enumerate(score_pages, 1)
                ]
            for pi, page in enumerate(score_pages, 1):
                batch_pages.append(page)
                page_labels.append(f"{ri}/{len(reports)} {rp0.stem[:18]} 第{pi}页")
                page_meta.append((ri, pi))
            rendered.append((_idx_of[ri - 1], rp0, score_pages, tpl.paper_w, tpl.paper_h))
            if truncated:
                truncated_files.add(_idx_of[ri - 1])
            extra = " ⚠内容超页已截断" if truncated else ""
            print(f"  {ri}. {rp0.stem} → {len(score_pages)} 页（乐谱），笔画 {len(ctx_r.strokes)}{extra}")
            continue

        if rp0.suffix.lower() == ".xmind":
            # 思维导图：树结构直绘进正文区（单页）
            import mindmap
            tree = mindmap.parse_xmind(rp0)
            ctx_r = make_ctx(getattr(font, 'font_mix', None))
            bx, by, bw, bh = boxes[0]
            hd = [] if copy_mode else fill_sheet(tpl, ctx_r, build_fields(1), jitter=args.jitter, page_no=1)
            mindmap.draw_tree(ctx_r, tree, bx, by, bw, bh)
            page = hd + list(ctx_r.strokes)
            rendered.append((_idx_of[ri - 1], rp0, [page], tpl.paper_w, tpl.paper_h))
            batch_pages.append(page)
            page_labels.append(f"{ri}/{len(reports)} {rp0.stem[:18]} 第1页")
            page_meta.append((ri, 1))
            print(f"  {ri}. {rp0.stem} → 1 页（思维导图），笔画 {len(page)}")
            continue

        def render(ctx_r: Ctx):
            # 每页各自的栏位笔画：写入页规则分发（pages/enabled）+ 公式逐页求值
            heads = ({pn: [] for pn in range(1, args.pages_per_report + 1)} if copy_mode else
                     {pn: fill_sheet(tpl, ctx_r, build_fields(pn), jitter=args.jitter, page_no=pn)
                      for pn in range(1, args.pages_per_report + 1)})
            if fixed:
                return heads, layout_fixed(rp, ctx_r, boxes[0], args.pages_per_report)
            r = layout_docx(doc, font, ctx_r, potrace_exe=None,
                            max_pages=args.pages_per_report, boxes=boxes,
                            skip_first_para=not copy_mode and title_in_header(doc, tpl, used_fields),
                            with_headers=copy_mode or td.get("with_headers", True),
                            default_pt=float(td.get("body_pt", 11.0)))
            return heads, r

        ctx_r = make_ctx(getattr(font, 'font_mix', None))
        try:
            heads, res = render(ctx_r)
        except Exception as e:
            print(f"排版失败 {rp0.name}：{e}（跳过，继续下一份）", file=sys.stderr)
            continue
        _ms = getattr(ctx_r, "_mix_stats", None)
        if _ms:
            _names = {id(f): getattr(f, "_kenjoy_name", "?") for f, _w in (getattr(font, "font_mix", None) or [])}
            _parts = [f"{_names.get(k, '?')} {v} 字" for k, v in _ms.items() if isinstance(k, int)]
            if _parts:
                print(f"  混排实测：{' / '.join(_parts)}")
        singles = [m for m in sorted(set(res.missing)) if len(m) == 1]
        if singles:
            from hw_fallback import HanziFallback
            fb = HanziFallback()
            fb.ensure(singles)  # 兜底字库也没有的字→骨架笔顺库（联网拉取，缓存后离线）
            ctx_r = make_ctx(getattr(font, 'font_mix', None))
            ctx_r.fallback2 = fb   # 二级兜底：保留仿手写兜底字库
            try:
                heads, res = render(ctx_r)
            except Exception:
                pass   # 重渲失败保底：沿用首次结果

        _fbs = getattr(ctx_r, "_fb_stats", None)
        if _fbs:
            _fbn = {}
            for _f in (getattr(ctx_r, "fallback", None), getattr(ctx_r, "fallback2", None)):
                if _f is not None:
                    _fbn[id(_f)] = getattr(_f, "_kenjoy_name", "") or "骨架兜底"
            print("  兜底补字：" + " / ".join(
                f"{_fbn.get(k, '?')} {v} 字" for k, v in _fbs.items()))

        missing = sorted({ch for ch in res.missing if len(ch) == 1})
        details[idx]["missing"] = missing
        details[idx]["image_blanks"] = sum(m.startswith("[") for m in res.missing)
        if missing:
            print(f"  {rp0.name} 缺字：{''.join(missing)}", file=sys.stderr)
            if fixed or ctx_r.word_fidelity:
                incomplete.add(idx)
        pages = list(res.pages)
        if not pages:
            pages = [[]]
        for pi in range(len(pages)):
            pages[pi] = (heads.get(pi + 1) or []) + pages[pi]
        rendered.append((_idx_of[ri - 1], rp0, pages, tpl.paper_w, tpl.paper_h))
        for pi, p in enumerate(pages):
            batch_pages.append(p)
            page_labels.append(f"{ri}/{len(reports)} {rp0.stem[:18]} 第{pi + 1}页")
            page_meta.append((ri, pi + 1))
        if res.truncated:
            truncated_files.add(_idx_of[ri - 1])
        extra = " ⚠内容超页已截断" if res.truncated else ""
        imgs = len([m for m in res.missing if m.startswith("[")])
        blanks = f"，图片留白 {imgs} 处" if imgs else ""
        print(f"  {ri}. {rp0.stem} → {len(pages)} 页，笔画 {sum(len(p) for p in pages)}"
              f"{blanks}{extra}")

    # 逐页预览图 + manifest（在裁剪前，基于完整页列表）
    pages_dir = outdir / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)
    manifest_files = []
    for ri2, rp0, rpages, paper_w, paper_h in rendered:
        for pi2, strokes in enumerate(rpages, 1):
            render_one_page(strokes, paper_w, paper_h,
                            pages_dir / f"f{ri2}p{pi2}.png")
        # 页数变少时清掉该文件多出来的旧页图（否则预览可能翻到已不存在的内容）
        for stale in pages_dir.glob(f"f{ri2}p*.png"):
            try:
                if int(stale.stem.split("p")[1]) > len(rpages):
                    stale.unlink()
            except (ValueError, IndexError, OSError):
                pass
        # 每页笔画进度→y 采样（0..100% 十等分）：预览高亮按真实笔画位置映射
        ymarks = []
        for strokes in rpages:
            n = len(strokes)
            marks = []
            for k in range(11):
                idx = min(n - 1, int(k * n / 10)) if n else 0
                if n:
                    ys = [p[1] for p in strokes[idx].points]
                    marks.append(round(sum(ys) / max(len(ys), 1), 2))
                else:
                    marks.append(0.0)
            ymarks.append(marks)
        # 每页机器耗时估算（不含换纸）：运动模型与 gcode 一致
        try:
            est_cfg = GCodeConfig(
                feed=float(machine.get("feed", 4800.0)), travel=float(machine.get("travel", 5000.0)),
                z_on=float(machine.get("z_on", 10.0)), z_off=float(machine.get("z_off", 0.0)),
                machine_w=float(paper_w), machine_h=float(paper_h), origin=(0.0, 0.0),
                park_x=float(machine.get("park_x", 180.0)), park_y=float(machine.get("park_y", -3.0)),
                tilt_x=float(machine.get("tilt_x", 0.0)), tilt_y=float(machine.get("tilt_y", 0.0)),
                z_mesh=machine.get("z_mesh"),
                dot_x=float(machine.get("dot_x", 20.0)), dot_y=float(machine.get("dot_y", 0.0)))
            secs = [round(s) for s in estimate_pages_seconds(rpages, est_cfg)]
        except Exception:
            secs = []
        manifest_files.append({"idx": ri2, "name": rp0.stem, "source": str(rp0),
                               "page_count": len(rpages), "ymarks": ymarks,
                               "seconds": secs, **details[ri2],
                               "truncated": ri2 in truncated_files})
        if secs:
            print(f"  预计耗时 {rp0.stem}：" + " / ".join(f"{s // 60} 分 {s % 60:02d} 秒" for s in secs)
                  + f"（合计 {sum(secs) // 60} 分 {sum(secs) % 60:02d} 秒，不含换纸）")
    from datetime import datetime, timezone
    manifest_path = pages_dir / "manifest.json"
    previous_files = []
    if args.merge_manifest:
        try:
            previous_files = json.loads(manifest_path.read_text(encoding="utf-8")).get("files", [])
        except (OSError, ValueError, AttributeError):
            pass
    # Each page filename is indexed by the queue position. Distinct source
    # files can share a stem; a stale entry cannot own a regenerated index.
    updated_indices = set(_idx_of)
    new_sources = {item["source"] for item in manifest_files}
    unchanged = [item for item in previous_files if item["idx"] not in updated_indices
                 and item.get("source") not in new_sources]
    merged_files = sorted([*unchanged, *manifest_files], key=lambda item: item["idx"])
    rendered_indices = {m["idx"] for m in manifest_files}
    kc.atomic_write_json(manifest_path, {
        "generated": datetime.now(timezone.utc).isoformat(), "files": merged_files,
        "failed": [path.name for i, path in zip(_idx_of, reports)
                   if i not in rendered_indices],
    })
    print(f"逐页预览：{pages_dir}（{len(manifest_files)} 份）")

    total = len(batch_pages)
    print(f"\n合计 {total} 页。")
    if not total:
        print("没有生成任何页面。", file=sys.stderr)
        return 1

    # 未裁剪快照：断点回填的页内进度%必须按整页绝对口径（裁剪后再算只剩相对余量）
    full_pages = list(batch_pages)
    full_labels = list(page_labels)
    full_meta = list(page_meta)

    # 手动定位起点：第 N 份文件 / 文件内第 M 页 / 进度 P%
    if args.from_report or args.report_page or args.progress is not None:
        r_no = args.from_report or 1
        p_no = args.report_page or 1
        idx = [i for i, (rr, pp) in enumerate(page_meta) if rr == r_no and pp == p_no]
        if not idx:
            print(f"定位无效：第 {r_no} 份文件没有第 {p_no} 页（可用：{page_meta[:8]}…）", file=sys.stderr)
            return 1
        pi = idx[0]
        if args.skip_strokes:
            si = max(args.skip_strokes, 0)
        elif args.progress is not None:
            prog = min(max(args.progress, 0.0), 100.0)
            si = int(len(batch_pages[pi]) * prog / 100.0)
        else:
            si = 0
        print(f"手动起点：{page_labels[pi]}，进度 {args.progress if args.progress is not None else 0}%"
              f"（页内跳过 {si}/{len(batch_pages[pi])} 笔）")
        batch_pages = batch_pages[pi:]
        if si:
            batch_pages[0] = batch_pages[0][si:]
        page_labels = page_labels[pi:]
        page_meta = page_meta[pi:]
        total = len(batch_pages)

    # 断点续写：按保存的机器坐标定位最近笔画，跳过其前全部内容
    if args.resume:
        import json as _json
        st_path = Path.home() / ".KenjoyDraw" / "mimo-outbox" / "GRBL_STOP_STATE.json"
        if not st_path.exists():
            print("无断点状态文件，无法续写。", file=sys.stderr)
            return 1
        st = _json.loads(st_path.read_text(encoding="utf-8"))
        mpos = st.get("mpos")
        if not mpos:
            print("断点无位置信息，无法续写。", file=sys.stderr)
            return 1
        tx, ty = float(mpos[0]) - off_x, float(mpos[1]) - off_y  # 机器→内容坐标
        pi, si, dist = locate_stroke(batch_pages, tx, ty)
        print(f"断点定位：机器({mpos[0]:.1f},{mpos[1]:.1f}) → 第 {pi + 1} 页第 {si + 1} 笔"
              f"（匹配距离 {dist:.2f}mm，中断原因: {st.get('reason')}）")
        print(f">>> 请把【{page_labels[pi]}】这张纸按原位置放回机器")
        batch_pages = batch_pages[pi:]
        batch_pages[0] = batch_pages[0][si:]
        page_labels = page_labels[pi:]
        page_meta = page_meta[pi:]
        total = len(batch_pages)  # 裁剪后重算（否则 final 判断错、换纸标签越界）
    # 机器参数取自本次机器预设，不受队尾文件的版式模板影响。
    td = machine
    # 定位标记：原地轻点一下（0.2mm 戳点），不画线防震颤；驻留出墨（轻点太短会写不出）
    dot_x = float(td.get("dot_x", 20.0))
    dot_y = float(td.get("dot_y", 0.0))
    origin_mark = [Stroke([(dot_x, dot_y), (dot_x + 0.2, dot_y)], dwell_ms=300.0)]
    pass  # 定位校验闸默认关闭（模板 verify_dot 开启才画，避免起点跑去左上角干涉区）
    png = outdir / "preview.png"
    render_pages(batch_pages, max(item[3] for item in rendered), max(item[4] for item in rendered), png)
    print(f"预览：{png}")

    feed = args.feed if args.feed is not None else float(td.get("feed", 4800.0))
    z_on = args.z_on if args.z_on is not None else float(td.get("z_on", 10.0))
    z_off = args.z_off if args.z_off is not None else float(td.get("z_off", 0.0))
    travel = float(td.get("travel", 5000.0))
    tilt_x = args.tilt_x if args.tilt_x is not None else float(td.get("tilt_x", 0.0))
    tilt_y = args.tilt_y if args.tilt_y is not None else float(td.get("tilt_y", 0.0))
    print(f"抬笔行程：{z_on - z_off:.1f}mm（落笔Z {z_on} / 抬笔Z {z_off}） | 速度：画线 {feed:.0f} / 空程 {travel:.0f} mm/min")
    if tilt_x or tilt_y:
        print(f"立体补偿：右缘 {tilt_x:+.2f} / 下缘 {tilt_y:+.2f} mm（+ 加深，左上为基准）")
    if td.get("z_mesh"):
        lo, hi = compensation_range(tilt_x, tilt_y, td["z_mesh"])
        print(f"纸面等高线：总修正 {lo:+.2f} 至 {hi:+.2f} mm，书写 Z {z_on+lo:.2f} 至 {z_on+hi:.2f} mm")
    if args.preview_fast:
        print('（预览快速模式：跳过 G-code 生成）')
        return 0
    if incomplete:
        print("排版存在缺字，请配置兜底字库并重新预览。未生成机器指令。", file=sys.stderr)
        return 2
    if truncated_files or len(rendered) != len(reports):
        print("有文件排版失败或被截断，请检查预览并调整页数或内容。未生成本次机器指令。", file=sys.stderr)
        return 2
    configs = {}
    for idx, _, _, width, height in rendered:
        configs[idx] = GCodeConfig(
            feed=feed, travel=travel, z_on=z_on, z_off=z_off,
            machine_w=width, machine_h=height, origin=(off_x, off_y),
            park_x=pk_x, park_y=pk_y, tilt_x=tilt_x, tilt_y=tilt_y,
            z_mesh=td.get("z_mesh"), dot_x=dot_x, dot_y=dot_y,
        )

    page_configs = [configs[_idx_of[ri - 1]] for ri, _ in page_meta]
    gcfg = page_configs[0]
    if off_x or off_y:
        print(f"偏移补偿：X{off_x:+.1f} Y{off_y:+.1f} mm（{'模板' if args.offset_x is None and args.offset_y is None else '命令行'}）")

    # 组装：定位点校验（可关）；页间换纸标记带报告标签
    all_lines: list[str] = []
    verify = args.verify_dot if args.verify_dot is not None else bool(td.get("verify_dot", False))
    if not args.resume and verify:
        # 画定位点并暂停：确认点落在纸角才写正文
        verify = [l for l in strokes_to_gcode(origin_mark, gcfg, final=False) if l != "; @swap-page"]
        verify.append("; @pause 定位校验：轻点应落在纸角。可微调纸张对准；对准→回车继续，偏了→输入 s 停止并报告偏差")
        all_lines.extend(verify)
    for i, page in enumerate(batch_pages):
        final = i == total - 1
        all_lines.extend(strokes_to_gcode(page, page_configs[i], final=final))
        if not final:
            all_lines.append(f"; @swap-page 换纸 → {page_labels[i + 1]}")

    gc = outdir / "out.gcode"
    gc.write_text("\n".join(all_lines), encoding="utf-8")
    print(f"G-code：{gc}（{len(all_lines)} 行，{total} 张纸）")

    if args.dry_run:
        print("dry-run：未发送。")
        return 0

    if args.auto_confirm:
        print("自动确认：直接开始（请确认纸张已按试写位置放好）")
    else:
        input("确认【第一张表纸按试写时的位置放好！】按回车开始誊抄…")

    import grbl
    # 定位沿用试写标定：坐标系=机器零点（不做推笔架定原点）
    rc = grbl.stream(args.port, all_lines, dry_run=False, park=(pk_x, pk_y),
                     prelude=["G21", "G90"], z_off=safe_lift_z(gcfg))
    print("誊抄结束，返回:", rc)
    if rc != 0:
        enrich_stop_state(full_pages, full_labels, full_meta, off_x, off_y)
    return rc


if __name__ == "__main__":
    import traceback

    _PORT = "COM5"
    _CTRL_HANDLER = None  # 必须保持引用，否则 ctypes 回调被 GC 后钩子失效

    def _release_motors():
        """任何退出路径都释放电机（$1=255 持久，不释放会锁死发热）。"""
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parent / "headless"))
            import grbl as _g
            if _g.release_motors():
                print(">> 电机已释放（$1=25 + $SLP 断电）")
        except Exception:
            pass

    def _install_close_hook():
        """拦截窗口关闭/注销/关机事件，抢先松开电机。"""
        global _CTRL_HANDLER
        try:
            import ctypes
            from ctypes import wintypes
            HandlerRoutine = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

            def handler(ctrl):
                _release_motors()
                return False  # 继续默认的进程终止

            _CTRL_HANDLER = HandlerRoutine(handler)  # 模块级引用防 GC
            ctypes.windll.kernel32.SetConsoleCtrlHandler(_CTRL_HANDLER, True)
        except Exception:
            pass

    class Tee:
        """输出同时进控制台和日志文件（窗口关闭后可查）。"""

        def __init__(self, f):
            self.f = f

        def write(self, s):
            try:
                self.f.write(s)
                self.f.flush()
            except Exception:
                pass
            if sys.__stdout__ is not None:
                sys.__stdout__.write(s)

        def flush(self):
            try:
                self.f.flush()
            except Exception:
                pass

    log_path = Path.home() / ".KenjoyDraw" / "mimo-outbox" / "transcribe.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logf = open(log_path, "a", encoding="utf-8")
    logf.write(f"\n===== 启动 {__import__('datetime').datetime.now()} =====\n")
    sys.stdout = Tee(logf)
    sys.stderr = Tee(logf)
    offline = "--dry-run" in sys.argv or "--preview-fast" in sys.argv
    if not offline:
        _install_close_hook()
    try:
        rc = main()
    except Exception:
        traceback.print_exc()
        rc = 9
        print("发生异常，日志:", log_path)
        if not offline:
            _release_motors()
    print("日志:", log_path)
    if rc != 0 and not offline and not any("auto" in a for a in sys.argv):
        try:
            input("程序异常结束（返回码 %s），窗口保持打开供查看，按回车关闭…" % rc)
        except Exception:
            pass
    sys.exit(rc)

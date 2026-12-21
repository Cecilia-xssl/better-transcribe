"""纸张预设只包含版式。当前预设保留在设计顶层，旧工具也可以读取。"""

from __future__ import annotations

import math

from handwriting import handwriting_for

REPORT = "实验报告纸"
A4 = "A4 纸"
FIELDS = ("paper_w", "paper_h", "body", "slots", "bg_image", "skip",
          "body_pt", "char_spacing_mm", "punctuation_spacing_mm",
          "flush_numbered", "with_headers", "layout_mode", "default_queue_template", "handwriting")


def paper_fields(design: dict) -> dict:
    return {key: design[key] for key in FIELDS if key in design}


def with_presets(design: dict) -> dict:
    """读取旧设计时只在内存补足选项，直到用户保存才写回。"""
    if design.get("paper_profile") and "paper_profiles" in design:
        return design
    a4 = dict(paper_w=210, paper_h=297, body=dict(x=20, y=12, w=170, h=270),
              slots={}, bg_image="", skip=[], body_pt=11, char_spacing_mm=0.35,
              punctuation_spacing_mm=0.1, flush_numbered=False, with_headers=True,
              layout_mode="fixed", default_queue_template="默认")
    report = dict(a4, paper_w=190, paper_h=263, body=dict(x=25, y=32, w=150, h=200),
                  char_spacing_mm=0.55, punctuation_spacing_mm=0.35, flush_numbered=True,
                  with_headers=False, layout_mode="report")
    presets = {REPORT: report, A4: a4}
    # 已有的 A4、自制表单仍可原样选回，避免把它当作实验纸或覆盖它的栏位。
    name = REPORT if (design.get("paper_w"), design.get("paper_h")) == (190, 263) else "原有设计"
    name = design.get("paper_profile") or name
    presets.pop(name, None)
    return {"layout_mode": "report", "default_queue_template": "",
            **design, "paper_profile": name, "paper_profiles": presets}


def writing_box(design: dict, copy_mode: bool) -> tuple[float, float, float, float]:
    width, height = float(design["paper_w"]), float(design["paper_h"])
    if copy_mode and not design.get("paper_profile") and not design.get("layout_mode"):
        return (5., 5., width - 10., height - 10.)
    body = design["body"]
    x, y, w, h = (float(body[k]) for k in ("x", "y", "w", "h"))
    if (not all(math.isfinite(v) for v in (x, y, w, h, width, height))
            or min(x, y) < 0 or min(w, h) <= 0
            or x + w > width + 1e-6 or y + h > height + 1e-6):
        raise ValueError("正文区超出纸张，请检查起笔位置和正文宽高")
    return x, y, w, h


def check_presets(design: dict) -> None:
    if not design.get("paper_profile") and not design.get("layout_mode"):
        return
    profiles = design.get("paper_profiles", {})
    name = design.get("paper_profile", "当前纸张")
    if not isinstance(profiles, dict) or name in profiles:
        raise ValueError("纸张预设名称重复或格式不正确")
    for label, data in [(name, design), *profiles.items()]:
        if not isinstance(data, dict) or not isinstance(label, str) or not label.strip():
            raise ValueError("纸张预设格式不正确")
        if data.get("layout_mode", "report") not in ("fixed", "flow", "report"):
            raise ValueError(f"「{label}」排版模式无效")
        if data is not design and data.keys() - set(FIELDS):
            raise ValueError(f"「{label}」只能包含纸张和排版设置")
        try:
            handwriting_for(data)
            writing_box(data, False)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"「{label}」{exc}") from exc


def queue_template(item: dict, design: dict) -> str:
    """跟随纸张的文件在全量、增量预览和正式输出时使用相同的模板。"""
    tpl = str(item.get("tpl") or "")
    if item.get("follow_paper", bool(design.get("paper_profile")) and "tpl" not in item):
        return str(design.get("default_queue_template") or "")
    return tpl

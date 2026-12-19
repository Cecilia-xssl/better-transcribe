"""musicxml.py —— MusicXML 乐谱 → 手绘五线谱笔画（写字机誊抄载体）。

支持范围
--------
- 识别：`.musicxml` / `.xml` 文件路径、`.mxl`（zip，读 META-INF/container.xml 根文件
  或退回第一个 .xml）、以及 XML 字节/文本；根元素 `score-partwise` / `score-timewise`。
- 解析：work-title / movement-title → title；part-list 名称；part/measure；
  attributes（divisions/key fifths/time/clef）；note（pitch/rest、type、duration、
  stem、dot、chord、beam、tie/tied、lyric、voice）；小节 barline（终止线样式）。
- 绘制：五线谱（通线一笔画到底）、G/F/C 谱号手绘折线、升降调号、拍号（写字字库数字）、
  斜椭圆符头 + 符干 + 符杠/符尾 + 附点、简化休止符、小节线/终止线、多声部符干方向、
  歌词（ctx.font）、tie/slur 单段弧。按 w 排小节，放不下换行（新谱表系统）；
  总高超 h 仍画（不截断，分页由调用方处理）。

已知局限
--------
- 只渲染每 part 的第一谱表（staff>1 / staves>1 记 missing）。
- grace / cue / 多谱表 bracket / tremolo / ornaments / articulations /
  backup/forward 精确时轴 / tuplet / figured-bass 等跳过并记 ctx.missing。
- score-timewise 会转成同一中性结构；跨 part 对齐按小节序号（缺小节留空）。
- 符杠只处理 beam 元素标记的八分及以上；不解析 beam 的 hook 级数细节（按 level 画横杠）。
- 手绘风为确定性折线（无随机抖动）；谱号/休止符为可辨识近似，非制谱级字形。

坐标约定与 layout 一致：mm，原点=框左上 (x,y)，y 向下。文字走写字字库
（模块内惰性导入 layout.draw_char / char_advance_mm / Stroke，避免循环依赖）。
纯 stdlib：xml.etree.ElementTree + zipfile + math。
"""

from __future__ import annotations

import io
import math
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

# ---------------------------------------------------------------- 布局常数（mm）

_D = 1.8              # 谱表线距（staff space）
_STAFF_H = 4.0 * _D   # 五线全高
_ABOVE = 3.2 * _D     # 谱面上方预留（谱号顶端/符干上/符杠）
_BELOW = 3.0 * _D     # 谱面下方预留（符干下/符杠）
_LYRIC_H = 3.6        # 有歌词时额外下方预留
_PART_GAP = 2.2 * _D  # 同系统多谱表间距
_SYS_GAP = 2.6 * _D   # 系统（谱表行）间距
_TITLE_H = 8.0        # 标题占高

_STEM_LEN = 3.2 * _D      # 符干长
_BEAM_TH = 0.35 * _D      # 符杠厚度（画窄矩形）
_NOTE_HW = 0.62 * _D      # 符头半宽
_NOTE_HH = 0.46 * _D      # 符头半高（未倾斜）
_NOTE_TILT = -0.35        # 符头倾斜（rad，约 -20°）

_CLEF_W = 5.0
_ACC_W = 2.2          # 每个升降号占宽
_TIME_W = 5.0
_MEAS_MIN = 14.0
_MEAS_PAD_L = 1.6
_MEAS_PAD_R = 2.8

_NOTE_ADV = {
    "whole": 7.6,
    "half": 6.2,
    "quarter": 5.4,
    "eighth": 4.6,
    "16th": 4.4,
    "32nd": 4.4,
}

# 音名 → 八度内步号（C=0 … B=6）
_STEP_IDX = {"C": 0, "D": 1, "E": 2, "F": 3, "G": 4, "A": 5, "B": 6}

# 调号升降位置（谱表位置 pos：0=第一线(下) … 8=第五线(上)；9=上加一间）
# 顺序：升 F C G D A E B；降 B E A D G C F
_SHARP_POS = {
    "G": [8, 5, 9, 6, 3, 7, 4],   # 高音谱号：F5 C5 G5 D5 A4 E5 B4
    "F": [6, 3, 7, 4, 1, 5, 2],   # 低音谱号：F3 C3 G3 D3 A2 E3 B2
    "C": [8, 5, 9, 6, 3, 7, 4],
}
_FLAT_POS = {
    "G": [4, 7, 3, 6, 2, 5, 1],   # 高音：B4 E5 A4 D5 G4 C5 F4
    "F": [2, 5, 1, 4, 0, 3, -1],  # 低音：B2 E3 A2 D3 G2 C3 F2
    "C": [4, 7, 3, 6, 2, 5, 1],
}

# 各谱号参考音：音名绝对步号、谱表位置
_CLEF_REF = {
    # G 谱号：G4 在第二线（自下数，pos=2）
    "G": (4 * 7 + 4, 2),
    # F 谱号：F3 在第四线（自下数，pos=6）—— 低音谱号中心音
    "F": (3 * 7 + 3, 6),
    # C 谱号：C4 在第三线（pos=4）
    "C": (4 * 7 + 0, 4),
}


# ---------------------------------------------------------------- XML 基础

def _local(tag) -> str:
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    if ":" in tag:
        return tag.rsplit(":", 1)[1]
    return tag


def _kids(el, name: str) -> list:
    if el is None:
        return []
    return [c for c in el if _local(c.tag) == name]


def _kid(el, name: str):
    if el is None:
        return None
    for c in el:
        if _local(c.tag) == name:
            return c
    return None


def _desc(el, name: str):
    if el is None:
        return None
    for d in el.iter():
        if _local(d.tag) == name:
            return d
    return None


def _descs(el, name: str) -> list:
    if el is None:
        return []
    return [d for d in el.iter() if _local(d.tag) == name]


def _txt(el, name: str, default: str = "") -> str:
    c = _kid(el, name)
    if c is None or c.text is None:
        return default
    return c.text.strip()


def _int(el, name: str, default: int = 0) -> int:
    s = _txt(el, name)
    if not s:
        return default
    try:
        return int(float(s))
    except ValueError:
        return default


def _float(el, name: str, default: float = 0.0) -> float:
    s = _txt(el, name)
    if not s:
        return default
    try:
        return float(s)
    except ValueError:
        return default


# ---------------------------------------------------------------- 识别

def _looks_like_xml_bytes(b: bytes) -> bool:
    if not b:
        return False
    head = b.lstrip()[:200]
    return head.startswith(b"<") or head.startswith(b"\xef\xbb\xbf<")


def _load_raw(src) -> bytes | None:
    """把 Path/str 路径或字节/文本 XML 装入 bytes。路径不存在返回 None。"""
    if isinstance(src, (bytes, bytearray)):
        return bytes(src)
    if isinstance(src, Path):
        try:
            return src.read_bytes()
        except OSError:
            return None
    if isinstance(src, str):
        s = src.strip()
        # 看起来像 XML 文本
        if s.startswith("<") or s.startswith("\ufeff<"):
            return s.encode("utf-8")
        p = Path(src)
        try:
            if p.is_file():
                return p.read_bytes()
        except OSError:
            return None
        return None
    return None


def _is_mxl_bytes(b: bytes) -> bool:
    return len(b) >= 4 and b[:2] == b"PK"


def _mxl_rootfile_name(names: list[str]) -> str | None:
    """从 zip 条目名里挑根文件：META-INF/container.xml 指定优先。"""
    by_base = {}
    for n in names:
        by_base.setdefault(n.rsplit("/", 1)[-1].lower(), n)
    # container.xml
    cpath = None
    for key in ("container.xml",):
        if key in by_base:
            cpath = by_base[key]
    if cpath:
        try:
            # 读 container 需要 zip 外层；这里只返回候选，真正读取在 _mxl_xml
            pass
        except Exception:
            pass
    # 兜底：第一个 .musicxml / .xml（排除 META-INF）
    for n in names:
        ln = n.lower()
        if ln.startswith("meta-inf/"):
            continue
        if ln.endswith(".musicxml") or ln.endswith(".xml"):
            return n
    return None


def _mxl_xml(data: bytes) -> ET.Element | None:
    """.mxl（zip）→ 根 XML 元素。container.xml 优先，否则第一个 .xml。"""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except Exception:
        return None
    with zf:
        names = zf.namelist()
        root_path = None
        # META-INF/container.xml → rootfile full-path
        for n in names:
            if n.replace("\\", "/").lower() == "meta-inf/container.xml":
                try:
                    cont = ET.fromstring(zf.read(n))
                except Exception:
                    cont = None
                if cont is not None:
                    rf = _desc(cont, "rootfile")
                    if rf is not None:
                        fp = rf.get("full-path") or rf.get("fullPath")
                        if fp:
                            root_path = fp
                            break
        if root_path is None:
            root_path = _mxl_rootfile_name(names)
        if root_path is None:
            return None
        # zip 路径可能大小写/分隔符差异
        target = None
        rn = root_path.replace("\\", "/").lstrip("/")
        for n in names:
            if n.replace("\\", "/") == rn or n.replace("\\", "/").endswith("/" + rn):
                target = n
                break
            if n.replace("\\", "/").rsplit("/", 1)[-1] == rn.rsplit("/", 1)[-1]:
                target = n
                break
        if target is None:
            return None
        try:
            return ET.fromstring(zf.read(target))
        except Exception:
            return None


def is_musicxml(data) -> bool:
    """识别 MusicXML（<score-partwise>/<score-timewise> 根元素；.mxl zip 含
    META-INF/container.xml 或 .musicxml/.xml 根文件）。未知/坏输入返回 False。"""
    raw = _load_raw(data)
    if raw is None:
        # 字符串路径且不存在时再试一次：以扩展名宽松判定
        if isinstance(data, str):
            low = data.lower()
            return low.endswith(".musicxml") or low.endswith(".mxl")
        return False
    if _is_mxl_bytes(raw):
        # zip：有 container.xml 或 musicxml/xml 即认
        try:
            zf = zipfile.ZipFile(io.BytesIO(raw))
        except Exception:
            return False
        with zf:
            names = [n.replace("\\", "/").lower() for n in zf.namelist()]
            if any(n == "meta-inf/container.xml" for n in names):
                return True
            if any(n.endswith(".musicxml") or n.endswith(".xml") for n in names):
                # 进一步确认根元素
                root = _mxl_xml(raw)
                return root is not None and _local(root.tag) in (
                    "score-partwise", "score-timewise")
        return False
    if not _looks_like_xml_bytes(raw):
        return False
    try:
        root = ET.fromstring(raw)
    except Exception:
        return False
    return _local(root.tag) in ("score-partwise", "score-timewise")


# ---------------------------------------------------------------- 解析

def parse_musicxml(src) -> dict:
    """解析为中性结构：

    {"parts": [{"name": str, "measures": [{"number": str,
        "attrs": {"divisions": int, "fifths": int, "beats": int, "beat_type": int,
                  "clef": (sign, line)},
        "notes": [{"rest": bool, "steps": str, "octave": int, "alter": int,
                   "type": "whole|half|quarter|eighth|16th|32nd", "dur": float,
                   "stem": "up|down", "beam": [..], "tied": bool, "dot": int,
                   "chord": bool, "lyric": str, "voice": int}]}]}],
     "title": str}

    .mxl=zip：读 META-INF/container.xml 找根文件，或直接取 zip 里第一个 .xml。
    坏输入抛 ValueError。"""
    raw = _load_raw(src)
    if raw is None:
        raise ValueError("musicxml: 无法读取数据源（路径不存在或类型不支持）")
    if not raw:
        raise ValueError("musicxml: 空数据")

    if _is_mxl_bytes(raw):
        root = _mxl_xml(raw)
        if root is None:
            raise ValueError("musicxml: .mxl 内未找到可解析的 MusicXML 根文件")
    else:
        if not _looks_like_xml_bytes(raw):
            raise ValueError("musicxml: 数据不是 XML/MusicXML")
        try:
            root = ET.fromstring(raw)
        except Exception as e:
            raise ValueError(f"musicxml: XML 解析失败: {e}") from e

    tag = _local(root.tag)
    if tag == "score-partwise":
        score = _parse_partwise(root)
    elif tag == "score-timewise":
        score = _parse_timewise(root)
    else:
        raise ValueError(f"musicxml: 根元素不是 score-partwise/score-timewise: {tag}")
    return score


def _default_attrs() -> dict:
    return {"divisions": 1, "fifths": 0, "beats": 4, "beat_type": 4,
            "clef": ("G", 2)}


def _parse_clef(clef_el) -> tuple[str, int] | None:
    if clef_el is None:
        return None
    sign = _txt(clef_el, "sign") or "G"
    line = _int(clef_el, "line", 2)
    return (sign, line)


def _merge_attrs(carry: dict, attrs_el) -> dict:
    """把 attributes 合并进 carry（就地拷贝返回新 dict）。"""
    out = dict(carry)
    if attrs_el is None:
        return out
    if _kid(attrs_el, "divisions") is not None:
        out["divisions"] = _int(attrs_el, "divisions", out.get("divisions", 1)) or 1
    key = _kid(attrs_el, "key")
    if key is not None and _kid(key, "fifths") is not None:
        out["fifths"] = _int(key, "fifths", 0)
    time_el = _kid(attrs_el, "time")
    if time_el is not None:
        if _kid(time_el, "beats") is not None:
            out["beats"] = _int(time_el, "beats", 4) or 4
        if _kid(time_el, "beat-type") is not None:
            out["beat_type"] = _int(time_el, "beat-type", 4) or 4
    clef_el = _kid(attrs_el, "clef")
    # 多谱表：只取 number=1 或第一个
    if clef_el is None:
        for c in _kids(attrs_el, "clef"):
            if c.get("number", "1") in ("1", "0", ""):
                clef_el = c
                break
        if clef_el is None:
            clef_el = _kids(attrs_el, "clef")[0] if _kids(attrs_el, "clef") else None
    parsed = _parse_clef(clef_el)
    if parsed:
        out["clef"] = parsed
    return out


def _parse_note(note_el, missing: list[str] | None = None) -> dict:
    """note 元素 → 中性 note dict。"""
    def miss(tag):
        if missing is not None:
            missing.append(tag)

    # 跳过但记录
    for skip in ("grace", "cue", "tie", "instrument", "notations",
                 "play", "listen", "figured-bass", "level"):
        if _kid(note_el, skip) is not None and skip in ("grace", "cue"):
            miss(skip)

    # staff>1 记 missing
    staff = _int(note_el, "staff", 1) or 1
    if staff > 1:
        miss(f"staff:{staff}")

    rest = _kid(note_el, "rest") is not None
    steps = ""
    octave = 0
    alter = 0
    pitch = _kid(note_el, "pitch")
    if pitch is not None:
        steps = (_txt(pitch, "step") or "C").upper()[:1]
        octave = _int(pitch, "octave", 4)
        alter = _int(pitch, "alter", 0)
    elif not rest:
        # 无 pitch 非 rest：记 missing
        miss("note-no-pitch")
        rest = True

    ntype = _txt(note_el, "type") or ""
    if ntype not in _NOTE_ADV:
        if ntype:
            miss(f"type:{ntype}")
        # duration 推断 type
        ntype = _type_from_dur(_float(note_el, "duration", 0.0),
                               _int(note_el, "divisions", 0)) or "quarter"

    dur = _float(note_el, "duration", 0.0)
    stem = (_txt(note_el, "stem") or "").lower()
    if stem not in ("up", "down"):
        stem = ""
    beams = []
    for b in _kids(note_el, "beam"):
        t = (b.text or "").strip().lower()
        if t:
            beams.append(t)
    tied = False
    for t in _kids(note_el, "tie"):
        if (t.get("type") or "").lower() == "start":
            tied = True
    notations = _kid(note_el, "notations")
    if notations is not None:
        for t in _kids(notations, "tied"):
            if (t.get("type") or "").lower() == "start":
                tied = True
        for s in _kids(notations, "slur"):
            if (s.get("type") or "").lower() == "start":
                tied = True
        # 未知 notations 子元素
        for c in notations:
            ln = _local(c.tag)
            if ln not in ("tied", "slur", "dynamics", "articulations",
                          "fermata", "arpeggiate", "ornaments", "technical",
                          "glissando", "slide", "accent", "staccato"):
                if ln not in ("tuplet",):
                    pass
                if ln in ("tuplet", "other-notation", "harmonic"):
                    miss(f"notations:{ln}")

    dot = len(_kids(note_el, "dot"))
    chord = _kid(note_el, "chord") is not None
    voice = _int(note_el, "voice", 1) or 1

    lyric = ""
    for ly in _kids(note_el, "lyric"):
        # 多段歌词只取第一段
        texts = []
        for c in ly.iter():
            if _local(c.tag) == "text" and c.text:
                texts.append(c.text)
        s = "".join(texts).strip()
        if s:
            lyric = s
            break

    # 未知顶层子元素记 missing（常见结构）
    known = {
        "pitch", "rest", "duration", "tie", "voice", "type", "dot", "stem",
        "staff", "beam", "notations", "lyric", "chord", "instrument",
        "notehead", "accidental", "time-modification", "stem", "cue", "grace",
        "unpitched", "listen", "play", "footnote", "level", "print",
    }
    for c in note_el:
        ln = _local(c.tag)
        if ln not in known:
            miss(f"note:{ln}")

    return {
        "rest": bool(rest),
        "steps": steps,
        "octave": int(octave),
        "alter": int(alter),
        "type": ntype,
        "dur": float(dur),
        "stem": stem,
        "beam": beams,
        "tied": bool(tied),
        "dot": int(dot),
        "chord": bool(chord),
        "lyric": lyric,
        "voice": int(voice),
    }


def _type_from_dur(dur: float, divisions: int) -> str:
    """duration/divisions（以四分音符为 1）→ 近似 type。"""
    if divisions <= 0 or dur <= 0:
        return ""
    q = dur / float(divisions)
    # 带附点/三连等映射到最近基本型
    table = [
        (4.0, "whole"), (3.0, "half"), (2.0, "half"), (1.5, "quarter"),
        (1.0, "quarter"), (0.75, "eighth"), (0.5, "eighth"),
        (0.375, "16th"), (0.25, "16th"), (0.125, "32nd"),
    ]
    best, best_d = "quarter", 1e9
    for val, t in table:
        d = abs(q - val)
        if d < best_d:
            best, best_d = t, d
    return best


def _parse_measure(meas_el, carry: dict, missing: list[str]) -> tuple[dict, dict]:
    """单小节 → (measure dict, 新 carry)。"""
    attrs_el = _kid(meas_el, "attributes")
    new_carry = _merge_attrs(carry, attrs_el)
    # 多谱表
    if attrs_el is not None:
        staves = _int(attrs_el, "staves", 1)
        if staves > 1:
            missing.append(f"staves:{staves}")
        for c in _kids(attrs_el, "clef"):
            if (c.get("number") or "1") not in ("1", "0", ""):
                missing.append("clef:multi")

    notes = []
    for note_el in _kids(meas_el, "note"):
        notes.append(_parse_note(note_el, missing))

    # barline 终止线信息（放 measure 旁路字段，绘制用）
    bar_right = "single"
    for bl in _kids(meas_el, "barline"):
        loc = (bl.get("location") or "right").lower()
        style = _txt(bl, "bar-style") or ""
        if loc == "right":
            if style in ("light-heavy", "heavy-light", "heavy"):
                bar_right = style
            else:
                bar_right = "single"
        elif loc == "left":
            missing.append("barline:left")
        else:
            missing.append(f"barline:{loc}")

    # 其它未知子元素
    known = {"attributes", "note", "barline", "print", "sound", "direction",
             "harmony", "figured-bass", "grouping", "link", "bookmark",
             "footnote", "level"}
    for c in meas_el:
        ln = _local(c.tag)
        if ln not in known:
            missing.append(f"measure:{ln}")

    meas = {
        "number": meas_el.get("number") or "",
        "attrs": {
            "divisions": int(new_carry.get("divisions", 1)),
            "fifths": int(new_carry.get("fifths", 0)),
            "beats": int(new_carry.get("beats", 4)),
            "beat_type": int(new_carry.get("beat_type", 4)),
            "clef": tuple(new_carry.get("clef", ("G", 2))),
        },
        "notes": notes,
        "bar_right": bar_right,
    }
    return meas, new_carry


def _parse_partwise(root) -> dict:
    missing: list[str] = []
    title = ""
    work = _kid(root, "work")
    if work is not None:
        title = _txt(work, "work-title")
    if not title:
        title = _txt(root, "movement-title")
    if not title:
        # credit-words
        for cr in _kids(root, "credit"):
            cw = _desc(cr, "credit-words")
            if cw is not None and (cw.text or "").strip():
                title = (cw.text or "").strip()
                break

    part_names: dict[str, str] = {}
    plist = _kid(root, "part-list")
    if plist is not None:
        for sp in _kids(plist, "score-part"):
            pid = sp.get("id") or ""
            part_names[pid] = _txt(sp, "part-name") or pid

    parts = []
    for part_el in _kids(root, "part"):
        pid = part_el.get("id") or ""
        name = part_names.get(pid) or pid or "Part"
        carry = _default_attrs()
        measures = []
        for meas_el in _kids(part_el, "measure"):
            meas, carry = _parse_measure(meas_el, carry, missing)
            measures.append(meas)
        parts.append({"name": name, "measures": measures})

    score = {"parts": parts, "title": title}
    if missing:
        score["missing"] = missing
    return score


def _parse_timewise(root) -> dict:
    """score-timewise → 与 partwise 相同的中性结构。"""
    missing: list[str] = []
    title = ""
    work = _kid(root, "work")
    if work is not None:
        title = _txt(work, "work-title")
    if not title:
        title = _txt(root, "movement-title")

    part_names: dict[str, str] = {}
    plist = _kid(root, "part-list")
    if plist is not None:
        for sp in _kids(plist, "score-part"):
            pid = sp.get("id") or ""
            part_names[pid] = _txt(sp, "part-name") or pid

    # measure → {pid: measure_dict}
    by_part: dict[str, dict] = {}
    order: list[str] = []
    carries: dict[str, dict] = {}

    for meas_el in _kids(root, "measure"):
        number = meas_el.get("number") or ""
        for part_el in _kids(meas_el, "part"):
            pid = part_el.get("id") or ""
            if pid not in by_part:
                by_part[pid] = {"name": part_names.get(pid) or pid or "Part",
                               "measures": []}
                order.append(pid)
                carries[pid] = _default_attrs()
            # 用一个临时 measure 元素语义：attributes/note 都在 part 下
            # 复用 _parse_measure：伪造 measure 包装
            fake = ET.Element("measure", {"number": number})
            for c in part_el:
                fake.append(c)
            meas, carries[pid] = _parse_measure(fake, carries[pid], missing)
            by_part[pid]["measures"].append(meas)

    parts = [by_part[p] for p in order]
    score = {"parts": parts, "title": title}
    if missing:
        score["missing"] = missing
    return score

# ---------------------------------------------------------------- 几何辅助

def _arc_pts(cx: float, cy: float, r: float, a0: float, a1: float,
             seg: int = 12) -> list[tuple[float, float]]:
    """圆弧折线（弧度，y 向下）。"""
    seg = max(2, int(seg))
    return [(cx + r * math.cos(a0 + (a1 - a0) * i / seg),
             cy + r * math.sin(a0 + (a1 - a0) * i / seg))
            for i in range(seg + 1)]


def _ellipse_pts(cx: float, cy: float, hw: float, hh: float,
                 tilt: float = 0.0, n: int = 12) -> list[tuple[float, float]]:
    """斜椭圆闭合折线（n 点，手绘符头）。"""
    n = max(8, int(n))
    ct, st = math.cos(tilt), math.sin(tilt)
    pts = []
    for i in range(n):
        a = 2.0 * math.pi * i / n
        ux, uy = hw * math.cos(a), hh * math.sin(a)
        pts.append((cx + ux * ct - uy * st, cy + ux * st + uy * ct))
    return pts


def _quad_bezier(p0, p1, p2, seg: int = 6) -> list[tuple[float, float]]:
    out = []
    for i in range(seg + 1):
        t = i / seg
        u = 1.0 - t
        out.append((u * u * p0[0] + 2 * u * t * p1[0] + t * t * p2[0],
                    u * u * p0[1] + 2 * u * t * p1[1] + t * t * p2[1]))
    return out


def _circle_pts(cx: float, cy: float, r: float, n: int = 8) -> list[tuple[float, float]]:
    return _arc_pts(cx, cy, r, 0.0, 2.0 * math.pi, n - 1)


# ---------------------------------------------------------------- 谱号 / 调号 手绘

def _g_clef_pts(cx: float, y_g: float, d: float) -> list[tuple[float, float]]:
    """G 谱号（高音）：竖杆 + 顶环 + 螺旋 + 底钩，手绘折线。
    y_g = G4 线 y（第二线）；d = 线距。"""
    sx = cx + 0.12 * d
    top_y = y_g - 3.0 * d
    bot_y = y_g + 3.4 * d
    pts: list[tuple[float, float]] = []
    # 1) 底钩（向右下小弧）
    pts.extend(_arc_pts(sx - 0.55 * d, y_g + 2.9 * d, 0.7 * d,
                        math.pi * 0.15, math.pi * 0.95, 6)[:-1])
    # 2) 竖杆向上到顶
    pts.append((sx, bot_y - 0.2 * d))
    pts.append((sx, top_y + 0.55 * d))
    # 3) 顶环：向左上绕一小圈
    pts.extend(_arc_pts(sx - 0.35 * d, top_y + 0.55 * d, 0.55 * d,
                        -math.pi * 0.5, math.pi * 0.85, 8))
    # 4) 大环：从顶环左侧向下绕回到 G 线上方的大圈
    pts.extend(_arc_pts(cx - 0.15 * d, y_g - 0.9 * d, 1.55 * d,
                        -math.pi * 0.55, math.pi * 0.75, 12))
    # 5) 螺旋收在 G 线（内圈）
    pts.extend(_arc_pts(cx - 0.1 * d, y_g, 0.72 * d,
                        math.pi * 0.95, -math.pi * 0.55, 10))
    pts.extend(_arc_pts(cx - 0.1 * d, y_g, 0.32 * d,
                        math.pi * 0.9, -math.pi * 0.2, 6))
    return pts


def _f_clef_pts(cx: float, y_f: float, d: float) -> list[tuple[float, float]]:
    """F 谱号（低音）：弯钩 + 两点。y_f = F 线 y（第四线）。"""
    pts: list[tuple[float, float]] = []
    r = 1.15 * d
    pts.extend(_arc_pts(cx - 0.1 * d, y_f - 0.15 * d, r,
                        -math.pi * 0.72, math.pi * 0.42, 12))
    pts.append((cx + 0.55 * d, y_f + 1.35 * d))
    pts.append((cx + 0.35 * d, y_f + 1.85 * d))
    return pts


def _f_clef_dots(cx: float, y_f: float, d: float) -> list[list[tuple[float, float]]]:
    """F 谱号右侧两点（F 线上下各一间）。"""
    return [
        _circle_pts(cx + 1.15 * d, y_f - 0.5 * d, 0.16 * d, 8),
        _circle_pts(cx + 1.15 * d, y_f + 0.5 * d, 0.16 * d, 8),
    ]


def _c_clef_pts(cx: float, y_c: float, d: float) -> list[tuple[float, float]]:
    """C 谱号：方框近似（竖杆）。y_c = C 线 y（第三线）。"""
    return [
        (cx - 0.2 * d, y_c - 1.6 * d),
        (cx - 0.2 * d, y_c + 1.6 * d),
        (cx + 0.2 * d, y_c + 1.6 * d),
        (cx + 0.2 * d, y_c - 1.6 * d),
        (cx - 0.2 * d, y_c - 1.6 * d),
    ]


def _c_clef_boxes(cx: float, y_c: float, d: float) -> list[list[tuple[float, float]]]:
    def box(ox, oy):
        return [
            (cx + ox, y_c + oy),
            (cx + ox + 0.7 * d, y_c + oy),
            (cx + ox + 0.7 * d, y_c + oy + 0.55 * d),
            (cx + ox, y_c + oy + 0.55 * d),
            (cx + ox, y_c + oy),
        ]
    return [box(-0.95 * d, -1.55 * d), box(-0.95 * d, 1.0 * d)]


def _sharp_pts(cx: float, cy: float, d: float) -> list[list[tuple[float, float]]]:
    """升号 #：两竖两横（横略斜）。"""
    hw = 0.42 * d
    hh = 0.72 * d
    skew = 0.12 * d
    return [
        [(cx - 0.22 * d, cy - hh), (cx - 0.22 * d + skew, cy + hh)],
        [(cx + 0.22 * d, cy - hh), (cx + 0.22 * d + skew, cy + hh)],
        [(cx - hw, cy - 0.16 * d), (cx + hw, cy - 0.28 * d)],
        [(cx - hw, cy + 0.28 * d), (cx + hw, cy + 0.16 * d)],
    ]


def _flat_pts(cx: float, cy: float, d: float) -> list[tuple[float, float]]:
    """降号 b：竖 + 下部半圆。"""
    pts = [(cx - 0.18 * d, cy - 0.95 * d), (cx - 0.18 * d, cy + 0.55 * d)]
    pts.extend(_arc_pts(cx + 0.05 * d, cy + 0.2 * d, 0.38 * d,
                        math.pi * 0.55, -math.pi * 0.65, 7))
    pts.append((cx - 0.18 * d, cy + 0.55 * d))
    return pts


# ---------------------------------------------------------------- 音高 / 休止

def _pitch_index(steps: str, octave: int) -> int:
    """C4=28 式绝对步号（C0=0，每八度 7 步）。"""
    si = _STEP_IDX.get((steps or "C")[:1].upper(), 0)
    return int(octave) * 7 + si


def _pos_to_y(y_top: float, d: float, pos: float) -> float:
    """谱表位置 pos（0=第一线(下) … 8=第五线(上)）→ y。"""
    return y_top + (8.0 - pos) * d / 2.0


def _note_staff_pos(steps: str, octave: int, clef) -> float:
    """音符谱表位置（0=第一线(下) … 8=第五线）。alter 不影响位置。"""
    sign = "G"
    if isinstance(clef, (tuple, list)) and clef:
        sign = (clef[0] or "G")[:1].upper()
    ref_idx, ref_pos = _CLEF_REF.get(sign, _CLEF_REF["G"])
    return (_pitch_index(steps, octave) - ref_idx) + ref_pos


def _rest_shapes(n_type: str, cx: float, y_top: float, d: float) -> list[list[tuple[float, float]]]:
    """休止符简化形状。y_top=谱表顶线 y。"""
    line4 = y_top + 1.0 * d  # 第四线（自上）
    line3 = y_top + 2.0 * d  # 第三线
    out = []
    if n_type == "whole":
        w, h = 1.15 * d, 0.55 * d
        out.append([(cx - w / 2, line4), (cx + w / 2, line4),
                    (cx + w / 2, line4 + h), (cx - w / 2, line4 + h),
                    (cx - w / 2, line4)])
    elif n_type == "half":
        w, h = 1.15 * d, 0.55 * d
        out.append([(cx - w / 2, line3 - h), (cx + w / 2, line3 - h),
                    (cx + w / 2, line3), (cx - w / 2, line3),
                    (cx - w / 2, line3 - h)])
    elif n_type == "quarter":
        out.append([
            (cx - 0.25 * d, y_top + 0.2 * d),
            (cx + 0.45 * d, y_top + 1.1 * d),
            (cx - 0.35 * d, y_top + 2.0 * d),
            (cx + 0.4 * d, y_top + 2.9 * d),
            (cx - 0.3 * d, y_top + 3.8 * d),
        ])
    else:
        out.append([
            (cx + 0.15 * d, y_top + 0.3 * d),
            (cx - 0.15 * d, y_top + 1.3 * d),
            (cx + 0.1 * d, y_top + 2.2 * d),
            (cx - 0.35 * d, y_top + 2.7 * d),
        ])
        out.append(_circle_pts(cx + 0.55 * d, y_top + 2.35 * d, 0.14 * d, 8))
        if n_type in ("16th", "32nd"):
            out.append([
                (cx + 0.15 * d, y_top + 0.9 * d),
                (cx - 0.15 * d, y_top + 1.8 * d),
                (cx + 0.05 * d, y_top + 2.5 * d),
            ])
    return out


# ---------------------------------------------------------------- 布局 / 估高

def _note_adv(n: dict) -> float:
    t = n.get("type") or "quarter"
    base = _NOTE_ADV.get(t, 5.0)
    if n.get("dot"):
        base += 1.15 * int(n["dot"])
    if n.get("alter"):
        base += 1.7
    return base


def _meas_content_w(meas: dict) -> float:
    """小节内容宽：按声部取最大（chord 不加宽）。"""
    if not meas or not meas.get("notes"):
        return _MEAS_MIN * 0.55
    voice_w: dict = {}
    for n in meas["notes"]:
        if n.get("chord"):
            continue
        v = int(n.get("voice", 1) or 1)
        voice_w[v] = voice_w.get(v, 0.0) + _note_adv(n)
    if not voice_w:
        return _MEAS_MIN * 0.55
    return max(voice_w.values())


def _meas_width(meas: dict, is_sys_first: bool) -> float:
    w = _MEAS_PAD_L + _meas_content_w(meas) + _MEAS_PAD_R
    if is_sys_first:
        attrs = meas.get("attrs") or {}
        fifths = abs(int(attrs.get("fifths", 0) or 0))
        w += _CLEF_W + _ACC_W * fifths + _TIME_W
    return max(w, _MEAS_MIN)


def _score_has_lyrics(score: dict) -> bool:
    for p in score.get("parts") or []:
        for m in p.get("measures") or []:
            for n in m.get("notes") or []:
                if n.get("lyric"):
                    return True
    return False


def _part_h(has_lyric: bool) -> float:
    return _ABOVE + _STAFF_H + _BELOW + (_LYRIC_H if has_lyric else 0.0)


def _system_h(n_parts: int, has_lyric: bool) -> float:
    if n_parts <= 0:
        return 0.0
    return n_parts * _part_h(has_lyric) + max(0, n_parts - 1) * _PART_GAP


def _first_extra(meas: dict) -> float:
    attrs = meas.get("attrs") or {}
    fifths = abs(int(attrs.get("fifths", 0) or 0))
    return _CLEF_W + _ACC_W * fifths + _TIME_W


def _layout_systems(score: dict, w: float) -> dict:
    """按 w 贪心装小节 → 系统列表（估高与绘制共用）。"""
    parts = score.get("parts") or []
    title = score.get("title") or ""
    has_lyric = _score_has_lyrics(score)
    n_parts = max(1, len(parts))
    n_meas = max((len(p.get("measures") or []) for p in parts), default=0)

    widths = []
    for i in range(n_meas):
        mw = 0.0
        for p in parts:
            ms = p.get("measures") or []
            if i < len(ms):
                mw = max(mw, _meas_width(ms[i], False))
        widths.append(max(mw, _MEAS_MIN))

    def first_extra(idx: int) -> float:
        for p in parts:
            ms = p.get("measures") or []
            if idx < len(ms):
                return _first_extra(ms[idx])
        return _CLEF_W + _TIME_W

    systems: list = []
    cur: list = []
    cur_w = 0.0
    for i in range(n_meas):
        extra = first_extra(i) if not cur else 0.0
        mw = widths[i] + extra
        if cur and cur_w + mw > w + 1e-6:
            systems.append(cur)
            cur = [i]
            cur_w = first_extra(i) + widths[i]
        else:
            cur.append(i)
            cur_w += mw
    if cur:
        systems.append(cur)

    sys_h = _system_h(n_parts, has_lyric)
    title_h = _TITLE_H if title else 0.0
    y = title_h
    laid = []
    for s in systems:
        xs = []
        ws = []
        xx = 0.0
        for k, mi in enumerate(s):
            extra = first_extra(mi) if k == 0 else 0.0
            ww = widths[mi] + extra
            xs.append(xx)
            ws.append(ww)
            xx += ww
        laid.append({"meas_idx": s, "meas_x": xs, "meas_w": ws, "y": y})
        y += sys_h + _SYS_GAP

    total_h = title_h + (len(laid) * sys_h + max(0, len(laid) - 1) * _SYS_GAP)
    if not laid:
        total_h = title_h
    return {
        "systems": laid,
        "title_h": title_h,
        "sys_h": sys_h,
        "total_h": total_h,
        "has_lyric": has_lyric,
        "n_parts": n_parts,
        "w": w,
    }


def estimate_score_h(score: dict, w: float) -> float:
    """按小节数/谱表数估高（与 draw_score 同式换算）。空谱返回 0。"""
    if not score or w <= 0:
        return 0.0
    parts = score.get("parts") or []
    if not parts:
        return 0.0
    lay = _layout_systems(score, w)
    return float(lay["total_h"])


# ---------------------------------------------------------------- 绘制

def _add(ctx, pts) -> None:
    from layout import Stroke
    if pts and len(pts) >= 2:
        ctx.strokes.append(Stroke(list(pts)))


def _add_closed(ctx, pts) -> None:
    from layout import Stroke
    if pts and len(pts) >= 2:
        p = list(pts)
        if p[0] != p[-1]:
            p.append(p[0])
        ctx.strokes.append(Stroke(p))


def _draw_text(ctx, text: str, x: float, baseline: float, size: float) -> float:
    """用写字字库画文字，返回占用宽 mm。无字体时静默跳过（不记 missing）。"""
    if not text:
        return 0.0
    if getattr(ctx, "font", None) is None:
        return 0.0
    try:
        from layout import draw_char, char_advance_mm, expand_chars
    except Exception:
        return 0.0
    t = expand_chars(text)
    xx = x
    for ch in t:
        xx += draw_char(ctx, ch, xx, baseline, size)
    return xx - x


def _text_w(ctx, text: str, size: float) -> float:
    if not text:
        return 0.0
    if getattr(ctx, "font", None) is None:
        # 无字体：用近似宽度（估高/排拍号用）
        return len(text) * size * 0.6
    try:
        from layout import char_advance_mm, expand_chars
    except Exception:
        return len(text) * size * 0.6
    return sum(char_advance_mm(ctx, c, size) for c in expand_chars(text))


def _stem_dir(note: dict, staff_pos: float) -> str:
    """符干方向：显式 stem 优先；多声部 voice>=2 强制 down；否则按高度。"""
    s = (note.get("stem") or "").lower()
    if s in ("up", "down"):
        return s
    v = int(note.get("voice", 1) or 1)
    if v >= 2:
        return "down"
    if v <= 0:
        return "up"
    # 中线以上向下，否则向上（pos: 0=底 8=顶，中线=4）
    return "down" if staff_pos >= 4.0 else "up"


def _draw_key_sig(ctx, fifths: int, clef_sign: str, x: float, y_top: float,
                  d: float) -> float:
    """调号升降记号，返回占用宽 mm。"""
    if not fifths:
        return 0.0
    table = _SHARP_POS if fifths > 0 else _FLAT_POS
    pos_list = table.get(clef_sign[:1].upper() if clef_sign else "G",
                         table["G"])
    n = min(abs(int(fifths)), len(pos_list))
    xx = x
    for i in range(n):
        pos = pos_list[i]
        cy = _pos_to_y(y_top, d, pos)
        if fifths > 0:
            for seg in _sharp_pts(xx + 0.6 * d, cy, d):
                _add(ctx, seg)
        else:
            _add(ctx, _flat_pts(xx + 0.55 * d, cy, d))
        xx += _ACC_W
    return max(0.0, xx - x)


def _draw_clef(ctx, sign: str, cx: float, y_top: float, d: float) -> None:
    sign = (sign or "G")[:1].upper()
    if sign == "G":
        y_g = _pos_to_y(y_top, d, 2)  # G4 第二线
        _add(ctx, _g_clef_pts(cx, y_g, d))
    elif sign == "F":
        y_f = _pos_to_y(y_top, d, 6)  # F3 第四线
        _add(ctx, _f_clef_pts(cx, y_f, d))
        for s in _f_clef_dots(cx, y_f, d):
            _add_closed(ctx, s)
    elif sign == "C":
        y_c = _pos_to_y(y_top, d, 4)  # C4 第三线
        _add(ctx, _c_clef_pts(cx, y_c, d))
        for s in _c_clef_boxes(cx, y_c, d):
            _add_closed(ctx, s)
    else:
        # 未知谱号画方框
        _add(ctx, _c_clef_pts(cx, y_top + 2 * d, d))


def _draw_time_sig_centered(ctx, beats: int, beat_type: int, cx: float,
                            y_top: float, d: float) -> float:
    """拍号：上下两个数字（写字字库，居中于 cx 起始的 _TIME_W 区）。"""
    size = d * 1.55
    s_up = str(int(beats or 4))
    s_dn = str(int(beat_type or 4))
    w_up = _text_w(ctx, s_up, size)
    w_dn = _text_w(ctx, s_dn, size)
    w = max(w_up, w_dn, _TIME_W)
    # 基线：数字底在对应线附近
    base_up = y_top + 1.9 * d
    base_dn = y_top + 3.9 * d
    _draw_text(ctx, s_up, cx + (_TIME_W - w_up) / 2, base_up, size)
    _draw_text(ctx, s_dn, cx + (_TIME_W - w_dn) / 2, base_dn, size)
    return w


def _draw_note(ctx, n: dict, nx: float, y_top: float, d: float,
               clef, stem_dir: str, ly_y: float) -> dict:
    """画一个音符/休止符，返回绘制元信息（符头心、符干端点等）。"""
    info = {"x": nx, "head": None, "stem_tip": None, "tied": n.get("tied", False),
            "rest": bool(n.get("rest"))}
    if n.get("rest"):
        for seg in _rest_shapes(n.get("type") or "quarter", nx, y_top, d):
            _add(ctx, seg)
        return info

    pos = _note_staff_pos(n.get("steps") or "C", int(n.get("octave") or 4), clef)
    hy = _pos_to_y(y_top, d, pos)
    hw, hh = _NOTE_HW, _NOTE_HH
    if (n.get("type") or "") == "whole":
        hw *= 1.15
    # 加线（ledger）：音在谱表外时补短横线
    lw = hw * 1.55
    p_int = int(round(pos))
    if pos < -0.1:
        for lp in range(-2, p_int - 1, -2):
            ly = _pos_to_y(y_top, d, lp)
            _add(ctx, [(nx - lw, ly), (nx + lw, ly)])
    elif pos > 8.1:
        for lp in range(10, p_int + 1, 2):
            ly = _pos_to_y(y_top, d, lp)
            _add(ctx, [(nx - lw, ly), (nx + lw, ly)])
    _add_closed(ctx, _ellipse_pts(nx, hy, hw, hh, _NOTE_TILT, 12))
    info["head"] = (nx, hy)

    # 附点
    if n.get("dot"):
        dots = int(n["dot"])
        for k in range(dots):
            dx = nx + hw + 0.55 * d + k * 0.55 * d
            dy = hy - (0.12 * d if pos % 2 == 0 else -0.12 * d)
            # 附点画在线间：若音在线上则点在上一间，反之在线上一间
            if abs(pos - round(pos)) < 0.1:
                dy = hy - 0.5 * d
            else:
                dy = hy
            _add_closed(ctx, _circle_pts(dx, dy, 0.14 * d, 8))

    # 升降号（小节内临时记号：alter 非 0 画在符头左侧）
    if n.get("alter"):
        ax = nx - hw - 1.35 * d
        if int(n["alter"]) > 0:
            for seg in _sharp_pts(ax, hy, d):
                _add(ctx, seg)
        else:
            _add(ctx, _flat_pts(ax, hy, d))

    # 符干（whole 无干）
    ntype = n.get("type") or "quarter"
    if ntype != "whole":
        sx = nx + (hw * 0.92 if stem_dir == "up" else -hw * 0.92)
        if stem_dir == "up":
            tip = (sx, hy - _STEM_LEN)
            # 若音很高，符干可略短
            _add(ctx, [(sx, hy), tip])
        else:
            tip = (sx, hy + _STEM_LEN)
            _add(ctx, [(sx, hy), tip])
        info["stem_tip"] = tip
        info["stem_x"] = sx
        info["stem_dir"] = stem_dir

    # 符尾（无 beam 标记的短音画单符尾）
    beams = n.get("beam") or []
    has_beam_mark = any(b in ("begin", "continue", "end") for b in beams)
    if ntype in ("eighth", "16th", "32nd") and not has_beam_mark and info.get("stem_tip"):
        tip = info["stem_tip"]
        sxx = info.get("stem_x", nx)
        sdir = info.get("stem_dir", "up")
        sign = -1.0 if sdir == "up" else 1.0
        for i in range(1 if ntype == "eighth" else (2 if ntype == "16th" else 3)):
            y0 = tip[1] + sign * (0.15 * d + i * 0.55 * d)
            y1 = y0 + sign * 0.7 * d
            _add(ctx, [(sxx, y0), (sxx + 1.05 * d, y1)])

    # 歌词
    if n.get("lyric"):
        size = 2.1
        lw = _text_w(ctx, n["lyric"], size)
        _draw_text(ctx, n["lyric"], nx - lw / 2, ly_y, size)

    return info


def _draw_beams(ctx, notes_info: list[dict], notes: list[dict], y_top: float,
                d: float) -> None:
    """同拍连续音符画符杠（按 beam begin..end 分组）。"""
    # 找 beam 组：beam 含 "begin" 开始，"end" 结束
    groups = []
    cur = []
    for i, n in enumerate(notes):
        beams = n.get("beam") or []
        if "begin" in beams:
            cur = [i]
        elif "continue" in beams and cur:
            cur.append(i)
        elif "end" in beams and cur:
            cur.append(i)
            groups.append(cur)
            cur = []
        elif cur and (n.get("chord") or n.get("rest")):
            continue
        elif cur:
            # 无标记断开
            groups.append(cur)
            cur = []
    if cur:
        groups.append(cur)

    for g in groups:
        if len(g) < 2:
            continue
        tips = []
        for i in g:
            info = notes_info[i] if i < len(notes_info) else None
            if info and info.get("stem_tip"):
                tips.append(info)
        if len(tips) < 2:
            continue
        # 按 x 排序
        tips.sort(key=lambda t: t["x"])
        x0 = tips[0].get("stem_x", tips[0]["x"])
        x1 = tips[-1].get("stem_x", tips[-1]["x"])
        y0 = tips[0]["stem_tip"][1]
        y1 = tips[-1]["stem_tip"][1]
        # 画斜横杠（窄矩形）
        th = _BEAM_TH
        if abs(y1 - y0) < 0.05:
            _add(ctx, [(x0, y0 - th / 2), (x1, y0 - th / 2),
                       (x1, y0 + th / 2), (x0, y0 + th / 2),
                       (x0, y0 - th / 2)])
        else:
            # 斜杠：法向厚度
            dx, dy = x1 - x0, y1 - y0
            ln = math.hypot(dx, dy) or 1.0
            nxv, nyv = -dy / ln * th / 2, dx / ln * th / 2
            _add(ctx, [
                (x0 + nxv, y0 + nyv), (x1 + nxv, y1 + nyv),
                (x1 - nxv, y1 - nyv), (x0 - nxv, y0 - nyv),
                (x0 + nxv, y0 + nyv),
            ])
        # 16th/32nd 第二/三杠
        max_level = 1
        for i in g:
            t = notes[i].get("type") or ""
            max_level = max(max_level, 2 if t == "16th" else (3 if t == "32nd" else 1))
        for lv in range(2, max_level + 1):
            off = (lv - 1) * 0.55 * d
            sgn = -1.0 if y0 <= y_top + 2 * d else 1.0
            # 符干朝上时杠在 tip 上方（y 更小）
            sgn = -1.0 if (notes_info[g[0]].get("stem_dir") == "up") else 1.0
            yy0 = y0 + sgn * off
            yy1 = y1 + sgn * off
            _add(ctx, [(x0, yy0), (x1, yy1)])


def _draw_ties(ctx, infos: list[dict], notes: list[dict], d: float) -> None:
    """tie/slur：相邻 note（tied）符头间画单段弧。"""
    for i, n in enumerate(notes):
        if not n.get("tied"):
            continue
        if i + 1 >= len(infos):
            continue
        a = infos[i].get("head")
        b = infos[i + 1].get("head")
        if not a or not b:
            continue
        # 跨过休止/换声部也画到下一个有头的
        j = i + 1
        while j < len(infos) and not infos[j].get("head"):
            j += 1
        if j >= len(infos):
            continue
        b = infos[j]["head"]
        p0 = (a[0] + 0.7 * _NOTE_HW, a[1])
        p2 = (b[0] - 0.7 * _NOTE_HW, b[1])
        if p2[0] <= p0[0]:
            continue
        mid = ((p0[0] + p2[0]) / 2.0, min(p0[1], p2[1]) - 0.85 * d)
        _add(ctx, _quad_bezier(p0, mid, p2, 7))


def _draw_barline(ctx, x: float, y_top: float, d: float, style: str) -> None:
    """小节线 / 终止线。style: single | light-heavy | heavy-light | heavy。"""
    y0 = y_top - 0.25 * d
    y1 = y_top + _STAFF_H + 0.25 * d
    if style == "light-heavy":
        _add(ctx, [(x, y0), (x, y1)])
        _add(ctx, [(x + 0.85 * d, y0), (x + 0.85 * d, y1),
                   (x + 1.25 * d, y1), (x + 1.25 * d, y0),
                   (x + 0.85 * d, y0)])
    elif style == "heavy-light":
        _add(ctx, [(x, y0), (x, y1)])
        _add(ctx, [(x + 0.55 * d, y0), (x + 0.55 * d, y1)])
    elif style == "heavy":
        _add(ctx, [(x, y0), (x, y1), (x + 0.9 * d, y1),
                   (x + 0.9 * d, y0), (x, y0)])
    else:
        _add(ctx, [(x, y0), (x, y1)])


def _draw_staff_lines(ctx, x0: float, x1: float, y_top: float, d: float) -> None:
    """五线谱：5 条通线，每线一笔画到底。"""
    for i in range(5):
        yy = y_top + i * d
        _add(ctx, [(x0, yy), (x1, yy)])


def draw_score(ctx, score: dict, x: float, y: float, w: float, h: float) -> None:
    """手绘五线谱画到 ctx.strokes（mm，原点=框左上 x,y）。按 w 排小节、超 h 换行
    （多行谱表系统）。总高超 h 仍画（不截断，分页由调用方管）。
    score 为 parse_musicxml 的中性结构；空谱/坏尺寸静默返回。"""
    if not score or w <= 0:
        return
    parts = score.get("parts") or []
    if not parts:
        return
    # 解析期记录的未知元素 → ctx.missing
    for tag in (score.get("missing") or []):
        if hasattr(ctx, "missing"):
            ctx.missing.append(tag)
    try:
        n0 = len(ctx.strokes)
        _draw_score_impl(ctx, score, x, y, w, h)
        from orderstrokes import reorder
        ctx.strokes[n0:] = reorder(ctx.strokes[n0:])
    except Exception:
        # 绘制异常不抛（与 chartxml 同策略）；尽量留下已有笔画
        return


def draw_score_pages(ctx, score: dict, x: float, y: float, w: float, h: float,
                     max_pages: int) -> tuple[list, bool]:
    """Paginate at complete staff systems, using page-local coordinates."""
    layout = _layout_systems(score, w)
    systems = layout["systems"]
    step = layout["sys_h"] + _SYS_GAP
    pages = []
    start = 0
    while start < len(systems) and len(pages) < max_pages:
        title = score.get("title", "") if start == 0 else ""
        top = layout["title_h"] if title else 0.0
        count = int((h - top + _SYS_GAP + 1e-8) // step)
        if count <= 0:
            raise ValueError("乐谱的一行连同标题无法放进正文区，请放大正文区")
        end = min(start + count, len(systems))
        page_layout = {**layout, "systems": [
            {**system, "y": top + i * step} for i, system in enumerate(systems[start:end])
        ]}
        first_stroke = len(ctx.strokes)
        _draw_score_impl(ctx, score, x, y, w, h, lay=page_layout,
                         title=title, final_page=end == len(systems))
        # 每页内重排：谱表/音符顺序本身有序，这里只做近邻优化，防跨系统往返
        from orderstrokes import reorder
        page = reorder(ctx.strokes[first_stroke:])
        ctx.strokes[first_stroke:] = page
        pages.append(page)
        start = end
    return pages, start < len(systems)


def _draw_score_impl(ctx, score, x, y, w, h, *, lay=None, title=None, final_page=True) -> None:
    from layout import Stroke  # noqa: F401  （确保可导入；_add 已用）

    d = _D
    parts = score.get("parts") or []
    if title is None:
        title = score.get("title") or ""
    if lay is None:
        lay = _layout_systems(score, w)
    n_parts = lay["n_parts"]
    has_lyric = lay["has_lyric"]
    part_h = _part_h(has_lyric)
    part_gap = _PART_GAP

    # 标题
    if title:
        size = 3.4
        tw = _text_w(ctx, title, size)
        _draw_text(ctx, title, x + max(0.0, (w - tw) / 2.0), y + size + 1.0, size)

    # 每个 part / 系统：谱表顶线 y
    for si, sysd in enumerate(lay["systems"]):
        sys_y = y + sysd["y"]
        for pi in range(n_parts):
            y_top = sys_y + pi * (part_h + part_gap) + _ABOVE
            # 五线通线
            _draw_staff_lines(ctx, x, x + w, y_top, d)

            part = parts[pi] if pi < len(parts) else {"measures": []}
            meas_list = part.get("measures") or []

            # 谱号 / 调号 / 拍号（每系统开头）
            attrs0 = None
            for mi in sysd["meas_idx"]:
                if mi < len(meas_list):
                    attrs0 = meas_list[mi].get("attrs")
                    break
            if attrs0 is None:
                attrs0 = {"divisions": 1, "fifths": 0, "beats": 4,
                          "beat_type": 4, "clef": ("G", 2)}
            clef = attrs0.get("clef") or ("G", 2)
            sign = (clef[0] if isinstance(clef, (tuple, list)) else "G") or "G"

            cursor = x + _MEAS_PAD_L
            _draw_clef(ctx, sign, cursor + 1.6 * d, y_top, d)
            cursor += _CLEF_W
            cursor += _draw_key_sig(ctx, int(attrs0.get("fifths", 0) or 0),
                                    sign, cursor, y_top, d)
            _draw_time_sig_centered(ctx, int(attrs0.get("beats", 4) or 4),
                                    int(attrs0.get("beat_type", 4) or 4),
                                    cursor, y_top, d)
            cursor += _TIME_W

            # 各小节
            for k, mi in enumerate(sysd["meas_idx"]):
                mx = x + sysd["meas_x"][k] + (
                    _first_extra(meas_list[mi])
                    if k == 0 and mi < len(meas_list) else 0.0)
                # 小节起点（内容区）
                if k == 0:
                    cx0 = cursor
                else:
                    cx0 = x + sysd["meas_x"][k] + _MEAS_PAD_L
                if mi >= len(meas_list):
                    continue
                meas = meas_list[mi]
                notes = meas.get("notes") or []
                # 声部 x 游标
                voice_x = {}
                last_x = {}
                infos: list = []
                # 收集每个 note 的 x
                note_x = []
                for n in notes:
                    v = int(n.get("voice", 1) or 1)
                    if n.get("chord"):
                        nx = last_x.get(v, cx0)
                    else:
                        nx = cx0 + voice_x.get(v, 0.0)
                        last_x[v] = nx
                        voice_x[v] = voice_x.get(v, 0.0) + _note_adv(n)
                    note_x.append(nx)

                ly_y = y_top + _STAFF_H + _BELOW * 0.55 + 1.2
                # 逐音
                drawn_head = set()  # (round x, round y) 共享符头
                for i, n in enumerate(notes):
                    nx = note_x[i]
                    # 多声部符干
                    pos = 0.0
                    if not n.get("rest"):
                        pos = _note_staff_pos(n.get("steps") or "C",
                                              int(n.get("octave") or 4), clef)
                    sd = _stem_dir(n, pos)
                    # 同位置符头共享：跳过重复（保留 stem/tie 信息）
                    key = (round(nx * 4), round(pos * 4))
                    if not n.get("rest") and key in drawn_head:
                        infos.append({
                            "x": nx,
                            "head": (nx, _pos_to_y(y_top, d, pos)),
                            "stem_tip": None,
                            "tied": n.get("tied", False),
                            "rest": False,
                        })
                        continue
                    if not n.get("rest"):
                        drawn_head.add(key)
                    infos.append(_draw_note(ctx, n, nx, y_top, d, clef, sd, ly_y))

                _draw_beams(ctx, infos, notes, y_top, d)
                _draw_ties(ctx, infos, notes, d)

                # 小节线
                style = meas.get("bar_right") or "single"
                last = (k == len(sysd["meas_idx"]) - 1)
                if last and style == "single":
                    # 系统末小节：若不是全曲最后，画单线；全曲最后画终止线
                    is_final = final_page and si == len(lay["systems"]) - 1
                    style = "light-heavy" if is_final else "single"
                bx = x + sysd["meas_x"][k] + sysd["meas_w"][k] - _MEAS_PAD_R * 0.35
                _draw_barline(ctx, bx, y_top, d, style)

            # 谱号部分若 measure 缺失也要有谱号（已画）

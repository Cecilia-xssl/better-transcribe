"""kenjoy_server.py —— 誊抄 Web 控制台（本地网页预览与操作）。

启动：python kenjoy_server.py   → 浏览器打开 http://127.0.0.1:8765

功能：任务参数、起点定位、文件纸堆预览、机器预设/特殊文本框/整体模板预览（可拖动）、
      校准定位、实时日志与断点状态。页面在 scripts/web/index.html。
仅监听 127.0.0.1（本机），无对外暴露。执行体仍是 kenjoy_transcribe.py。
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import threading
import time
import tempfile
from contextlib import nullcontext
from kenjoy_common import atomic_write_json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent  # 撰写系统/（本文件在 scripts/ 下）
SCRIPT = SKILL / "scripts" / "kenjoy_transcribe.py"
CALIBRATE = SKILL / "scripts" / "kenjoy_calibrate.py"
HEADLESS = SKILL / "scripts" / "headless"
if str(HEADLESS) not in sys.path:
    sys.path.insert(0, str(HEADLESS))
from gcode import GCodeConfig
from paper import check_presets, paper_fields, queue_template, with_presets

_data_lock = threading.RLock()
_preview_proc = None
HTML_PATH = SKILL / "scripts" / "web" / "index.html"
OUTBOX = Path.home() / ".KenjoyDraw" / "mimo-outbox"
LOG_FILE = OUTBOX / "transcribe.log"
STATE_FILE = OUTBOX / "GRBL_STOP_STATE.json"

HOST, PORT = "127.0.0.1", 8765
DEFAULT_DIR = "."

_job_lock = threading.Lock()
_job: dict = {"proc": None, "cmd": None, "started": None}

_PAGE_IMG = re.compile(r"^f\d+p\d+\.png$")


# ---------- 任务控制 ----------

def _spawn(args, *, preview=False, script=None, template=None) -> bool:
    global _preview_proc
    with _job_lock:
        proc = _preview_proc if preview else _job["proc"]
        if proc and proc.poll() is None:
            return False
        if template is not None:
            # 只在取得任务槽后发布快照，校准与真写互斥，预览不会改写机器任务。
            tmp = OUTBOX / ("template-preview.json" if preview else "template-live.json")
            atomic_write_json(tmp, template)
            args = args + ["--template" if script == CALIBRATE else "--live-template", str(tmp)]
        flags = 0
        if os.name == "nt":
            flags = subprocess.CREATE_NO_WINDOW if preview else subprocess.CREATE_NEW_CONSOLE
        proc = subprocess.Popen([sys.executable, "-u", str(script or SCRIPT)] + args,
                                cwd=str(SKILL), creationflags=flags,
                                env={**os.environ, "PYTHONUTF8": "1"})
        if preview:
            _preview_proc = proc
            return True
        _job["proc"] = proc
        _job["cmd"] = args
        _job["started"] = time.strftime("%H:%M:%S")
        return True


def _running() -> bool:
    with _job_lock:
        return bool(_job["proc"] and _job["proc"].poll() is None)


def _log_tail(n: int = 14) -> list[str]:
    try:
        lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
        return lines[-n:]
    except Exception:
        return []


def _latest_preview() -> Path | None:
    try:
        cands = [p for p in OUTBOX.rglob("preview.png")]
        return max(cands, key=lambda p: p.stat().st_mtime) if cands else None
    except Exception:
        return None


def _latest_pages_dir() -> Path | None:
    """最近一次预览生成的 pages/ 目录（含 manifest.json 与 fNpM.png）。"""
    try:
        cands = list(OUTBOX.glob("*/pages/manifest.json"))
        if not cands:
            return None
        return max(cands, key=lambda p: p.stat().st_mtime).parent
    except Exception:
        return None


def _stop_state() -> dict | None:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None


TEMPLATE = Path(os.environ.get("KENJOY_TEMPLATE") or HEADLESS / "templates" / "scau-report-16k.json").resolve()


def _load_template() -> dict:
    return json.loads(TEMPLATE.read_text(encoding="utf-8"))


def _save_template(td: dict) -> None:
    import shutil
    bak_dir = OUTBOX / "backups"
    bak_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(TEMPLATE, bak_dir / f"template-{time.time_ns()}.json")
    atomic_write_json(TEMPLATE, td)


def _valid_template(td: dict) -> str | None:
    try:
        check_presets(td)
        float(td["paper_w"]), float(td["paper_h"])
        if not 0 <= float(td.get("char_spacing_mm", 0)) <= 2:
            return "字距须在 0 到 2 mm 内"
        if not 0 <= float(td.get("punctuation_spacing_mm", 0)) <= 2:
            return "标点留白须在 0 到 2 mm 内"
        b = td.get("body") or {}
        for k in ("x", "y", "w", "h"):
            if b:
                float(b[k])
        for name, s in (td.get("slots") or {}).items():
            float(s["x"]), float(s["y"]), float(s.get("size", 5)), float(s.get("max_w", 20))
        sk = td.get("skip")
        if sk is not None and not isinstance(sk, list):
            return "skip 须为字符串数组"
        GCodeConfig(machine_w=float(td["paper_w"]), machine_h=float(td["paper_h"]),
                    tilt_x=float(td.get("tilt_x", 0)), tilt_y=float(td.get("tilt_y", 0)),
                    z_mesh=td.get("z_mesh"), z_on=float(td.get("z_on", 10)),
                    z_off=float(td.get("z_off", 0)), dot_x=float(td.get("dot_x", 20)),
                    dot_y=float(td.get("dot_y", 0)))
    except Exception as e:
        return f"字段校验失败: {e}"
    try:
        from formula import validate_slots
        err = validate_slots(td)
        if err:
            return err
    except Exception as exc:
        return f"公式校验失败 {exc}"
    return None


def _config_skips() -> list:
    try:
        return [str(s) for s in (_load_template().get("skip") or []) if str(s).strip()]
    except Exception:
        return []


def _task_args(body: dict) -> list[str]:
    q = _queue_load()
    if not q:
        # 队列空：从默认目录填充（跳过过滤取配置）后走同一通道（保持零参数旧流程）
        d = (body.get("dir") or DEFAULT_DIR).strip()
        if "skip" in body:
            sk = body.get("skip")
            parts = sk if isinstance(sk, list) else re.split(r"[,，、;；]+", str(sk or ""))
        else:
            parts = _config_skips()
        _queue_fill_dir(d, [str(p).strip() for p in parts if str(p).strip()])
        q = _queue_load()
    if q:
        args: list[str] = []
        for item in q:
            args += ["--file", str(item["path"])]
        design = body.get("tpl") or _load_template()
        tlist = ",".join(queue_template(x, design) for x in q)
        # 清单必须与 --file 同序对齐；全为照抄（空串）也要传，
        # 否则 transcribe 回落到「默认」模板，照抄批量变模板批量
        args += ["--tpl-list", tlist]
        return args
    d = (body.get("dir") or DEFAULT_DIR).strip()
    args = ["--report-dir", d]
    sk = body.get("skip")
    if sk is not None:
        parts = sk if isinstance(sk, list) else re.split(r"[,，、;；]+", str(sk or ""))
        for p in [str(x).strip() for x in parts if str(x).strip()]:
            args += ["--skip", p]
    return args


QUEUE_FILE = OUTBOX / "queue.json"


def _queue_load() -> list:
    try:
        q = json.loads(QUEUE_FILE.read_text(encoding="utf-8"))
        if not isinstance(q, list) or any(not isinstance(x, dict) or not x.get("path") for x in q):
            raise ValueError("队列文件格式有误，已保留原文件")
        return q
    except FileNotFoundError:
        return []


def _queue_save(q: list, force: bool = False) -> None:
    if not force and not q and _queue_load():
        print(">> 拒绝把非空队列写空（防御：拖动竞态曾清空列表）")
        return
    atomic_write_json(QUEUE_FILE, q)


def _queue_fill_dir(directory: str, skips: list) -> int:
    """目录下 doc/docx/pdf（跳过后）按名序追加入队列（幂等）。返回新增数。"""
    try:
        files = sorted(p for p in Path(directory).iterdir()
                       if p.suffix.lower() in (".docx", ".doc", ".pdf", ".musicxml", ".mxl", ".xml",
                                               ".xlsx", ".xlsm", ".xmind", ".md", ".markdown", ".txt")
                       and p.is_file())
    except Exception:
        return 0
    q = _queue_load()
    have = {x["path"] for x in q}
    n = 0
    for p in files:
        if any(s in p.stem for s in skips):
            continue
        sp = str(p)
        if sp in have:
            continue
        q.append({"path": sp, "name": p.stem})
        have.add(sp)
        n += 1
    if n:
        _queue_save(q)
    return n


def _locate_files(want: list, current: str) -> list:
    """逐个按 文件名+大小 在常用根下找唯一真实文件（浏览器取不到绝对路径）。"""
    names = {str(f.get("name") or "") for f in (want or []) if f.get("name")}
    cands: dict = {n: [] for n in names}
    roots = []
    if current:
        try:
            cur = Path(current)
            roots += [cur.parent, cur.parent.parent]
        except Exception:
            pass
    roots += [Path.home() / "Desktop",
              Path.home() / "Documents", Path.home() / "Downloads"]
    seen = set()
    for root in roots:
        try:
            root = root.resolve()
        except Exception:
            continue
        if not root.is_dir() or str(root) in seen:
            continue
        seen.add(str(root))
        stack = [(root, 0)]
        visited = 0
        while stack and visited < 40000:
            d, depth = stack.pop(0)
            visited += 1
            try:
                for child in d.iterdir():
                    try:
                        if child.is_file():
                            if child.name in cands:
                                try:
                                    cands[child.name].append((child, child.stat().st_size))
                                except OSError:
                                    pass
                        elif depth < 5:
                            stack.append((child, depth + 1))
                    except OSError:
                        continue
            except OSError:
                continue
    out = []
    for f in want or []:
        name = str(f.get("name") or "")
        size = int(f.get("size") or -1)
        hits = [p for p, s in cands.get(name, []) if size < 0 or s == size]
        out.append({"name": name, "path": str(hits[0]) if len(hits) == 1 else None})
    return out


def _locate_dir(folder: str, files: list, current: str):
    """按 文件夹名+文件名+大小 在常用根下找唯一真实目录（浏览器取不到绝对路径）。"""
    want = {str(f.get("name") or ""): int(f.get("size") or -1)
            for f in (files or []) if f.get("name")}
    if not folder or not want:
        return None
    roots = []
    if current:
        try:
            cur = Path(current)
            roots += [cur.parent, cur.parent.parent]
        except Exception:
            pass
    roots += [Path.home() / "Desktop",
              Path.home() / "Documents", Path.home() / "Downloads"]
    hits, seen = [], set()
    for root in roots:
        try:
            root = root.resolve()
        except Exception:
            continue
        if not root.is_dir() or str(root) in seen:
            continue
        seen.add(str(root))
        stack = [(root, 0)]
        visited = 0
        while stack and visited < 20000 and len(hits) < 6:
            d, depth = stack.pop(0)
            visited += 1
            try:
                for child in d.iterdir():
                    try:
                        if not child.is_dir():
                            continue
                    except OSError:
                        continue
                    if child.name == folder:
                        hits.append(child)
                    elif depth < 4:
                        stack.append((child, depth + 1))
            except OSError:
                continue
    good = []
    for h in hits:
        try:
            have = {p.name: p.stat().st_size for p in h.iterdir() if p.is_file()}
        except OSError:
            continue
        if all(n in have and (s < 0 or have[n] == s) for n, s in want.items()):
            good.append(h)
    return good[0] if len(good) == 1 else None


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *a):
        pass

    def _json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, OSError):
            pass  # 客户端已断开（刷新/切页），正常现象

    def _bytes(self, data: bytes, ctype: str):
        try:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, OSError):
            pass

    def do_GET(self):
        if self.path == "/" or self.path.startswith("/index"):
            try:
                page = HTML_PATH.read_text(encoding="utf-8").replace("__DIR__", DEFAULT_DIR)
                self._bytes(page.encode("utf-8"), "text/html; charset=utf-8")
            except Exception as e:
                self._json({"ok": False, "err": f"页面加载失败: {e}"}, 500)
        elif self.path.startswith("/status"):
            p = _latest_preview()
            try:
                import grbl as _g
                _port = _g.resolve_port("COM5")
            except Exception as _e:
                _port = str(_e)
            self._json({
                "port": _port,
                "running": _running(),
                "preview_code": _preview_proc.poll() if _preview_proc else 0,
                "cmd": " ".join(_job.get("cmd") or []),
                "started": _job.get("started"),
                "log": _log_tail(),
                "state": _stop_state(),
                "preview": bool(p),
                "preview_ts": int(p.stat().st_mtime) if p else 0,
            })
        elif self.path.startswith("/api/stacks"):
            pd = _latest_pages_dir()
            files = []
            failed = []
            ts = 0
            if pd:
                try:
                    m = json.loads((pd / "manifest.json").read_text(encoding="utf-8"))
                    files = m.get("files") or []
                    failed = m.get("failed") or []
                    ts = (pd / "manifest.json").stat().st_mtime_ns // 1000
                except Exception:
                    files = []
            self._json({"files": files, "failed": failed, "ts": ts})
        elif self.path.startswith("/api/queue"):
            try:
                self._json({"files": _queue_load()})
            except (OSError, ValueError) as exc:
                self._json({"ok": False, "err": f"读取队列失败 {exc}"}, 500)
        elif self.path.startswith("/api/template"):
            self._json(with_presets(_load_template()))
        elif self.path.startswith("/page.png"):
            q = self.path.split("?", 1)[1] if "?" in self.path else ""
            img = ""
            for part in q.split("&"):
                if part.startswith("img="):
                    img = part[4:]
            pd = _latest_pages_dir()
            if pd and _PAGE_IMG.match(img or ""):
                f = pd / img
                if f.exists():
                    self._bytes(f.read_bytes(), "image/png")
                else:
                    self.send_response(404)
                    self.end_headers()
            else:
                self.send_response(404)
                self.end_headers()
        elif self.path.startswith("/preview.png"):
            try:
                p = _latest_preview()
                if p and p.exists():
                    self._bytes(p.read_bytes(), "image/png")
                else:
                    self.send_response(404)
                    self.end_headers()
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, OSError):
                pass
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        try:
            if self.headers.get_content_type() != "application/json":
                raise ValueError("请提交 JSON")
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                raise ValueError("请求体为空")
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError("请求体必须为对象")
            op = self.path.strip("/").split("/")[-1]
            locked = op.startswith(("queue-", "save-")) or op in ("start", "resume", "preview", "template")
            with _data_lock if locked else nullcontext():
                self._post(op, body)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            self._json({"ok": False, "err": str(exc)[:200]}, 400)

    def _post(self, op, body):
        import grbl

        if op in ("start", "resume", "preview"):
            args = _task_args(body)
            if op == "preview":
                # 预览固定写到 outbox/preview：增量重排只覆盖选中文件，其余页图留在原处
                _prev_out = ["--out", str(OUTBOX / "preview")]
                if isinstance(body.get("only_idx"), list):
                    # 增量预览：只重排指定文件（其余保留旧图，manifest 合并）
                    _q = _queue_load()
                    _picks = sorted({int(k) for k in body["only_idx"]
                                     if isinstance(k, (int, float, str)) and str(k).lstrip("-").isdigit()
                                     and 0 <= int(k) < len(_q)})
                    if not _picks:
                        self._json({"ok": False, "err": "增量预览索引无效"})
                        return
                    args = []
                    for i0 in _picks:
                        args += ["--file", str(_q[i0]["path"])]
                    design = body.get("tpl") or _load_template()
                    _tl = [queue_template(_q[i0], design) for i0 in _picks]
                    # 与 --file 同序对齐；全为空串=逐份照抄，也必须传，否则回落默认模板
                    args += ["--tpl-list", ",".join(_tl)]
                    args += ["--file-idx", ",".join(str(i0 + 1) for i0 in _picks)]
                    args += ["--merge-manifest"]
                args += _prev_out
            # 实时模板：表单当前值写 template-live，预览/运行所见即所得
            if body.get("tpl") is not None:
                err = _valid_template(body["tpl"])
                if err:
                    self._json({"ok": False, "err": err})
                    return
            for key, flag in (("name", "--name"), ("klass", "--class"), ("date", "--date")):
                if key in body:
                    args += [flag, str(body[key])]
            if op == "resume":
                args.append("--resume")
            if body.get("from_report"):
                args += ["--from-report", str(body["from_report"])]
            if body.get("report_page"):
                args += ["--report-page", str(body["report_page"])]
            if body.get("progress") is not None:
                args += ["--progress", str(body["progress"])]
            if body.get("skip_strokes"):
                args += ["--skip-strokes", str(body["skip_strokes"])]
            if op == "preview":
                args.append("--dry-run")
                args.append("--preview-fast")   # 预览快速：限页+跳 G-code
            else:
                args.append("--auto-confirm")
            ok = _spawn(args, preview=(op == "preview"), template=body.get("tpl") or _load_template())
            self._json({"ok": ok, "busy": not ok, "err": None if ok else "任务已在运行"})
        elif op == "calibrate":
            mode = body.get("mode", "marks")
            if mode not in ("marks", "dot", "frame", "mesh"):
                self._json({"ok": False, "err": "bad mode"}, 400)
                return
            cargs = ["--" + mode, "--send", "--yes"]
            tpl = body.get("tpl") or _load_template()
            if tpl:
                err = _valid_template(tpl)
                if err:
                    self._json({"ok": False, "err": err})
                    return
            ok = _spawn(cargs, script=CALIBRATE, template=tpl)
            self._json({"ok": ok, "err": None if ok else "机器任务已在运行"})
        elif op == "test-slot":
            x, y = body.get("x"), body.get("y")
            if x is None or y is None:
                self._json({"ok": False, "err": "缺少 x/y"}, 400)
                return
            sargs = ["--slot-test", str(x), str(y), str(body.get("max_w", 20)), "--send", "--yes"]
            tpl = body.get("tpl") or _load_template()
            err = _valid_template(tpl)
            if err:
                raise ValueError(err)
            ok = _spawn(sargs, script=CALIBRATE, template=tpl)
            self._json({"ok": ok, "err": None if ok else "机器任务已在运行"})
        elif op == "locate":
            # 浏览器选文件夹拿不到绝对路径：按 名称+文件名+大小 在常用根下定位真实目录
            hits = _locate_dir(str(body.get("folder") or ""),
                               body.get("files") or [],
                               str(body.get("path") or ""))
            if hits:
                self._json({"ok": True, "path": str(hits)})
            else:
                self._json({"ok": False, "err": "未定位到唯一目录", "need_import": True})
        elif op == "import-files":
            folder = re.sub(r"[^\w\u4e00-\u9fff.-]", "_", str(body.get("folder") or "imported"))[:80]
            fs = body.get("files") or []
            written: list = []
            try:
                root = OUTBOX / "import"
                root.mkdir(parents=True, exist_ok=True)
                dest = Path(tempfile.mkdtemp(prefix=folder.strip(". ") + "-", dir=root))
                n = 0
                for f in fs:
                    name = Path(str(f.get("name") or "")).name  # 防路径穿越
                    if not name.lower().endswith((".docx", ".doc", ".pdf", ".xlsx", ".xlsm", ".xmind",
                                                  ".musicxml", ".mxl", ".xml", ".md", ".markdown", ".txt")):
                        continue
                    if (dest / name).exists():
                        raise ValueError("同批文件重名，请分批导入")
                    (dest / name).write_bytes(base64.b64decode(f.get("data") or "", validate=True))
                    written.append(str(dest / name))
                    n += 1
            except Exception as e:
                self._json({"ok": False, "err": str(e)[:200]})
                return
            self._json({"ok": True, "path": str(dest), "count": n, "paths": written})
        elif op == "locate-files":
            self._json({"results": _locate_files(body.get("files") or [],
                                                 str(body.get("path") or ""))})
        elif op == "queue-add":
            q = _queue_load()
            have = {x["path"] for x in q}
            n = 0
            for p in (body.get("paths") or []):
                sp = str(p)
                if sp and sp not in have and Path(sp).is_file():
                    q.append({"path": sp, "name": Path(sp).stem,
                              "tpl": str(body.get("tpl") or ""),
                              "follow_paper": bool(body.get("follow_paper"))})
                    have.add(sp)
                    n += 1
            _queue_save(q)
            self._json({"ok": True, "added": n, "count": len(q)})
        elif op == "queue-remove":
            paths = {str(p) for p in (body.get("paths") or []) if p}
            try:
                i = int(body.get("index", -1))
            except (TypeError, ValueError):
                i = -1
            q = _queue_load()
            if paths:
                nq = [x for x in q if x["path"] not in paths]
            elif 0 <= i < len(q):
                nq = q[:i] + q[i + 1:]
            else:
                nq = q
            if len(nq) != len(q):
                # 显式删除（单删/多选删）允许清空——非空写空保护只管拖动/重排竞态
                _queue_save(nq, force=True)
            self._json({"ok": True, "count": len(nq)})
        elif op == "queue-clear":
            _queue_save([], force=True)
            self._json({"ok": True, "count": 0})
        elif op == "queue-set-tpl":
            try:
                i = int(body.get("index", -1))
            except (TypeError, ValueError):
                i = -1
            q = _queue_load()
            if 0 <= i < len(q):
                q[i]["tpl"] = str(body.get("tpl") or "")
                q[i]["follow_paper"] = bool(body.get("follow_paper"))
                _queue_save(q)
                self._json({"ok": True})
            else:
                self._json({"ok": False, "err": "bad index"})
        elif op == "tpl-list":
            lib = OUTBOX / "templates"
            names = [p.stem for p in sorted(lib.glob("*.json"))] if lib.exists() else []
            self._json({"ok": True, "names": ["", "默认"] + names})
        elif op == "font-preview":
            try:
                import io as _io3
                import kenjoy_common as _kc3
                from gfont import GFont as _GF
                from layout import Ctx as _Cx, draw_char as _dc
                from PIL import Image as _I3, ImageDraw as _ID3
                name = str(body.get("name") or "")
                _cfg3 = _kc3.load_config()
                fp = _kc3.find_font(name, _cfg3)
                if not fp and not name:
                    fp = _kc3.find_font(str(_cfg3.get("default_font") or ""), _cfg3)   # 默认字库回落
                if not fp:
                    raise ValueError("字库不存在")
                f = _GF(fp)
                c = _Cx(f, page_w=90, page_h=24, margin_l=0, margin_r=0, margin_t=0, margin_b=0)
                x = 3.0
                sample = f.preview_chars()
                if not sample:
                    raise ValueError("字库中没有可预览的笔画")
                for ch in sample:
                    x += _dc(c, ch, x, 16.0, 9.0)
                im = _I3.new("L", (360, 96), 255)
                dr = _ID3.Draw(im)
                for st in c.strokes:
                    pts = [(px * 4, py * 4) for px, py in st.points]
                    if len(pts) >= 2:
                        dr.line(pts, fill=0, width=2)
                bb = _io3.BytesIO()
                im.save(bb, format="PNG")
                self._json({"ok": True, "image": "data:image/png;base64," + base64.b64encode(bb.getvalue()).decode(),
                            "em": float(getattr(f, "em", 470))})
            except Exception as e:
                self._json({"ok": False, "err": str(e)[:160]})
        elif op == "fonts":
            import kenjoy_common as _kc2
            names = [""]
            for d in _kc2.font_search_dirs():
                try:
                    if d.is_dir():
                        names += [p.stem for p in sorted(d.glob("*.gfont"))]
                except Exception:
                    pass
            seen, uniq = set(), []
            for n in names:
                if n not in seen:
                    seen.add(n)
                    uniq.append(n)
            self._json({"ok": True, "names": uniq})
        elif op == "font-import":
            try:
                name = Path(str(body.get("name") or "")).name
                if not name.lower().endswith((".gfont", ".ttf", ".otf")):
                    raise ValueError("仅支持 .gfont/.ttf/.otf")
                data = str(body.get("data") or "")
                if "," in data:
                    data = data.split(",", 1)[1]
                raw = base64.b64decode(data)
                if len(raw) > 80 * 1024 * 1024:
                    raise ValueError("文件过大")
                dest = SKILL / "gcodeFonts" / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(raw)
                self._json({"ok": True, "name": Path(name).stem})
            except Exception as e:
                self._json({"ok": False, "err": str(e)[:160]})
        elif op == "tpl-del":
            name = Path(str(body.get("name") or "")).stem
            p = OUTBOX / "templates" / (name + ".json")
            if p.exists():
                p.unlink()
                self._json({"ok": True})
            else:
                self._json({"ok": False, "err": "模板不存在"})
        elif op == "tpl-save-as":
            name = re.sub(r"[^\w\u4e00-\u9fff.-]", "_", str(body.get("name") or ""))[:60].strip(". ")
            if not name:
                self._json({"ok": False, "err": "缺少名称"})
                return
            lib = OUTBOX / "templates"
            lib.mkdir(parents=True, exist_ok=True)
            # 当前表单数据（临时模板）入库——与主页「保存设计」同源，不读旧盘
            src = body.get("tpl") if isinstance(body.get("tpl"), dict) else _load_template()
            err = _valid_template(src)
            if err:
                raise ValueError(err)
            atomic_write_json(lib / (name + ".json"), src)
            self._json({"ok": True, "name": name})
        elif op == "queue-reorder":
            order = [str(p) for p in (body.get("paths") or []) if p]
            q = _queue_load()
            if len(order) != len(q) or set(order) != {x["path"] for x in q}:
                # 传入不完整清单（DOM 中途重建/丢项）——拒绝，防队列被裁空
                self._json({"ok": False, "err": "order 不完整，已忽略"})
                return
            by = {x["path"]: x for x in q}
            newq = [by.pop(p) for p in order if p in by]
            newq += [x for x in q if x["path"] in by]  # 未提及的保持原相对序排尾
            _queue_save(newq)
            self._json({"ok": True, "count": len(newq)})
        elif op == "detect-bg":
            # 背景图元素识别：检测横向下划线/框线 → 毫米坐标（生成栏位草稿用）
            try:
                data = str(body.get("image") or "")
                if "," in data:
                    data = data.split(",", 1)[1]
                raw = base64.b64decode(data)
                import io as _io
                from PIL import Image as _I
                import numpy as _np
                name = str(body.get("name") or "")
                ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
                bg_out = None
                pages_im = []
                if ext == "pdf":
                    # PDF：逐页渲染（上限 12 页）
                    import fitz
                    _doc = fitz.open(stream=raw, filetype="pdf")
                    for _i, _pg in enumerate(_doc):
                        if _i >= 12:
                            break
                        _pix = _pg.get_pixmap(dpi=150)
                        _rgb = _I.frombytes("RGB", (_pix.width, _pix.height), _pix.samples)
                        if bg_out is None:
                            bg_out = _rgb
                        pages_im.append(_rgb.convert("L"))
                    _doc.close()
                elif ext in ("doc", "docx"):
                    # doc/docx：排版渲染各页墨迹图（检测器与扫描图同一套）
                    import kenjoy_common as _kc
                    from layout import Ctx as _Ctx, layout_docx as _ld
                    import gfont as _gf
                    from PIL import ImageDraw as _ID
                    _tmp = OUTBOX / "detect-tmp"
                    _tmp.mkdir(parents=True, exist_ok=True)
                    _src = _tmp / ("src." + ext)
                    _src.write_bytes(raw)
                    _dx = _kc.ensure_docx(_src)
                    _cfg = _kc.load_config()
                    _fp = _kc.find_font(str(_cfg.get("default_font") or "blood8-2_kvenjoy_blood8.gfont"))
                    _font = _gf.GFont(str(_fp))
                    _pw = float(body.get("paper_w") or 190.0)
                    _ph = float(body.get("paper_h") or 263.0)
                    _ctx = _Ctx(_font, page_w=_pw, page_h=_ph,
                                margin_l=0, margin_r=0, margin_t=0, margin_b=0)
                    _ctx.draw_charts = True   # 矢量下划线/框线画进墨迹图（检测目标）
                    _ctx.draw_images = True
                    _res = _ld(_dx, _font, _ctx, potrace_exe=None, max_pages=12,
                               boxes=[(0, 0, _pw, _ph)], skip_first_para=True)
                    _W, _H = 1240, int(1240 * _ph / max(_pw, 1))
                    for _pi, _pgs in enumerate(_res.pages):
                        _im2 = _I.new("L", (_W, _H), 255)
                        _dr = _ID.Draw(_im2)
                        for _st in _pgs:
                            _pts = [(x / _pw * _W, y / _ph * _H) for x, y in _st.points]
                            if len(_pts) >= 2:
                                _dr.line(_pts, fill=0, width=2)
                        pages_im.append(_im2)
                    if pages_im and bg_out is None:
                        bg_out = pages_im[0].convert("RGB")
                else:
                    pages_im = [_I.open(_io.BytesIO(raw)).convert("L")]

                out = []
                for pno, im_p in enumerate(pages_im, 1):
                    pw = float(body.get("paper_w") or 190.0)
                    ph = float(body.get("paper_h") or 263.0)
                    im = im_p
                    if max(im.size) > 1600:
                        r = 1600.0 / max(im.size)
                        im = im.resize((max(1, int(im.size[0] * r)), max(1, int(im.size[1] * r))))
                    a = _np.asarray(im, dtype=_np.uint8)
                    H, W = a.shape
                    # 大津阈值
                    hist = _np.bincount(a.ravel(), minlength=256).astype(_np.float64)
                    w0 = _np.cumsum(hist)
                    w1 = w0[-1] - w0
                    mids = _np.arange(256)
                    s0 = _np.cumsum(hist * mids)
                    with _np.errstate(divide="ignore", invalid="ignore"):
                        mu0 = s0 / w0
                        mu1 = (s0[-1] - s0) / w1
                        sb = w0 * w1 * (mu0 - mu1) ** 2
                    thr = int(_np.nanargmax(sb))
                    dark = a <= thr
                    min_len = max(12, int(W * 0.04))
                    segs = []
                    for y in range(2, H - 2):
                        row = dark[y].astype(_np.int8)
                        d1 = _np.diff(_np.concatenate(([0], row, [0])))
                        starts = _np.flatnonzero(d1 == 1)
                        ends = _np.flatnonzero(d1 == -1)
                        for s, e in zip(starts, ends):
                            if e - s >= min_len:
                                up = int(dark[y - 2, s:e].sum())
                                dn = int(dark[y + 2, s:e].sum())
                                if up < (e - s) * 0.5 and dn < (e - s) * 0.5:
                                    segs.append((y, int(s), int(e)))
                    # 合并相邻行重叠段（线宽 2~5px 成线）
                    lines = []
                    for y, s, e in segs:
                        hit = None
                        for L in lines:
                            if abs(L["y"] - y) <= 4 and s < L["e"] and e > L["s"]:
                                hit = L
                                break
                        if hit:
                            hit["y"] = (hit["y"] * hit["n"] + y) / (hit["n"] + 1)
                            hit["n"] += 1
                            hit["s"], hit["e"] = min(hit["s"], s), max(hit["e"], e)
                        else:
                            lines.append({"y": float(y), "s": s, "e": e, "n": 1})
                    for L in sorted(lines, key=lambda L: (L["y"], L["s"])):
                        out.append({"x": round(L["s"] * pw / W, 2),
                                    "y": round(min(L["y"] * ph / H, ph - 1), 2),
                                    "w": round((L["e"] - L["s"]) * pw / W, 2),
                                    "page": pno})
                resp = {"ok": True, "lines": out}
                if bg_out is not None:
                    _bb = _io.BytesIO()
                    bg_out.save(_bb, format="PNG")
                    resp["bg_image"] = "data:image/png;base64," + base64.b64encode(_bb.getvalue()).decode()
                self._json(resp)
            except Exception as e:
                self._json({"ok": False, "err": str(e)[:200]})
        elif op == "save-machine":
            # 机器预设失焦确认后自动保存：只并入机器键，不覆盖表单里未保存的设计改动
            keys = ("offset_x", "offset_y", "tilt_x", "tilt_y", "z_mesh", "park_x", "park_y",
                    "dot_x", "dot_y", "z_on", "z_off", "feed", "travel", "verify_dot")
            try:
                td = _load_template()
                for k in keys:
                    if k in body:
                        td[k] = body[k]
                err = _valid_template(td)
                if err:
                    self._json({"ok": False, "err": err})
                    return
                _save_template(td)
                self._json({"ok": True})
            except Exception as e:
                self._json({"ok": False, "err": str(e)[:200]})
        elif op == "save-offset":
            ox, oy = body.get("ox") or "0", body.get("oy") or "0"
            r = subprocess.run([sys.executable, "-u", str(CALIBRATE),
                                "--template", str(TEMPLATE), "--set-offset", str(ox), str(oy)],
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=30)
            self._json({"ok": r.returncode == 0, "err": r.stderr.strip()[:200] or None})
        elif op == "paper-init":
            self._json(with_presets(body))
        elif op == "save-paper":
            # 仅保存纸张版式，避免顺带覆盖未确认的机器参数或用户字库。
            td = _load_template()
            td.update(paper_fields(body), paper_profile=body["paper_profile"],
                      paper_profiles=body["paper_profiles"])
            err = _valid_template(td)
            if err:
                self._json({"ok": False, "err": err})
            else:
                _save_template(td)
                self._json({"ok": True})
        elif op == "template":
            err = _valid_template(body)
            if err:
                self._json({"ok": False, "err": err})
            else:
                _save_template(body)
                self._json({"ok": True})
        elif op == "pause":
            grbl.request_pause()
            self._json({"ok": True})
        elif op == "stop":
            grbl.request_stop()
            self._json({"ok": True})
        else:
            self._json({"ok": False, "err": "unknown op"}, 404)


if __name__ == "__main__":
    print(f"写字机誊抄控制台：http://{HOST}:{PORT}   （Ctrl+C 或关闭窗口=退出服务）")
    if os.environ.get("KENJOY_OPEN_BROWSER") == "1":
        import webbrowser
        threading.Timer(1.2, lambda: webbrowser.open(f"http://{HOST}:{PORT}")).start()
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()

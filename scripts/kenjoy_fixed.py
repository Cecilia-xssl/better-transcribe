"""在本机只读导出 Word 版面，按文件内容缓存。原文和正在编辑的 Word 窗口均不写入。"""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
import subprocess
import tempfile

import kenjoy_common as kc


def _word_pdf(src: Path, target: Path) -> None:
    import win32com.client

    word = win32com.client.DispatchEx("Word.Application")
    try:
        word.Visible = False
        word.DisplayAlerts = 0
        word.AutomationSecurity = 3  # msoAutomationSecurityForceDisable
        doc = word.Documents.Open(str(src), ReadOnly=True, AddToRecentFiles=False,
                                  Visible=False, ConfirmConversions=False)
        try:
            doc.ExportAsFixedFormat(str(target), 17, OpenAfterExport=False,
                                    IncludeDocProps=False, DocStructureTags=False,
                                    BitmapMissingFonts=False)
        finally:
            doc.Close(0)
    finally:
        word.Quit(0)


def _export_pdf(src: Path, target: Path) -> None:
    try:
        _word_pdf(src, target)
    except Exception as exc:
        soffice = kc._find_soffice()
        if not soffice:
            raise RuntimeError("无法导出原版式，请安装 Word 和 pywin32 或 LibreOffice，"
                               "也可选择「重新排版」") from exc
        print("  Word 不可用，改用 LibreOffice 导出，请核对分页。")
        profile = (target.parent / "lo-profile").as_uri()
        subprocess.run([str(soffice), f"-env:UserInstallation={profile}", "--headless",
                        "--convert-to", "pdf", "--outdir", str(target.parent), str(src)],
                       check=True, timeout=120, capture_output=True)


def fixed_pdf(source: Path, cache: Path | None = None) -> Path:
    if source.suffix.lower() == ".pdf":
        return source
    if source.suffix.lower() not in (".doc", ".docx"):
        raise ValueError("原版式仅支持 Word 和 PDF")
    data = source.read_bytes()
    cache = (cache or kc.outbox_root() / "fixed-cache").resolve()
    cache.mkdir(parents=True, exist_ok=True)
    result = cache / (sha256(data).hexdigest() + ".pdf")
    if result.is_file() and result.stat().st_size:
        return result
    with tempfile.TemporaryDirectory(dir=cache, ignore_cleanup_errors=True) as tmp:
        copy = Path(tmp) / ("source" + source.suffix.lower())
        copy.write_bytes(data)
        target = copy.with_suffix(".pdf")
        _export_pdf(copy, target)
        if not target.is_file() or not target.stat().st_size:
            raise RuntimeError("原版式导出失败，请检查本机 Word 或选择「重新排版」")
        target.replace(result)
    return result

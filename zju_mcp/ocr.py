"""Optional OCR for image-only PDF pages (classroom slide screenshots), via RapidOCR (PP-OCR models on ONNX Runtime).

Install with `pip install 'zju-mcp[ocr]'`. Without it, pages that have no text layer are reported as such.
ZJU_OCR=0 disables OCR; ZJU_OCR_THREADS (default 4) caps the ONNX Runtime threads.
"""

import os
import re
import subprocess
from threading import Lock

MIN_SCORE = 0.6
# Window chrome captured with the slide: PowerPoint ribbon/status bar, browser tabs and address bar, taskbar.
UI_WORDS = {
    "文件", "开始", "插入", "设计", "切换", "动画", "幻灯片放映", "审阅", "市阅", "视图", "帮助", "共享", "登录",
    "备注", "批注", "告诉我你想要做什么", "设为默认", "≡ Menu", "On this page", "On this page>",
}
UI_PARTS = ("PowerPoint", "PowerP", "Google Chrome", "Chrome 可用", "默认浏览器", "幻灯片第", "Fundamentals of E")
NUMERIC = re.compile(r"^[\d\s.,:：/%+\-−–—]+$")
DOMAIN = re.compile(r"(?i)\b[\w-]+\.(?:com|io|cn|org|net|edu|html?|pdf|pptx?)\b")
CJK = re.compile(r"[\u3400-\u9fff]")


def keep_line(text: str, score: float | None = None) -> bool:
    """Drop OCR noise: low confidence, window chrome, page numbers/clock/zoom, lone 1–2 character labels."""
    t = " ".join(str(text).split())
    if not t or (score is not None and score < MIN_SCORE):
        return False
    if t in UI_WORDS or any(part in t for part in UI_PARTS):
        return False
    if NUMERIC.match(t) or DOMAIN.search(t) or t.endswith(("..", "…")):
        return False
    if len(t) <= 2 and not (len(t) == 2 and all(CJK.match(c) for c in t)):
        return False  # circuit labels (R, C1, gs), single glyphs (★, 十, 日)
    return True


def clean_text(text: str) -> str:
    """Text-only version of the filter, for OCR text stored before scores were kept."""
    return "\n".join(line.strip() for line in str(text).splitlines() if keep_line(line))


_lock = Lock()
_engine = None
_failed = False


def enabled() -> bool:
    if os.environ.get("ZJU_OCR", "1") == "0" or _failed:
        return False
    try:
        import rapidocr  # noqa: F401
    except ImportError:
        return False
    return True


def _get_engine():
    global _engine, _failed
    if _engine is None:
        from rapidocr import RapidOCR

        threads = int(os.environ.get("ZJU_OCR_THREADS", "4"))
        try:
            _engine = RapidOCR(params={"EngineConfig.onnxruntime.intra_op_num_threads": threads})
        except Exception:
            try:
                _engine = RapidOCR()
            except Exception:
                _failed = True
                raise
    return _engine


def ocr_png(data: bytes) -> str:
    with _lock:  # one model instance; ONNX Runtime already uses several threads per call
        result = _get_engine()(data)
    lines = list(getattr(result, "txts", None) or [])
    scores = list(getattr(result, "scores", None) or [None] * len(lines))
    return "\n".join(" ".join(t.split()) for t, sc in zip(lines, scores) if keep_line(t, sc))


def ocr_pdf_page(pdf, page: int, dpi: int = 110) -> str:
    raw = subprocess.run(
        ["pdftoppm", "-png", "-singlefile", "-r", str(dpi), "-f", str(page), "-l", str(page), str(pdf)],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=60,
    ).stdout
    return ocr_png(raw)

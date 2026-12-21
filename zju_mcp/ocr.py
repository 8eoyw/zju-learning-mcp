"""Optional OCR for image-only PDF pages (classroom slide screenshots), via RapidOCR (PP-OCR models on ONNX Runtime).

Install with `pip install 'zju-mcp[ocr]'`. Without it, pages that have no text layer are reported as such.
ZJU_OCR=0 disables OCR; ZJU_OCR_THREADS (default 4) caps the ONNX Runtime threads.
"""

import os
import subprocess
from threading import Lock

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
    return "\n".join(line.strip() for line in lines if line and line.strip())


def ocr_pdf_page(pdf, page: int, dpi: int = 110) -> str:
    raw = subprocess.run(
        ["pdftoppm", "-png", "-singlefile", "-r", str(dpi), "-f", str(page), "-l", str(page), str(pdf)],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=60,
    ).stdout
    return ocr_png(raw)

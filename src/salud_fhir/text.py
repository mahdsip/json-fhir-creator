"""Text extraction: text layer first (pdftotext), OCR (tesseract) for scans and images."""
from __future__ import annotations

import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

Runner = Callable[[list[str]], subprocess.CompletedProcess]
MIN_CHARS_PER_PAGE = 40


class OcrUnavailable(RuntimeError):
    """The document needs OCR but tesseract (or its language data) is not installed."""


@dataclass(frozen=True)
class TextResult:
    text: str
    method: str  # "text" | "pdftotext" | "ocr"


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=1800, check=False)


def ocr_available(lang: str, runner: Runner = _run, which=shutil.which) -> bool:
    if not which("tesseract"):
        return False
    out = runner(["tesseract", "--list-langs"])
    return lang in out.stdout.split()


def _ocr_image(path: Path, lang: str, runner: Runner) -> str:
    res = runner(["tesseract", str(path), "stdout", "-l", lang])
    if res.returncode != 0:
        raise RuntimeError("tesseract failed")
    return res.stdout


def extract_text(path: Path, lang: str = "spa", runner: Runner = _run, which=shutil.which) -> TextResult:
    ext = path.suffix.lower().lstrip(".")
    if ext in ("txt", "md"):
        return TextResult(path.read_text(encoding="utf-8", errors="replace"), "text")

    if ext == "pdf":
        res = runner(["pdftotext", "-layout", str(path), "-"])
        text = res.stdout if res.returncode == 0 else ""
        pages = max(1, text.count("\f"))
        if len(text.strip()) >= MIN_CHARS_PER_PAGE * pages:
            return TextResult(text, "pdftotext")
        # scanned PDF: render pages and OCR them
        if not ocr_available(lang, runner, which) or not which("pdftoppm"):
            raise OcrUnavailable("pdf sin capa de texto")
        with tempfile.TemporaryDirectory(prefix="salud-fhir-") as tmp:
            res = runner(["pdftoppm", "-r", "200", "-png", str(path), str(Path(tmp) / "p")])
            if res.returncode != 0:
                raise RuntimeError("pdftoppm failed")
            parts = [_ocr_image(p, lang, runner) for p in sorted(Path(tmp).glob("p*.png"))]
        return TextResult("\f".join(parts), "ocr")

    if ext in ("jpg", "jpeg", "png", "tif", "tiff"):
        if not ocr_available(lang, runner, which):
            raise OcrUnavailable("imagen: requiere OCR")
        return TextResult(_ocr_image(path, lang, runner), "ocr")

    raise RuntimeError(f"extensión no soportada: {ext}")

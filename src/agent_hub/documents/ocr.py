"""Tesseract OCR for scanned PDF pages and images. CPU-bound: call in a thread."""

from __future__ import annotations

import io
import shutil
from dataclasses import dataclass
from typing import Any

from agent_hub.documents.extract import PDFIUM_LOCK, DocumentError
from agent_hub.documents.filetypes import Kind

RENDER_DPI = 300
MAX_OCR_PAGES = 30
MAX_PIXELS = 40_000_000


@dataclass
class OcrPage:
    n: int
    text: str
    confidence: float  # mean word confidence 0-100; 0 when nothing was recognised
    png: bytes | None = None  # the rendered page, kept only when it may go to the vision fallback


def available() -> bool:
    return shutil.which("tesseract") is not None


def page_images(data: bytes, kind: Kind, pages: list[int]) -> list[tuple[int, Any]]:
    """``(page number, PIL image)`` for the requested 1-based pages."""
    from PIL import Image

    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    wanted = sorted(set(pages))[:MAX_OCR_PAGES]
    if kind == "image":
        try:
            image = Image.open(io.BytesIO(data))
            image.load()
        except Exception as exc:
            raise DocumentError("DOCUMENT_INVALID", f"Could not open the image: {exc}") from exc
        return [(1, image.convert("RGB"))]
    if kind != "pdf":
        raise DocumentError("UNSUPPORTED_TYPE", "OCR works on PDFs and images only.")
    import pypdfium2 as pdfium

    with PDFIUM_LOCK:
        pdf = pdfium.PdfDocument(data)
        try:
            images = []
            for n in wanted:
                if 1 <= n <= len(pdf):
                    page = pdf[n - 1]
                    images.append((n, page.render(scale=RENDER_DPI / 72).to_pil().convert("RGB")))
                    page.close()
            return images
        finally:
            pdf.close()


def recognise(image: Any, *, lang: str = "eng") -> tuple[str, float]:
    import pytesseract

    data = pytesseract.image_to_data(image, lang=lang, output_type=pytesseract.Output.DICT)
    lines: dict[tuple[int, int, int], list[str]] = {}
    confidences: list[float] = []
    for i, word in enumerate(data["text"]):
        word = (word or "").strip()
        conf = float(data["conf"][i])
        if not word or conf < 0:
            continue
        confidences.append(conf)
        key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
        lines.setdefault(key, []).append(word)
    text = "\n".join(" ".join(words) for _, words in sorted(lines.items()))
    return text, (sum(confidences) / len(confidences)) if confidences else 0.0


def ocr(data: bytes, kind: Kind, pages: list[int], *, lang: str, min_confidence: float) -> list[OcrPage]:
    if not available():
        raise DocumentError("OCR_UNAVAILABLE", "The tesseract binary is not installed on the tool executor.")
    results = []
    for n, image in page_images(data, kind, pages):
        text, confidence = recognise(image, lang=lang)
        png = None
        if confidence < min_confidence:
            buffer = io.BytesIO()
            image.save(buffer, format="PNG", optimize=True)
            png = buffer.getvalue()
        results.append(OcrPage(n=n, text=text, confidence=round(confidence, 1), png=png))
    return results

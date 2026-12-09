"""Pull text out of a PDF: the front pages (title page, abstract) and the last pages.

Born-digital PDFs have a text layer and are read directly with PyMuPDF.
Scanned PDFs (images only) are OCR'd with Tesseract when it is installed.
"""
from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path

import pymupdf

pymupdf.TOOLS.mupdf_display_errors(False)


@dataclass
class Span:
    text: str
    size: float
    bold: bool
    y: float


@dataclass
class PdfContent:
    path: Path
    page_count: int = 0
    pages: list[str] = field(default_factory=list)      # text of the pages we read, in order
    page_numbers: list[int] = field(default_factory=list)
    first_page_spans: list[Span] = field(default_factory=list)
    meta: dict = field(default_factory=dict)              # embedded PDF metadata (title/author/...)
    is_scanned: bool = False
    ocr_used: bool = False
    error: str = ""

    @property
    def front_text(self) -> str:
        """Text of the front pages only (where title, author and abstract live)."""
        out = [t for t, n in zip(self.pages, self.page_numbers) if n < 8]
        return "\n\n".join(out)

    @property
    def all_text(self) -> str:
        return "\n\n".join(
            f"--- page {n + 1} ---\n{t}" for t, n in zip(self.pages, self.page_numbers)
        )


def tesseract_available() -> bool:
    return shutil.which("tesseract") is not None


def _page_text(page, use_ocr: bool) -> tuple[str, bool]:
    text = page.get_text("text", sort=True)
    if len(text.strip()) >= 50 or not use_ocr:
        return text, False
    try:
        tp = page.get_textpage_ocr(dpi=300, full=True, language="eng")
        return page.get_text("text", textpage=tp, sort=True), True
    except Exception:
        return text, False


def _first_page_spans(page) -> list[Span]:
    spans: list[Span] = []
    try:
        data = page.get_text("dict")
    except Exception:
        return spans
    for block in data.get("blocks", []):
        for line in block.get("lines", []):
            for s in line.get("spans", []):
                t = s.get("text", "").strip()
                if t:
                    spans.append(Span(t, round(s.get("size", 0), 1),
                                      bool(s.get("flags", 0) & 16), line["bbox"][1]))
    return spans


def extract(path: Path, front_pages: int = 6, back_pages: int = 2) -> PdfContent:
    content = PdfContent(path=path)
    try:
        doc = pymupdf.open(path)
    except Exception:  # corrupt or not really a PDF
        content.error = "Could not open PDF: the file is damaged or is not a real PDF"
        return content

    with doc:
        if doc.needs_pass:
            content.error = "PDF is password-protected"
            return content
        content.page_count = doc.page_count
        content.meta = {k: (v or "").strip() for k, v in (doc.metadata or {}).items()}
        if doc.page_count == 0:
            content.error = "PDF has no pages"
            return content

        wanted = list(range(min(front_pages, doc.page_count)))
        for n in range(max(doc.page_count - back_pages, 0), doc.page_count):
            if n not in wanted:
                wanted.append(n)

        # Scanned check: almost no text layer on the first pages.
        sample = "".join(doc[n].get_text("text") for n in wanted[:3])
        content.is_scanned = len(sample.strip()) < 100
        use_ocr = content.is_scanned and tesseract_available()

        for n in wanted:
            text, ocr = _page_text(doc[n], use_ocr)
            content.ocr_used |= ocr
            content.pages.append(text)
            content.page_numbers.append(n)
        if not content.is_scanned:
            content.first_page_spans = _first_page_spans(doc[0])

    if content.is_scanned and not content.ocr_used:
        content.error = "Scanned PDF with no text layer; install Tesseract OCR to read it"
    return content

"""Metadata batch pipeline: PDFs in -> one metadata row per PDF -> filled Excel template out."""
from __future__ import annotations

import io
import time
import zipfile
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Callable

import yaml
from openpyxl import load_workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font, PatternFill

from . import pdf_text, postprocess, rules
from .llm import AIError, Extractor

HERE = Path(__file__).resolve().parent
YELLOW = PatternFill("solid", fgColor="FFF2A8")
RED = PatternFill("solid", fgColor="F8C8C8")
MAX_UNZIPPED_BYTES = 5 * 1024**3


def load_config(path: Path | str = HERE / "config.yaml") -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def fill_placeholders(batch: dict) -> dict:
    month = date.today().strftime("%b %Y")
    return {k: (v.replace("{month_year}", month) if isinstance(v, str) else v) for k, v in batch.items()}


@dataclass
class Record:
    filename: str
    values: dict = field(default_factory=dict)       # internal field -> value
    flags: dict = field(default_factory=dict)        # internal field -> reason
    method: str = ""
    pages: int = 0
    scanned: bool = False
    ocr: bool = False
    seconds: float = 0.0
    error: str = ""

    @property
    def status(self) -> str:
        return "ERROR" if self.method == "failed" else ("CHECK" if self.flags else "OK")

    def to_dict(self) -> dict:
        return dict(asdict(self), status=self.status)

    @classmethod
    def from_dict(cls, d: dict) -> "Record":
        d = {k: v for k, v in d.items() if k != "status"}
        return cls(**d)


# ---------------------------------------------------------------- unzip
def unzip_pdfs(zip_path: Path, dest: Path) -> tuple[list[Path], list[str]]:
    """Extract the PDFs from a zip safely. Returns (pdf paths, names of skipped entries)."""
    pdfs, skipped = [], []
    with zipfile.ZipFile(zip_path) as zf:
        if sum(i.file_size for i in zf.infolist()) > MAX_UNZIPPED_BYTES:
            raise ValueError("Zip expands to more than 5 GB; split it into smaller uploads.")
        for info in zf.infolist():
            name = info.filename
            base = Path(name).name
            if info.is_dir() or "__MACOSX" in name or base.startswith(("._", "~$")):
                continue
            if not base.lower().endswith(".pdf"):
                skipped.append(name)
                continue
            target = (dest / name).resolve()
            if not str(target).startswith(str(dest.resolve())):  # zip-slip guard
                skipped.append(name)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as out:
                while chunk := src.read(1 << 20):
                    out.write(chunk)
            pdfs.append(target)
    return pdfs, skipped


# ---------------------------------------------------------------- one PDF
def process_pdf(path: Path, cfg: dict, ai: Extractor | None, display_name: str | None = None) -> Record:
    start = time.perf_counter()
    rec = Record(filename=display_name or path.name)
    content = pdf_text.extract(path, cfg["pdf"]["front_pages"], cfg["pdf"]["back_pages"])
    rec.pages, rec.scanned, rec.ocr = content.page_count, content.is_scanned, content.ocr_used
    if content.error and not content.pages:
        rec.error, rec.method = content.error, "failed"
        rec.flags = {"title": content.error}
        rec.seconds = time.perf_counter() - start
        return rec
    rec.error = content.error

    rule_vals = rules.extract(content)
    ai_vals = None
    rec.method = "rules"
    if ai and len("".join(content.pages).strip()) >= 50:
        try:
            ai_vals = ai.extract(content.all_text, rec.filename, types=cfg["types"],
                                 field_rules=cfg["field_rules"], max_chars=cfg["ai"]["max_chars"])
            rec.method = f"AI: {ai.label} + rules"
        except AIError as e:
            rec.error = (rec.error + "; " if rec.error else "") + f"AI failed, used rules: {e}"

    rec.values, rec.flags = postprocess.merge(rule_vals, ai_vals, content, cfg["types"])
    if rec.method == "rules":
        for f in ("creators", "contributors", "publisher"):  # rule guesses for these are weaker
            if rec.values.get(f) and f not in rec.flags:
                rec.flags[f] = "rules-only guess"
    if rec.ocr:
        rec.flags.setdefault("title", "read with OCR - check spelling")
    rec.seconds = time.perf_counter() - start
    return rec


# ---------------------------------------------------------------- Excel
def to_row(rec: Record, headers: list[str], cfg: dict, batch: dict) -> tuple[list, dict[str, str]]:
    """Returns (row values in header order, {column: flag reason})."""
    sep = cfg["multi_value_separator"]
    row, col_flags = [], {}
    pdf_uri = rec.values.get("license_uri", "")
    use_pdf_license = bool(cfg.get("prefer_license_from_pdf") and pdf_uri
                           and pdf_uri.rstrip("/") != (batch.get("dc.rights.uri") or "").rstrip("/"))
    for col in headers:
        source = cfg["columns"].get(col, "batch")
        default = batch.get(col, "")
        if source == "file.name":
            val = rec.filename
        elif source.startswith("extracted."):
            key = source.split(".", 1)[1]
            val = rec.values.get(key, "")
            if isinstance(val, list):
                val = sep.join(val)
            val = val or default
            if key in rec.flags:
                col_flags[col] = rec.flags[key]
        elif source == "license.text":
            val = rec.values.get("license_name") if use_pdf_license else default
            if use_pdf_license:
                col_flags[col] = f"PDF states {rec.values.get('license_name') or pdf_uri}, not the batch default"
        elif source == "license.uri":
            val = pdf_uri if use_pdf_license else default
        else:
            val = default
        row.append(val or None)
    return row, col_flags


def write_excel(records: list[Record], cfg: dict, batch: dict, skipped: list[str]) -> bytes:
    batch = fill_placeholders(batch)
    wb = load_workbook(HERE / cfg["template"])
    ws = wb.worksheets[0]
    headers = [c.value for c in ws[1] if c.value]
    if ws.max_row > 1:
        ws.delete_rows(2, ws.max_row)
    extra = ["review_status", "review_notes", "extraction_method"]
    for i, name in enumerate(extra):
        ws.cell(row=1, column=len(headers) + 1 + i, value=name).font = Font(bold=True, color="7F7F7F")

    for r, rec in enumerate(records, start=2):
        row, col_flags = to_row(rec, headers, cfg, batch)
        for c, val in enumerate(row, start=1):
            cell = ws.cell(row=r, column=c, value=val)
            cell.alignment = Alignment(wrap_text=False, vertical="top")
            if headers[c - 1] in col_flags:
                cell.fill = RED if rec.method == "failed" else YELLOW
                cell.comment = Comment(col_flags[headers[c - 1]], "metadata tool")
        notes = [f"{col}: {why}" for col, why in col_flags.items()]
        if rec.error:
            notes.insert(0, rec.error)
        base = len(headers)
        ws.cell(row=r, column=base + 1, value="ERROR" if rec.method == "failed" else ("CHECK" if col_flags else "OK"))
        ws.cell(row=r, column=base + 2, value=" | ".join(notes) or None)
        ws.cell(row=r, column=base + 3, value=rec.method)
    ws.freeze_panes = "B2"

    log = wb.create_sheet("Processing log")
    log.append(["filename", "status", "method", "pages", "scanned", "ocr_used", "seconds", "notes"])
    for cell in log[1]:
        cell.font = Font(bold=True)
    for rec in records:
        log.append([rec.filename, rec.status, rec.method, rec.pages, rec.scanned, rec.ocr,
                    round(rec.seconds, 1), rec.error or None])
    for name in skipped:
        log.append([name, "SKIPPED", "", None, None, None, None, "not a PDF"])
    for col, width in zip("ABCDEFGH", (40, 10, 26, 8, 9, 9, 9, 80)):
        log.column_dimensions[col].width = width

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def run(items: list[tuple[Path, str]], cfg: dict, ai: Extractor | None,
        progress: Callable[[int, int, str], None] | None = None) -> list[Record]:
    """items: (pdf path, name to put in the filename column). One file at a time,
    so the AI is never asked two things at once; one bad file never stops the batch."""
    records = []
    for i, (path, name) in enumerate(items, 1):
        if progress:
            progress(i, len(items), name)
        try:
            records.append(process_pdf(path, cfg, ai, name))
        except Exception as e:
            records.append(Record(filename=name, method="failed", error=f"Unexpected error: {e}"[:300],
                                  flags={"title": "processing failed"}))
    return records

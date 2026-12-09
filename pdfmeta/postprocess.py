"""Combine rule-based and AI results, normalise formats, and flag anything a person should check."""
from __future__ import annotations

import re
from datetime import date, datetime

from .llm import ExtractedMetadata
from .pdf_text import PdfContent
from .rules import MONTHS, to_last_first

FIELDS = ["title", "creators", "contributors", "date", "abstract", "publisher", "is_part_of",
          "type", "language", "license_name", "license_uri"]
REQUIRED = ["title", "creators", "date", "abstract", "type"]

TYPE_SYNONYMS = {
    "article": "Journal Article", "journal article": "Journal Article", "research article": "Journal Article",
    "master's thesis": "Thesis", "masters thesis": "Thesis", "honors thesis": "Thesis",
    "doctoral dissertation": "Dissertation", "phd dissertation": "Dissertation",
    "conference": "Conference Paper", "proceedings": "Conference Paper", "chapter": "Book Chapter",
    "technical report": "Report",
}


def _words(s: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", (s or "").lower())


def found_in_text(value: str, text_words: set[str], threshold: float = 0.8) -> bool:
    w = [x for x in _words(value) if len(x) > 2]
    if not w:
        return False
    return sum(x in text_words for x in w) / len(w) >= threshold


def normalize_date(value: str) -> str:
    v = (value or "").strip()
    if not v:
        return ""
    if re.fullmatch(r"\d{4}(-\d{2}(-\d{2})?)?", v):
        return v
    for fmt in ("%m/%d/%Y", "%d/%m/%Y", "%B %d, %Y", "%B %d %Y", "%d %B %Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(v, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    m = re.search(r"(" + "|".join(MONTHS) + r")\w*\.?,?\s+((?:18|19|20)\d{2})", v, re.I)
    if m:
        return f"{m.group(2)}-{MONTHS.index(m.group(1).lower()) + 1:02d}"
    m = re.search(r"\b((?:18|19|20)\d{2})\b", v)
    return m.group(1) if m else ""


def normalize_type(value: str, types: list[str]) -> str:
    v = (value or "").strip()
    for t in types:
        if v.lower() == t.lower():
            return t
    mapped = TYPE_SYNONYMS.get(v.lower())
    if mapped in types:
        return mapped
    for key, t in TYPE_SYNONYMS.items():
        if key in v.lower() and t in types:
            return t
    return ""


def _empty(v) -> bool:
    return v in ("", None, []) or (isinstance(v, list) and not any(v))


def merge(rule: dict, ai: ExtractedMetadata | None, content: PdfContent, types: list[str]
          ) -> tuple[dict, dict[str, str]]:
    """Returns (values, flags). flags maps field -> reason it needs human review."""
    # Re-join words hyphenated across line breaks ("tech-\nnology") before comparing.
    full_text = re.sub(r"(\w)-\s*\n\s*(\w)", r"\1\2", content.all_text)
    joined_words = " ".join(_words(full_text))
    text_words = set(joined_words.split())
    values: dict = {}
    flags: dict[str, str] = {}
    conf = ai.confidence if ai else {}

    for f in FIELDS:
        ai_val = getattr(ai, f) if ai else None
        rule_val = rule.get(f)
        if not _empty(ai_val):
            values[f] = ai_val
            if conf.get(f) == "low":
                flags[f] = "AI was unsure"
        else:
            values[f] = rule_val if rule_val is not None else ""

    # --- normalise + validate -------------------------------------------------
    values["creators"] = [to_last_first(n) for n in values["creators"] if n.strip()]
    values["contributors"] = [to_last_first(n) for n in values["contributors"] if n.strip()]
    for f in ("creators", "contributors"):
        missing = [n for n in values[f] if n.split(",")[0].lower() not in text_words]
        if missing and content.all_text:
            flags[f] = "name not found in PDF text: " + "; ".join(missing)

    values["title"] = re.sub(r"\s+", " ", values["title"] or "").strip()
    if values["title"] and content.all_text and not found_in_text(values["title"], text_words):
        flags["title"] = "title not found in PDF text"

    values["date"] = normalize_date(values["date"])
    if values["date"]:
        year = int(values["date"][:4])
        if not 1800 <= year <= date.today().year + 1:
            flags["date"] = f"implausible year {year}"

    values["type"] = normalize_type(values["type"], types) or (rule.get("type") or "")
    if ai and ai.type and not normalize_type(ai.type, types):
        flags["type"] = f"AI suggested '{ai.type}', not in the allowed list"

    abstract = re.sub(r"\s+", " ", values["abstract"] or "").strip()
    values["abstract"] = abstract
    if abstract:
        head = " ".join(_words(abstract)[:12])
        verbatim = head in joined_words
        if not verbatim:
            flags["abstract"] = ("written by AI (no abstract found in PDF)" if ai and not ai.abstract_is_verbatim
                                 else "abstract text not found word-for-word in PDF")

    for f in REQUIRED:
        if _empty(values[f]):
            flags.setdefault(f, "not found")
    return values, flags

"""Rule-based extraction: no AI, no internet. Works on every machine.

These heuristics handle common thesis/dissertation title pages and journal
articles. They are the fallback when the local AI model is not available, and
a cross-check on the AI's answers when it is.
"""
from __future__ import annotations

import re
from collections import Counter

from .pdf_text import PdfContent

MONTHS = ("january february march april may june july august september october "
          "november december").split()
MONTH_RE = r"(January|February|March|April|May|June|July|August|September|October|November|December)"

LICENSES = [
    (r"creativecommons\.org/licenses/by-nc-nd/4\.0|CC BY-NC-ND 4\.0", "CC BY-NC-ND 4.0",
     "https://creativecommons.org/licenses/by-nc-nd/4.0/"),
    (r"creativecommons\.org/licenses/by-nc-sa/4\.0|CC BY-NC-SA 4\.0", "CC BY-NC-SA 4.0",
     "https://creativecommons.org/licenses/by-nc-sa/4.0/"),
    (r"creativecommons\.org/licenses/by-nc/4\.0|CC BY-NC 4\.0", "CC BY-NC 4.0",
     "https://creativecommons.org/licenses/by-nc/4.0/"),
    (r"creativecommons\.org/licenses/by-sa/4\.0|CC BY-SA 4\.0", "CC BY-SA 4.0",
     "https://creativecommons.org/licenses/by-sa/4.0/"),
    (r"creativecommons\.org/licenses/by/4\.0|CC BY 4\.0", "CC BY 4.0",
     "https://creativecommons.org/licenses/by/4.0/"),
    (r"creativecommons\.org/publicdomain/zero|CC0", "CC0 1.0",
     "https://creativecommons.org/publicdomain/zero/1.0/"),
]

STOPWORDS = {
    "English": {"the", "and", "of", "to", "in", "is", "that", "for", "with", "this"},
    "Spanish": {"el", "la", "de", "que", "y", "en", "los", "las", "por", "una"},
    "French": {"le", "la", "les", "de", "et", "des", "est", "une", "pour", "dans"},
    "German": {"der", "die", "und", "das", "ist", "nicht", "mit", "von", "den", "eine"},
    "Portuguese": {"o", "a", "de", "que", "e", "do", "da", "em", "os", "uma", "não"},
}

BAD_META_TITLES = re.compile(r"^(microsoft word|untitled|document\d*|slide \d+)|\.(docx?|pdf|tex)$", re.I)
# Names stay on one line ([ 	] not \s) so we never swallow the next line's label.
NAME_RE = r"[A-Z][A-Za-z'\-\.]+(?:[ 	]+[A-Z][A-Za-z'\-\.]*\.?)*[ 	]+[A-Z][A-Za-z'\-]+(?:,?[ 	]+(?:Jr|Sr|II|III|IV)\.?)?"


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def to_last_first(name: str) -> str:
    """'Jane Q. Smith' -> 'Smith, Jane Q.' (leaves 'Smith, Jane' alone)."""
    name = _clean(re.sub(r"\b(Dr|Prof|Professor|Mr|Ms|Mrs)\.?\s+", "", name))
    name = re.sub(r",?\s*(Ph\.?D\.?|M\.?D\.?|M\.?S\.?|MBA)\.?$", "", name).strip(" ,")
    if not name or "," in name:
        return name
    suffix = ""
    m = re.search(r"\s+(Jr\.?|Sr\.?|II|III|IV)$", name)
    if m:
        suffix, name = m.group(1), name[: m.start()]
    parts = name.split()
    if len(parts) < 2:
        return name
    last_first = f"{parts[-1]}, {' '.join(parts[:-1])}"
    return f"{last_first}, {suffix}" if suffix else last_first


def guess_title(c: PdfContent) -> str:
    meta = _clean(c.meta.get("title", ""))
    if len(meta) > 15 and not BAD_META_TITLES.search(meta):
        return meta
    spans = [s for s in c.first_page_spans if len(s.text) > 2 and not re.fullmatch(r"[\d\W]+", s.text)]
    if not spans:
        return ""
    sizes = sorted({s.size for s in spans}, reverse=True)
    for size in sizes[:3]:
        lines = [s for s in spans if abs(s.size - size) < 0.6]
        text = _clean(" ".join(s.text for s in sorted(lines, key=lambda s: s.y)))
        # Skip running heads like a journal name in tiny-but-largest boxes
        if 10 <= len(text) <= 400 and not re.search(r"journal|volume|issn|doi", text, re.I):
            return text
    return ""


def guess_type(text: str) -> str:
    head = text[:6000].lower()
    if "dissertation" in head or "doctor of philosophy" in head:
        return "Dissertation"
    if re.search(r"\bthesis\b|master of (science|arts)", head):
        return "Thesis"
    if re.search(r"\bdoi\b|journal|vol\.|volume \d|issn", head):
        return "Journal Article"
    return ""


def guess_creators(c: PdfContent) -> list[str]:
    text = c.front_text[:5000]
    m = re.search(r"(?:\n|^)\s*(?:by|BY|By)\s*\n?\s*(" + NAME_RE + r")\s*\n", text)
    if m:
        return [to_last_first(m.group(1))]
    meta = _clean(c.meta.get("author", ""))
    if meta and len(meta) < 200 and not re.search(r"admin|user|owner|microsoft", meta, re.I):
        return [to_last_first(a) for a in re.split(r";|\band\b|&", meta) if a.strip()]
    return []


def guess_contributors(text: str) -> list[str]:
    head = text[:8000]
    found: list[str] = []
    patterns = [
        r"Chair of Committee,\s*(" + NAME_RE + ")",
        r"Co-Chairs? of Committee,\s*(" + NAME_RE + ")",
        r"(?:Committee Chair|Advisor|Adviser|Supervisor|Major Professor)\s*[:,]\s*(" + NAME_RE + ")",
    ]
    for p in patterns:
        for m in re.finditer(p, head):
            n = to_last_first(m.group(1))
            if n not in found:
                found.append(n)
    return found


def guess_date(c: PdfContent) -> str:
    text = c.front_text[:6000]
    m = re.search(MONTH_RE + r"\s+(\d{1,2}),?\s+(19\d{2}|20\d{2})", text)
    if m:
        return f"{m.group(3)}-{MONTHS.index(m.group(1).lower()) + 1:02d}-{int(m.group(2)):02d}"
    m = re.search(MONTH_RE + r",?\s+(19\d{2}|20\d{2})", text)
    if m:
        return f"{m.group(2)}-{MONTHS.index(m.group(1).lower()) + 1:02d}"
    years = re.findall(r"(?:©|copyright|published|received|accepted)\D{0,20}((?:19|20)\d{2})", text, re.I)
    if not years:
        years = re.findall(r"\b((?:19[5-9]|20[0-3])\d)\b", text[:2500])
    if years:
        return Counter(years).most_common(1)[0][0]
    return ""


def guess_abstract(text: str) -> str:
    # (?!\s*\.{3}) skips table-of-contents lines like "ABSTRACT ........ 4".
    m = re.search(r"(?:^|\n)\s*(?:ABSTRACT|Abstract)(?![ \t]*\.{3})\s*[:.\-]?\s*\n?(.{80,}?)"
                  r"(?=\n\s*(?:Keywords?|KEYWORDS?|Key words|INTRODUCTION|Introduction|1\.?\s+Introduction|"
                  r"DEDICATION|Dedication|ACKNOWLEDGE?MENTS?|Acknowledge?ments?|TABLE OF CONTENTS|"
                  r"Table of Contents|CONTRIBUTORS AND FUNDING|NOMENCLATURE)\b|\Z)",
                  text, re.S)
    if not m:
        return ""
    # Line-break hyphens: "tech-\nnology" -> "technology", but "Q-\nNetwork" -> "Q-Network".
    abstract = re.sub(r"([a-z])-[ \t]*\n\s*([a-z])", r"\1\2", m.group(1))
    abstract = re.sub(r"(\w)-[ \t]*\n\s*(\w)", r"\1-\2", abstract)
    abstract = re.sub(r"\s+\d{1,3}\s*$", "", _clean(abstract))      # drop trailing page number
    return abstract[:5000]


def guess_publisher(text: str) -> str:
    m = re.search(r"((?:[A-Z][\w&.\-]*\s+){0,4}University(?:\s+of(?:\s+[A-Z][\w\-]*){1,3})?)", text[:6000])
    return _clean(m.group(1)) if m else ""


def guess_language(text: str) -> str:
    words = re.findall(r"[a-záéíóúñçãõàèüöäß]+", text[:8000].lower())
    if len(words) < 30:
        return ""
    counts = {lang: sum(w in sw for w in words) for lang, sw in STOPWORDS.items()}
    return max(counts, key=counts.get)


def guess_license(text: str) -> tuple[str, str]:
    for pattern, name, uri in LICENSES:
        if re.search(pattern, text, re.I):
            return name, uri
    return "", ""


def extract(c: PdfContent) -> dict:
    text = c.front_text
    lic_name, lic_uri = guess_license(c.all_text)
    doc_type = guess_type(text)
    # For articles the first "University" on page 1 is an author affiliation, not the publisher.
    publisher = "" if doc_type == "Journal Article" else guess_publisher(text)
    return {
        "title": guess_title(c),
        "creators": guess_creators(c),
        "contributors": guess_contributors(text),
        "date": guess_date(c),
        "abstract": guess_abstract(text),
        "publisher": publisher,
        "is_part_of": "",
        "type": doc_type,
        "language": guess_language(text),
        "license_name": lic_name,
        "license_uri": lic_uri,
    }

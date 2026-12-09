"""Layout analysis: text records -> lines -> blocks, and block classification
(heading, paragraph, caption, list item, table-of-contents entry,
running header/footer). Also the heading-level logic shared by the
auto-tagger and the repair of already-tagged files."""
from __future__ import annotations

import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from .interp import Rec

CAPTION_RE = re.compile(r"^\s*(figure|fig\.|table|scheme|chart|plate|exhibit|graph)\s*[A-Z]?[\dIVX]+[A-Za-z]?(\.\d+)*\s*[\.:\-–—|]?", re.I)
TABLE_CAPTION_RE = re.compile(r"^\s*table\s*[A-Z]?[\dIVX]+", re.I)
NUM_RE = re.compile(
    r"^\s*(?:(?P<word>chapter|section|part|appendix|article)\s+(?:\d{1,2}|[IVXLC]{1,6}|[A-Z])\b"
    r"|(?P<dec>\d{1,2}(?:\.\d{1,2})*)\.?(?=\s+\S)"
    r"|(?P<app>[A-Z])\.(?P<appsub>\d{1,2}(?:\.\d{1,2})*)(?=\s))"
    , re.I,
)
ROMAN_HEAD_RE = re.compile(r"^\s*[IVX]{1,5}\.\s+[A-Z]")
BULLET_RE = re.compile("^\\s*[\u2022\u25aa\u25e6\u2023\u25cf\u25cb\u25a0\u25a1\u2043\u2219\u00b7\uf0b7\uf0a7\uf0d8\uf076\u2013\u2014\u27a2\u2794\u25ba*-]\\s+")
NUMLIST_RE = re.compile(r"^\s*(\(?\d{1,2}[\.\)]|\(?[a-z][\)\.]|\(?[ivx]{1,4}\))\s+\S")
TOC_RE = re.compile(r"((\.\s?){4,}|…{2,}|_{4,})\s*([0-9]{1,4}|[ivxlc]{1,6})\s*$", re.I)
ENDS_PAGE_NUM_RE = re.compile(r"\s([0-9]{1,4}|[ivxlc]{1,6})\s*$", re.I)
PAGE_NUM_RE = re.compile(r"^\s*(page\s*)?([0-9]{1,4}|[ivxlcIVXLC]{1,7})(\s*(of|/)\s*[0-9]{1,4})?\s*$", re.I)


@dataclass
class Line:
    page: int
    recs: list
    text: str = ""
    x0: float = 0
    x1: float = 0
    y: float = 0
    size: float = 0
    bold: bool = False
    italic: bool = False

    def finish(self):
        parts, last = [], None
        for r in self.recs:
            if last is not None and r.x0 - last.x1 > 0.18 * max(r.size, 1) and parts and not parts[-1].endswith(" "):
                parts.append(" ")
            parts.append(r.text)
            last = r
        self.text = re.sub(r"\s+", " ", "".join(parts)).strip()
        # a lone unmappable glyph at the start of a line (Symbol/Wingdings bullet) acts as a bullet
        first = self.recs[0]
        if len(self.recs) > 1 and not first.text.strip() and first.unmapped and self.recs[1].x0 - first.x0 > 0.3 * max(first.size, 1):
            self.text = "• " + self.text
        real = [r for r in self.recs if r.text.strip()] or self.recs
        self.x0 = min(r.x0 for r in real)
        self.x1 = max(r.x1 for r in real)
        w = Counter()
        bw = 0
        iw = 0
        tot = 0
        for r in real:
            n = max(len(r.text.strip()), 1)
            w[round(r.size * 2) / 2] += n
            tot += n
            if r.bold:
                bw += n
            if r.italic:
                iw += n
        self.size = w.most_common(1)[0][0] if w else 0
        self.bold = tot > 0 and bw / tot >= 0.6
        self.italic = tot > 0 and iw / tot >= 0.6
        self.y = statistics.median(r.y for r in real)
        return self

    @property
    def caps(self) -> bool:
        letters = [c for c in self.text if c.isalpha()]
        return len(letters) >= 4 and all(c.isupper() for c in letters)


@dataclass
class Block:
    page: int
    lines: list
    kind: str = "P"  # P H Caption LI TOCI TH TD Artifact
    level: int = 0
    num_depth: int = 0
    id: int = 0
    cont: bool = False  # starts mid-sentence (continues the previous line's paragraph)
    table: int = -1  # table cells: which table, which row
    row: int = -1

    @property
    def recs(self):
        return [r for ln in self.lines for r in ln.recs]

    @property
    def text(self):
        return " ".join(ln.text for ln in self.lines).strip()

    @property
    def size(self):
        c = Counter()
        for ln in self.lines:
            c[ln.size] += max(len(ln.text), 1)
        return c.most_common(1)[0][0] if c else 0

    @property
    def bold(self):
        tot = sum(max(len(ln.text), 1) for ln in self.lines)
        b = sum(max(len(ln.text), 1) for ln in self.lines if ln.bold)
        return tot > 0 and b / tot >= 0.8

    @property
    def italic(self):
        tot = sum(max(len(ln.text), 1) for ln in self.lines)
        b = sum(max(len(ln.text), 1) for ln in self.lines if ln.italic)
        return tot > 0 and b / tot >= 0.8

    @property
    def caps(self):
        letters = [c for c in self.text if c.isalpha()]
        return len(letters) >= 4 and all(c.isupper() for c in letters)

    @property
    def bbox(self):
        rs = self.recs
        return (min(r.bbox[0] for r in rs), min(r.bbox[1] for r in rs), max(r.bbox[2] for r in rs), max(r.bbox[3] for r in rs))

    @property
    def style(self):
        return (round(self.size), self.bold, self.caps, self.italic)


# ---------------------------------------------------------------------------
def build_lines(page: int, recs: list[Rec]) -> list[Line]:
    lines: list[Line] = []
    cur = None
    for r in recs:
        if cur is not None:
            ref = cur.recs[-1]
            tol = 0.55 * max(r.size, ref.size, 1)
            same_row = abs(r.y - ref.y) <= tol
            back_jump = r.x0 < ref.x0 - 2 * max(r.size, 1)
            far_gap = r.x0 > ref.x1 + 3.5 * max(r.size, 1)
            if same_row and not back_jump and not far_gap:
                cur.recs.append(r)
                continue
            lines.append(cur.finish())
        cur = Line(page, [r])
    if cur is not None:
        lines.append(cur.finish())
    return [ln for ln in lines if ln.recs]


def body_size(lines: list[Line]) -> float:
    c = Counter()
    for ln in lines:
        c[ln.size] += len(ln.text)
    return c.most_common(1)[0][0] if c else 10.0


def numbering_depth(text: str) -> int:
    m = NUM_RE.match(text)
    if not m:
        if ROMAN_HEAD_RE.match(text):
            return 1
        return 0
    if m.group("word"):
        return 1
    if m.group("dec"):
        first = m.group("dec").split(".")[0]
        if len(first) > 2:
            return 0
        return min(m.group("dec").count(".") + 1, 6)
    if m.group("app"):
        return 1 + (m.group("appsub").count(".") + 1 if m.group("appsub") else 0)
    return 0


def is_heading_candidate(text: str, size: float, bold: bool, caps: bool, nlines: int, body: float, italic: bool = False) -> bool:
    t = text.strip()
    if len(t) < 2 or len(t) > 200 or nlines > 3:
        return False
    alpha = sum(c.isalpha() for c in t)
    if alpha < 3 or sum(c.isdigit() for c in t) > alpha:
        return False  # "880 kW", "$59,840 / yr", big step numbers: callouts, not headings
    if TOC_RE.search(t) or CAPTION_RE.match(t) or PAGE_NUM_RE.match(t):
        return False
    if t.endswith((",", ";")):
        return False
    words = len(t.split())
    if size >= body * 1.15:
        return True
    if size < body * 0.9:
        return False
    numbered = numbering_depth(t) > 0
    if bold and words <= 16 and (not t.endswith(".") or numbered):
        return True
    if caps and words <= 12 and nlines <= 2 and (not t.endswith(".") or numbered):
        return True
    if italic and numbered and words <= 12 and nlines == 1 and not t.endswith("."):
        return True
    return False


# ---------------------------------------------------------------------------
class DocLayout:
    """Layout of a whole untagged document, ready for the auto-tagger."""

    def __init__(self, scans):
        self.scans = scans
        self.page_lines: dict[int, list[Line]] = {}
        for s in scans:
            recs = [r for r in s.recs if r.kind == "text" and not r.artifact]
            self.page_lines[s.pageno] = build_lines(s.pageno, recs)
        all_lines = [ln for v in self.page_lines.values() for ln in v if ln.text]
        self.body = body_size(all_lines)
        self._mark_running_heads()
        self.leading = self._leading(all_lines)
        self.blocks: list[Block] = []
        for s in scans:
            self.blocks += self._blocks_for_page(s)
        for i, b in enumerate(self.blocks):
            b.id = i
        self._classify()

    # running headers / footers -> artifacts
    def _mark_running_heads(self):
        self.artifact_lines = set()
        n = len(self.scans)
        norm_count = Counter()
        cands = []
        for s in self.scans:
            y0, y1 = s.box[1], s.box[3]
            h = y1 - y0
            for ln in self.page_lines[s.pageno]:
                if ln.y > y1 - 0.075 * h or ln.y < y0 + 0.075 * h:
                    key = re.sub(r"\d+", "#", ln.text.lower()).strip()
                    cands.append((ln, key))
                    norm_count[key] += 1
        repeat_min = 3 if n >= 4 else 2
        for ln, key in cands:
            if not ln.text or PAGE_NUM_RE.match(ln.text) or (n >= 2 and norm_count[key] >= repeat_min):
                self.artifact_lines.add(id(ln))

    def _leading(self, lines):
        deltas = defaultdict(list)
        for pl in self.page_lines.values():
            for a, b in zip(pl, pl[1:]):
                if id(a) in self.artifact_lines or id(b) in self.artifact_lines:
                    continue
                if abs(a.size - b.size) < 0.5 and a.bold == b.bold:
                    d = a.y - b.y
                    if 0.5 * a.size < d < 4 * a.size:
                        deltas[round(a.size)].append(d)
        return {k: statistics.median(v) for k, v in deltas.items() if v}

    def _toc_page(self, lines) -> bool:
        hits = sum(1 for ln in lines if TOC_RE.search(ln.text))
        return hits >= 5 or (hits >= 3 and hits >= 0.3 * len(lines))

    _table_seq = 0

    def _find_tables(self, page, lines):
        """Simple data tables under a "Table N" caption: consecutive rows of
        several cells. Returns [(line_ids, rows)] where rows = [[cell recs...]]."""
        found = []
        for cap in [ln for ln in lines if TABLE_CAPTION_RE.match(ln.text)]:
            below = sorted((ln for ln in lines if ln.y < cap.y - 1 and id(ln) not in self.artifact_lines and ln.text), key=lambda l: -l.y)
            rows = []
            for ln in below:
                if rows and abs(rows[-1][0].y - ln.y) < 0.45 * max(ln.size, 1):
                    rows[-1].append(ln)
                else:
                    rows.append([ln])
            acc, used, prev_y = [], set(), cap.y
            for row in rows:
                size = max(l.size for l in row)
                recs = sorted((r for l in row for r in l.recs if r.text.strip()), key=lambda r: r.x0)
                cells = []
                for r in recs:
                    if cells and r.x0 - cells[-1][-1].x1 <= 0.8 * max(r.size, 1):
                        cells[-1].append(r)
                    else:
                        cells.append([r])
                if len(cells) < 2 or prev_y - row[0].y > 3.5 * size:
                    break
                acc.append(cells)
                used |= {id(l) for l in row}
                prev_y = row[0].y
            if len(acc) >= 2 and max(len(c) for c in acc) >= 2:
                found.append((used, acc))
        return found

    def _blocks_for_page(self, scan) -> list[Block]:
        lines = self.page_lines[scan.pageno]
        toc = self._toc_page(lines)
        blocks: list[Block] = []
        cur: Block | None = None
        prev: Line | None = None
        tables = self._find_tables(scan.pageno, lines)
        table_of_line = {}
        for t_lines, rows in tables:
            for lid in t_lines:
                table_of_line[lid] = (t_lines, rows)
        emitted = set()

        def style(ln):
            return (ln.bold, ln.italic, ln.caps and len(ln.text) <= 90)

        for ln in lines:
            if id(ln) in table_of_line:
                t_lines, rows = table_of_line[id(ln)]
                if cur:
                    blocks.append(cur)
                    cur = None
                prev = None
                if id(t_lines) not in emitted:
                    emitted.add(id(t_lines))
                    DocLayout._table_seq += 1
                    for ri, cells in enumerate(rows):
                        for cell in cells:
                            blocks.append(Block(scan.pageno, [Line(scan.pageno, cell).finish()], kind="TH" if ri == 0 else "TD",
                                                table=DocLayout._table_seq, row=ri))
                continue
            if id(ln) in self.artifact_lines:
                if cur:
                    blocks.append(cur)
                    cur = None
                blocks.append(Block(scan.pageno, [ln], kind="Artifact"))
                prev = None
                continue
            new = cur is None
            if not new:
                lead = self.leading.get(round(prev.size), 1.25 * prev.size)
                delta = prev.y - ln.y
                blk_min_x = min(l.x0 for l in cur.lines)
                blk_max_x1 = max(l.x1 for l in cur.lines)
                if abs(ln.size - prev.size) > 0.12 * max(prev.size, 1):
                    new = True
                elif style(ln) != style(prev) and len(ln.text) > 0:
                    new = True
                elif delta < -0.5 * ln.size or delta > 1.4 * lead + 0.5:
                    new = True
                elif ln.x0 > blk_min_x + 1.2 * ln.size and len(cur.lines) >= 1 and ln.x0 - prev.x0 > 1.0 * ln.size:
                    new = True  # indented first line of a new paragraph
                elif BULLET_RE.match(ln.text) or (NUMLIST_RE.match(ln.text) and not prev.text.endswith(("-",))):
                    new = True
                elif toc or TOC_RE.search(prev.text):
                    new = True
                elif prev.x1 < blk_max_x1 - 3 * prev.size and prev.text.endswith((".", ":", "?", "!", '"', "\u201d")):
                    new = True  # short last line of previous paragraph
                elif cur.lines and is_heading_candidate(cur.text, cur.size, cur.bold, cur.caps, len(cur.lines), self.body) and len(cur.lines) >= 1 and (cur.bold or cur.caps or cur.size >= self.body * 1.15):
                    # don't let a heading swallow the following body text
                    new = not is_heading_candidate(cur.text + " " + ln.text, cur.size, cur.bold and ln.bold, cur.caps and ln.caps, len(cur.lines) + 1, self.body)
            if new:
                cont = False
                if cur is not None and prev is not None:
                    full = prev.x1 >= max(l.x1 for l in cur.lines) - 2 * prev.size and len(cur.lines) >= 1 and len(prev.text) > 40
                    cont = full and not prev.text.rstrip().endswith((".", ":", "?", "!", '"', "”", ")")) and 0 < prev.y - ln.y < max(2.2 * prev.size, 1.3 * self.leading.get(round(prev.size), 1.25 * prev.size))
                if cur:
                    blocks.append(cur)
                cur = Block(scan.pageno, [ln], cont=cont)
            else:
                cur.lines.append(ln)
            prev = ln
        if cur:
            blocks.append(cur)
        for b in blocks:
            if toc and b.kind != "Artifact" and (TOC_RE.search(b.text) or ENDS_PAGE_NUM_RE.search(b.text)) and len(b.lines) <= 3:
                b.kind = "TOCI"
        return blocks

    def _classify(self):
        npages = len(self.scans)
        for b in self.blocks:
            if b.kind in ("Artifact", "TOCI", "TH", "TD"):
                continue
            t = b.text
            if not t:
                b.kind = "Artifact"
            elif CAPTION_RE.match(t) and len(t) < 600:
                b.kind = "Caption"
            elif not b.cont and is_heading_candidate(t, b.size, b.bold, b.caps, len(b.lines), self.body, b.italic):
                b.kind = "H"
                b.num_depth = numbering_depth(t)
            elif BULLET_RE.match(t) or NUMLIST_RE.match(t):
                b.kind = "LI"
        # Title page: keep only the most prominent heading on page 1 of longer documents
        if npages > 3:
            first = [b for b in self.blocks if b.page == 0 and b.kind == "H"]
            if len(first) > 1:
                keep = max(first, key=lambda b: (b.size, b.bold, -b.id))
                for b in first:
                    if b is not keep:
                        b.kind = "P"
        # a lone "numbered list item" between paragraphs is just a paragraph
        for i, b in enumerate(self.blocks):
            if b.kind == "LI" and not BULLET_RE.match(b.text):
                nb = [x for x in self.blocks[max(0, i - 1): i + 2] if x is not b and x.kind == "LI"]
                if not nb:
                    b.kind = "P"
        assign_levels([b for b in self.blocks if b.kind == "H"])

    @property
    def headings(self):
        return [b for b in self.blocks if b.kind == "H"]


def assign_levels(heads: list) -> None:
    """Give each heading block a level 1-6. Uses section numbering when present
    (1 / 1.2 / 1.2.3, Chapter N), otherwise font prominence, then removes skipped
    levels (H1 -> H3 becomes H1 -> H2)."""
    if not heads:
        return
    # Evidence, strongest first: the heading's own numbering; the numbering of other
    # headings that look the same; an existing tag level; font prominence.
    styles = sorted({h.style for h in heads}, key=lambda s: (-s[0], -int(s[1]), -int(s[2]), -int(s[3])))
    depth_by_style = defaultdict(list)
    tagged_by_style = defaultdict(list)
    for h in heads:
        if h.num_depth:
            depth_by_style[h.style].append(h.num_depth)
        elif getattr(h, "fixed", False) and getattr(h, "level", 0):
            tagged_by_style[h.style].append(h.level)
    style_level = {}
    last = 0
    for s in styles:
        if depth_by_style.get(s):
            lvl = Counter(depth_by_style[s]).most_common(1)[0][0]
        elif tagged_by_style.get(s):
            lvl = Counter(tagged_by_style[s]).most_common(1)[0][0]
        else:
            lvl = last + 1 if last else 1
        style_level[s] = min(lvl, 6)
        last = style_level[s]
    raws = [h.num_depth if h.num_depth else style_level[h.style] for h in heads]
    # close global gaps (levels 1,3,4 in use -> 1,2,3), then forbid skips going down
    rank = {v: i + 1 for i, v in enumerate(sorted(set(raws)))}
    prev = 0
    for h, raw in zip(heads, raws):
        lvl = max(1, min(rank[raw], prev + 1, 6))
        h.level = lvl
        prev = lvl

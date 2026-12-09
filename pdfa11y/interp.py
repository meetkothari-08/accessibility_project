"""Content-stream interpreter.

Walks every operator on a page (with pikepdf) and records where each piece of
text, each image / form XObject and each vector path lands on the page, plus
which marked-content id (MCID) it belongs to. Everything else in the tool -
the checker, the auto-tagger and the heading/figure repair - is built on these
records, so they share one view of the page.

Coordinates are PDF user space (origin bottom-left, y grows upward).
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

import pikepdf
from pikepdf import Name

try:  # pdfminer supplies glyph widths and Unicode mapping for every font type
    from pdfminer.pdfdocument import PDFDocument
    from pdfminer.pdfinterp import PDFResourceManager
    from pdfminer.pdfpage import PDFPage
    from pdfminer.pdfparser import PDFParser
    from pdfminer.pdftypes import PDFObjRef, resolve1
except Exception:  # pragma: no cover
    PDFDocument = None

IDENT = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
PAINT_OPS = {"S", "s", "f", "F", "f*", "B", "B*", "b", "b*", "n"}
PATH_OPS = {"m", "l", "c", "v", "y", "h", "re"}
SHOW_OPS = {"Tj", "TJ", "'", '"'}
BOLD_RE = re.compile(r"bold|black|heavy|semibold|demi|cmbx|cmssbx|bx\d", re.I)
ITALIC_RE = re.compile(r"italic|oblique|cmti|cmsl|cmmib?\d|-it\b|,it\b|\bit\b", re.I)


def mult(m, n):
    a1, b1, c1, d1, e1, f1 = m
    a2, b2, c2, d2, e2, f2 = n
    return (
        a1 * a2 + b1 * c2,
        a1 * b2 + b1 * d2,
        c1 * a2 + d1 * c2,
        c1 * b2 + d1 * d2,
        e1 * a2 + f1 * c2 + e2,
        e1 * b2 + f1 * d2 + f2,
    )


def apply(m, x, y):
    return (m[0] * x + m[2] * y + m[4], m[1] * x + m[3] * y + m[5])


def bbox_of(points):
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return (min(xs), min(ys), max(xs), max(ys))


def inherited(pageobj, key):
    node, hops = pageobj, 0
    while node is not None and hops < 64:
        if key in node:
            return node[key]
        node = node.get("/Parent")
        hops += 1
    return None


def num(x) -> float:
    try:
        return float(x)
    except Exception:
        return 0.0


@dataclass
class Rec:
    kind: str  # text | image | form | inline | path | shading
    i: int  # index of the operator in the page's op list
    bbox: tuple
    mcid: int | None = None
    artifact: bool = False  # already inside an /Artifact sequence
    # text only
    text: str = ""
    size: float = 0.0
    bold: bool = False
    italic: bool = False
    font: str = ""
    x0: float = 0.0
    x1: float = 0.0
    y: float = 0.0
    bt: int = -1
    unmapped: int = 0
    # path only
    start: int = -1
    # xobject only
    xobj_key: tuple | None = None
    form_chars: int = 0


@dataclass
class _GS:
    ctm: tuple = IDENT
    fontkey: str | None = None
    tfs: float = 0.0
    tc: float = 0.0
    tw: float = 0.0
    th: float = 1.0
    tl: float = 0.0
    trise: float = 0.0

    def copy(self):
        return _GS(self.ctm, self.fontkey, self.tfs, self.tc, self.tw, self.th, self.tl, self.trise)


class FontBook:
    """Glyph widths / Unicode via pdfminer, font facts via pikepdf."""

    def __init__(self, path: str):
        self.cache = {}
        self.pages = []
        self._fp = None
        if PDFDocument is None:
            return
        try:
            self._fp = open(path, "rb")
            doc = PDFDocument(PDFParser(self._fp))
            self.rsrc = PDFResourceManager(caching=True)
            self.pages = list(PDFPage.create_pages(doc))
        except Exception:
            self.pages = []

    def font(self, pageno: int, key: str):
        ck = (pageno, key)
        if ck in self.cache:
            return self.cache[ck]
        f = None
        try:
            res = self.pages[pageno].resources or {}
            fonts = resolve1(res.get("Font")) or {}
            spec = fonts.get(key)
            objid = spec.objid if isinstance(spec, PDFObjRef) else None
            f = self.rsrc.get_font(objid, resolve1(spec))
        except Exception:
            f = None
        self.cache[ck] = f
        return f

    def close(self):
        if self._fp:
            self._fp.close()


def font_facts(fontdict) -> dict:
    """bold / embedded / unicode facts for one font dictionary."""
    base = str(fontdict.get("/BaseFont", ""))
    subtype = str(fontdict.get("/Subtype", ""))
    desc = fontdict.get("/FontDescriptor")
    if subtype == "/Type0":
        try:
            desc = fontdict.DescendantFonts[0].get("/FontDescriptor")
        except Exception:
            desc = None
    bold = bool(BOLD_RE.search(base))
    italic = bool(ITALIC_RE.search(base))
    embedded = subtype == "/Type3"
    if desc is not None:
        try:
            w = desc.get("/FontWeight")
            if w is not None and num(w) >= 600:
                bold = True
            flags = int(desc.get("/Flags", 0))
            if flags & (1 << 18):
                bold = True
            if flags & (1 << 6) or abs(num(desc.get("/ItalicAngle", 0))) > 1:
                italic = True
        except Exception:
            pass
        embedded = embedded or any(k in desc for k in ("/FontFile", "/FontFile2", "/FontFile3"))
    return {
        "base": base.lstrip("/"),
        "bold": bold,
        "italic": italic,
        "embedded": embedded,
        "tounicode": "/ToUnicode" in fontdict,
        "subtype": subtype,
    }


class PageScan:
    """Interpret one page. After .run(), .ops holds the parsed operators and
    .recs the records, in content-stream order."""

    def __init__(self, pdf: pikepdf.Pdf, pageno: int, fonts: FontBook):
        self.pdf = pdf
        self.pageno = pageno
        self.page = pdf.pages[pageno]
        self.pageobj = self.page.obj
        self.fonts = fonts
        self.res = inherited(self.pageobj, "/Resources") or pikepdf.Dictionary()
        mb = [num(v) for v in (inherited(self.pageobj, "/CropBox") or inherited(self.pageobj, "/MediaBox") or [0, 0, 612, 792])]
        self.box = (min(mb[0], mb[2]), min(mb[1], mb[3]), max(mb[0], mb[2]), max(mb[1], mb[3]))
        self.ops = []
        self.recs: list[Rec] = []
        self.fontfacts: dict[str, dict] = {}
        self.error = None

    # -- helpers -----------------------------------------------------------
    def _facts(self, key):
        if key not in self.fontfacts:
            try:
                fd = self.res.Font[Name("/" + key)]
                self.fontfacts[key] = font_facts(fd)
            except Exception:
                self.fontfacts[key] = {"base": key, "bold": False, "italic": False, "embedded": True, "tounicode": True, "subtype": ""}
        return self.fontfacts[key]

    def _props(self, operand):
        if isinstance(operand, pikepdf.Dictionary):
            return operand
        if isinstance(operand, Name):
            try:
                return self.res.Properties[operand]
            except Exception:
                return None
        return None

    _form_cache: dict = {}

    def _form_chars(self, xobj) -> int:
        key = xobj.objgen
        if key in PageScan._form_cache:
            return PageScan._form_cache[key]
        n = 0
        try:
            for ins in pikepdf.parse_content_stream(xobj):
                op = str(ins.operator)
                if op in ("Tj", "'", '"'):
                    n += len(bytes(ins.operands[-1]))
                elif op == "TJ":
                    n += sum(len(bytes(x)) for x in ins.operands[0] if isinstance(x, pikepdf.String))
        except Exception:
            pass
        PageScan._form_cache[key] = n
        return n

    # -- main loop ---------------------------------------------------------
    def run(self):
        try:
            self.ops = list(pikepdf.parse_content_stream(self.page))
        except Exception as e:  # unreadable content stream
            self.error = str(e)
            self.ops = []
            return self
        gs = _GS()
        stack = []
        tm = tlm = IDENT
        bt_id = -1
        mc = []  # marked content stack: (mcid or None, is_artifact)
        path_start = None
        path_pts = []

        def cur_mcid():
            for m, _a in reversed(mc):
                if m is not None:
                    return m
            return None

        def in_artifact():
            return any(a for _m, a in mc)

        def show(i, items):
            nonlocal tm
            f = self.fonts.font(self.pageno, gs.fontkey) if gs.fontkey else None
            facts = self._facts(gs.fontkey) if gs.fontkey else {"bold": False, "italic": False, "base": ""}
            multibyte = bool(f and f.is_multibyte())
            trm0 = mult(mult((gs.tfs * gs.th, 0, 0, gs.tfs, 0, gs.trise), tm), gs.ctm)
            out, unmapped = [], 0
            for it in items:
                if isinstance(it, pikepdf.String) or isinstance(it, bytes):
                    data = bytes(it)
                    try:
                        cids = list(f.decode(data)) if f else list(data)
                    except Exception:
                        cids = list(data)
                    for cid in cids:
                        try:
                            w = f.char_width(cid) if f else 0.5
                        except Exception:
                            w = 0.5
                        ch = ""
                        if f:
                            try:
                                ch = f.to_unichr(cid)
                            except Exception:
                                unmapped += 1
                        else:
                            ch = chr(cid) if 32 <= cid < 127 else ""
                        sp = gs.tc + (gs.tw if (cid == 32 and not multibyte) else 0)
                        tx = (w * gs.tfs + sp) * gs.th
                        out.append(ch)
                        tm = mult((1, 0, 0, 1, tx, 0), tm)
                else:
                    adj = num(it)
                    tm = mult((1, 0, 0, 1, -adj / 1000.0 * gs.tfs * gs.th, 0), tm)
                    if adj < -180 and out and not out[-1].endswith(" "):
                        out.append(" ")
            trm1 = mult(mult((gs.tfs * gs.th, 0, 0, gs.tfs, 0, gs.trise), tm), gs.ctm)
            size = math.hypot(trm0[2], trm0[3]) or abs(gs.tfs)
            x0, y0 = trm0[4], trm0[5]
            x1 = trm1[4]
            lo, hi = min(x0, x1), max(x0, x1)
            self.recs.append(
                Rec(
                    kind="text", i=i, bbox=(lo, y0 - 0.22 * size, hi, y0 + 0.78 * size),
                    mcid=cur_mcid(), artifact=in_artifact(), text="".join(out), size=round(size, 2),
                    bold=facts["bold"], italic=facts.get("italic", False), font=facts["base"], x0=lo, x1=hi, y=y0, bt=bt_id, unmapped=unmapped,
                )
            )

        for i, ins in enumerate(self.ops):
            op = str(ins.operator)
            a = ins.operands
            try:
                if op == "q":
                    stack.append(gs.copy())
                elif op == "Q":
                    if stack:
                        gs = stack.pop()
                elif op == "cm":
                    gs.ctm = mult(tuple(num(v) for v in a[:6]), gs.ctm)
                elif op == "BT":
                    tm = tlm = IDENT
                    bt_id += 1
                elif op == "Tf":
                    gs.fontkey = str(a[0]).lstrip("/")
                    gs.tfs = num(a[1])
                elif op == "Tc":
                    gs.tc = num(a[0])
                elif op == "Tw":
                    gs.tw = num(a[0])
                elif op == "Tz":
                    gs.th = num(a[0]) / 100.0
                elif op == "TL":
                    gs.tl = num(a[0])
                elif op == "Ts":
                    gs.trise = num(a[0])
                elif op in ("Td", "TD"):
                    tx, ty = num(a[0]), num(a[1])
                    if op == "TD":
                        gs.tl = -ty
                    tlm = mult((1, 0, 0, 1, tx, ty), tlm)
                    tm = tlm
                elif op == "Tm":
                    tlm = tm = tuple(num(v) for v in a[:6])
                elif op == "T*":
                    tlm = mult((1, 0, 0, 1, 0, -gs.tl), tlm)
                    tm = tlm
                elif op == "Tj":
                    show(i, [a[0]])
                elif op == "TJ":
                    show(i, list(a[0]))
                elif op == "'":
                    tlm = mult((1, 0, 0, 1, 0, -gs.tl), tlm)
                    tm = tlm
                    show(i, [a[0]])
                elif op == '"':
                    gs.tw, gs.tc = num(a[0]), num(a[1])
                    tlm = mult((1, 0, 0, 1, 0, -gs.tl), tlm)
                    tm = tlm
                    show(i, [a[2]])
                elif op in ("BDC", "BMC"):
                    tag = str(a[0])
                    props = self._props(a[1]) if op == "BDC" and len(a) > 1 else None
                    mcid = None
                    if props is not None and "/MCID" in props:
                        mcid = int(props.MCID)
                    mc.append((mcid, tag == "/Artifact"))
                elif op == "EMC":
                    if mc:
                        mc.pop()
                elif op in PATH_OPS:
                    if path_start is None:
                        path_start = i
                        path_pts = []
                    if op == "re":
                        x, y, w, h = (num(v) for v in a[:4])
                        path_pts += [apply(gs.ctm, x, y), apply(gs.ctm, x + w, y + h), apply(gs.ctm, x + w, y), apply(gs.ctm, x, y + h)]
                    elif op != "h":
                        vals = [num(v) for v in a]
                        for k in range(0, len(vals) - 1, 2):
                            path_pts.append(apply(gs.ctm, vals[k], vals[k + 1]))
                elif op in PAINT_OPS:
                    if path_start is not None:
                        bb = bbox_of(path_pts) if path_pts else (0, 0, 0, 0)
                        self.recs.append(Rec(kind="path", i=i, start=path_start, bbox=bb, mcid=cur_mcid(), artifact=in_artifact()))
                    path_start = None
                elif op == "sh":
                    self.recs.append(Rec(kind="shading", i=i, bbox=self.box, mcid=cur_mcid(), artifact=in_artifact()))
                elif op == "Do":
                    xo = self.res.XObject[a[0]]
                    st = str(xo.get("/Subtype", ""))
                    if st == "/Image":
                        bb = bbox_of([apply(gs.ctm, 0, 0), apply(gs.ctm, 1, 0), apply(gs.ctm, 0, 1), apply(gs.ctm, 1, 1)])
                        self.recs.append(Rec(kind="image", i=i, bbox=bb, mcid=cur_mcid(), artifact=in_artifact(), xobj_key=xo.objgen))
                    elif st == "/Form":
                        fb = [num(v) for v in xo.get("/BBox", [0, 0, 0, 0])]
                        m = tuple(num(v) for v in xo.get("/Matrix", IDENT))
                        full = mult(m, gs.ctm)
                        bb = bbox_of([apply(full, fb[0], fb[1]), apply(full, fb[2], fb[1]), apply(full, fb[0], fb[3]), apply(full, fb[2], fb[3])])
                        self.recs.append(
                            Rec(kind="form", i=i, bbox=bb, mcid=cur_mcid(), artifact=in_artifact(), xobj_key=xo.objgen, form_chars=self._form_chars(xo))
                        )
                elif op == "INLINE IMAGE":
                    bb = bbox_of([apply(gs.ctm, 0, 0), apply(gs.ctm, 1, 0), apply(gs.ctm, 0, 1), apply(gs.ctm, 1, 1)])
                    self.recs.append(Rec(kind="inline", i=i, bbox=bb, mcid=cur_mcid(), artifact=in_artifact()))
            except Exception:
                continue  # one odd operator must not stop the page
        return self


def scan_document(pdf: pikepdf.Pdf, path: str) -> list[PageScan]:
    fonts = FontBook(path)
    PageScan._form_cache = {}
    scans = [PageScan(pdf, i, fonts).run() for i in range(len(pdf.pages))]
    fonts.close()
    return scans

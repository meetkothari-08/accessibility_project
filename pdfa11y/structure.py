"""Reading an existing tag (structure) tree."""
from __future__ import annotations

import pikepdf
from pikepdf import Name

STANDARD = {
    "Document", "Part", "Art", "Sect", "Div", "BlockQuote", "Caption", "TOC", "TOCI", "Index",
    "NonStruct", "Private", "P", "H", "H1", "H2", "H3", "H4", "H5", "H6", "L", "LI", "Lbl", "LBody",
    "Table", "TR", "TH", "TD", "THead", "TBody", "TFoot", "Span", "Quote", "Note", "Reference",
    "BibEntry", "Code", "Link", "Annot", "Ruby", "RB", "RT", "RP", "Warichu", "WT", "WP",
    "Figure", "Formula", "Form",
}
HEADINGS = {"H", "H1", "H2", "H3", "H4", "H5", "H6"}


def is_elem(o) -> bool:
    return isinstance(o, pikepdf.Dictionary) and "/S" in o


def kids(elem) -> list:
    k = elem.get("/K")
    if k is None:
        return []
    if isinstance(k, pikepdf.Array):
        return list(k)
    return [k]


class Tree:
    def __init__(self, pdf: pikepdf.Pdf):
        self.pdf = pdf
        self.root = pdf.Root.get("/StructTreeRoot")
        self.rolemap = {}
        if self.root is not None and "/RoleMap" in self.root:
            for k, v in self.root.RoleMap.items():
                self.rolemap[str(k).lstrip("/")] = str(v).lstrip("/")
        self.page_index = {p.obj.objgen: i for i, p in enumerate(pdf.pages)}

    @property
    def exists(self) -> bool:
        return self.root is not None and self.root.get("/K") is not None

    def role(self, elem) -> str:
        s = str(elem.get("/S", "")).lstrip("/")
        hops = 0
        while s not in STANDARD and s in self.rolemap and hops < 10:
            s = self.rolemap[s]
            hops += 1
        return s

    def raw_role(self, elem) -> str:
        return str(elem.get("/S", "")).lstrip("/")

    def walk(self):
        """Yield (elem, depth, parent) for every structure element, in reading order."""
        if not self.exists:
            return
        seen = set()

        def rec(node, depth, parent):
            for k in kids(node):
                if is_elem(k):
                    key = k.objgen if k.is_indirect else id(k)
                    if key in seen:
                        continue
                    seen.add(key)
                    yield k, depth, parent
                    yield from rec(k, depth + 1, k)

        yield from rec(self.root, 0, None)

    def page_of(self, elem, fallback=None):
        pg = elem.get("/Pg")
        if pg is not None:
            return self.page_index.get(pg.objgen, fallback)
        return fallback

    def content(self, elem, inherited_page=None):
        """Marked-content refs (page_index, mcid) directly or indirectly under elem."""
        out = []
        page = self.page_of(elem, inherited_page)
        for k in kids(elem):
            if isinstance(k, int):
                if page is not None:
                    out.append((page, int(k)))
            elif isinstance(k, pikepdf.Dictionary):
                if is_elem(k):
                    out += self.content(k, page)
                elif "/MCID" in k:
                    p = self.page_of(k, page)
                    if p is not None:
                        out.append((p, int(k.MCID)))
        return out

    def own_content(self, elem, inherited_page=None):
        """MCIDs directly under elem (not inside child elements)."""
        out = []
        page = self.page_of(elem, inherited_page)
        for k in kids(elem):
            if isinstance(k, int) and page is not None:
                out.append((page, int(k)))
            elif isinstance(k, pikepdf.Dictionary) and not is_elem(k) and "/MCID" in k:
                p = self.page_of(k, page)
                if p is not None:
                    out.append((p, int(k.MCID)))
        return out

    def first_page(self, elem):
        c = self.content(elem)
        return c[0][0] if c else self.page_of(elem)

    def child_elems(self, elem):
        return [k for k in kids(elem) if is_elem(k)]


def text_of(elem) -> str:
    for key in ("/Alt", "/ActualText"):
        if key in elem:
            try:
                return str(elem[key])
            except Exception:
                return ""
    return ""


def set_role(elem, role: str):
    elem[Name.S] = Name("/" + role)

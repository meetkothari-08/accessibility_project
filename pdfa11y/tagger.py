"""Auto-tagger for untagged PDFs (free replacement for Acrobat's "Autotag").

Uses the layout analysis to decide what every piece of page content is
(heading, paragraph, list item, caption, figure, TOC entry or artifact),
wraps it in marked-content operators with MCIDs, and builds the structure
tree, parent tree, link tagging and bookmarks.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict

import pikepdf
from pikepdf import ContentStreamInstruction as CSI
from pikepdf import Dictionary, Array, Name, Operator

from .interp import PAINT_OPS, PATH_OPS
from .layout import CAPTION_RE, TABLE_CAPTION_RE, Block, DocLayout

BREAK_OPS = {"q", "Q", "BT", "ET", "BDC", "BMC", "EMC", "Do", "INLINE IMAGE", "sh"} | PAINT_OPS | PATH_OPS


def _area(b):
    return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])


def _overlap(a, b):
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    return max(0.0, w) * max(0.0, h)


class Figure:
    def __init__(self, page, rec):
        self.page = page
        self.rec = rec
        self.bbox = rec.bbox
        self.caption: Block | None = None
        self.alt = ""
        self.info = {}
        self.id = ""
        self.decorative = False


def find_figures(scans, layout: DocLayout, warnings: list):
    """Decide which images / forms are real figures and which are decorative."""
    npages = len(scans)
    img_pages = defaultdict(set)
    for s in scans:
        for r in s.recs:
            if r.kind in ("image", "form") and r.xobj_key:
                img_pages[r.xobj_key].add(s.pageno)
    figs = []
    for s in scans:
        page_area = _area(s.box)
        page_chars = sum(len(r.text) for r in s.recs if r.kind == "text")
        for r in s.recs:
            if r.kind not in ("image", "form", "inline") or r.artifact:
                continue
            w, h = r.bbox[2] - r.bbox[0], r.bbox[3] - r.bbox[1]
            repeated = r.xobj_key and len(img_pages[r.xobj_key]) >= (3 if npages >= 4 else 2)
            if repeated or w < 16 or h < 10 or w * h < 400:
                continue  # logo in running header, rule, bullet image -> artifact
            if _area(r.bbox) > 0.8 * page_area and page_chars > 100:
                continue  # page background / scanned image under OCR text
            if r.kind == "form" and r.form_chars > 300:
                warnings.append(f"Page {s.pageno + 1}: a form XObject containing text was tagged as a figure; check it.")
            figs.append(Figure(s.pageno, r))
    # captions
    caps_by_page = defaultdict(list)
    for b in layout.blocks:
        if b.kind == "Caption":
            caps_by_page[b.page].append(b)
    used = set()
    for f in figs:
        best, bestd = None, 1e9
        for c in caps_by_page[f.page]:
            if c.id in used:
                continue
            cb = c.bbox
            below = f.bbox[1] - cb[3]  # caption under the figure
            above = cb[1] - f.bbox[3]  # caption over the figure
            d = min(abs(below) if below > -15 else 1e9, abs(above) if above > -15 else 1e9)  # image boxes often overlap their caption a little
            horiz = min(f.bbox[2], cb[2]) - max(f.bbox[0], cb[0])
            if horiz < -20:
                continue
            is_table = bool(TABLE_CAPTION_RE.match(c.text))
            score = d + (40 if is_table else 0) + (0 if below > -15 else 15)
            if d < 120 and score < bestd:
                best, bestd = c, score
        if best is not None:
            f.caption = best
            used.add(best.id)
    counter = Counter()
    for f in figs:
        counter[f.page] += 1
        f.id = f"fig-p{f.page + 1}-{counter[f.page]}"
    return figs


def figure_context(fig: Figure, layout: DocLayout) -> str:
    near = []
    num = None
    if fig.caption:
        m = re.match(r"^\s*\S+\s*([A-Z]?[\dIVX]+(?:\.\d+)*)", fig.caption.text)
        num = m.group(1) if m else None
    for b in layout.blocks:
        if b.kind not in ("P", "LI") or not b.text:
            continue
        mentions = num and re.search(r"\b(fig\.?|figure)\s*" + re.escape(num) + r"\b", b.text, re.I)
        if b.page == fig.page or mentions:
            bb = b.bbox
            dist = 0 if mentions else min(abs(bb[1] - fig.bbox[3]), abs(fig.bbox[1] - bb[3]))
            near.append((0 if mentions else 1, dist, b.text))
    near.sort()
    return " ".join(t for _, _, t in near[:3])[:900]


# ---------------------------------------------------------------------------
def autotag(pdf: pikepdf.Pdf, scans, layout: DocLayout, figs: list[Figure], retag: bool, actions: list, warnings: list):
    root = pdf.Root
    if retag:
        _strip_tags(pdf)
        actions.append("Removed existing (broken) tags before re-tagging")

    struct_root = pdf.make_indirect(Dictionary(Type=Name.StructTreeRoot))
    doc_elem = pdf.make_indirect(Dictionary(Type=Name.StructElem, S=Name.Document, P=struct_root, K=Array()))
    struct_root.K = doc_elem
    nums = []
    next_key = 0

    blocks_by_page = defaultdict(list)
    for b in layout.blocks:
        blocks_by_page[b.page].append(b)
    figs_by_page = defaultdict(list)
    for f in figs:
        figs_by_page[f.page].append(f)

    # element per block / figure, created lazily in reading order
    elem_of = {}
    lbody_of = {}
    page_items = []  # (page, first_op_index, kind, obj)

    counts = Counter()
    for s in scans:
        page = pdf.pages[s.pageno]
        pageobj = page.obj
        ops = s.ops
        if not ops and s.error:
            warnings.append(f"Page {s.pageno + 1}: content could not be read ({s.error}); left untagged.")
            continue
        brk = [0] * (len(ops) + 1)
        for i, ins in enumerate(ops):
            brk[i + 1] = brk[i] + (1 if str(ins.operator) in BREAK_OPS else 0)

        def breaks_between(i, j):  # ops strictly between i and j
            return brk[j] - brk[i + 1] > 0 if j > i + 1 else False

        rec_block = {}
        for b in blocks_by_page[s.pageno]:
            for r in b.recs:
                rec_block[id(r)] = b
        fig_of = {id(f.rec): f for f in figs_by_page[s.pageno]}

        before = defaultdict(list)
        after = defaultdict(list)
        drop = set()
        mcid = 0
        parent_arr = []  # index = mcid -> elem
        mc_targets = []  # (mcid, owner) owner = Block or Figure

        # existing marked content with MCIDs (left over in untagged/retag files) is removed
        if retag:
            depth_stack = []
            for i, ins in enumerate(ops):
                op = str(ins.operator)
                if op in ("BDC", "BMC"):
                    has = False
                    if op == "BDC" and len(ins.operands) > 1:
                        p = ins.operands[1]
                        if isinstance(p, Name):
                            try:
                                p = s.res.Properties[p]
                            except Exception:
                                p = None
                        has = isinstance(p, pikepdf.Dictionary) and "/MCID" in p
                    depth_stack.append(i if has else None)
                    if has:
                        drop.add(i)
                elif op == "EMC" and depth_stack:
                    if depth_stack.pop() is not None:
                        drop.add(i)

        def wrap(i0, i1, tag, props=None):
            if props is None:
                before[i0].append(CSI([Name("/" + tag)], Operator("BMC")))
            else:
                before[i0].append(CSI([Name("/" + tag), props], Operator("BDC")))
            after[i1].append(CSI([], Operator("EMC")))

        # walk records in stream order; group text into runs
        run = None  # [owner, i0, i1, artifact_type]

        def flush():
            nonlocal run, mcid
            if run is None:
                return
            owner, i0, i1, art = run
            if art:
                props = Dictionary(Type=Name.Pagination) if art == "pagination" else None
                wrap(i0, i1, "Artifact", props)
            else:
                tag = owner.kind if owner.kind in ("P", "Caption", "TOCI", "TH", "TD") else ("H%d" % owner.level if owner.kind == "H" else ("LBody" if owner.kind == "LI" else "P"))
                wrap(i0, i1, tag, Dictionary(MCID=mcid))
                mc_targets.append((mcid, owner))
                mcid += 1
            run = None

        for r in s.recs:
            if r.artifact:
                continue
            if r.kind == "text":
                b = rec_block.get(id(r))
                if b is None:
                    art = "plain"
                    owner = None
                elif b.kind == "Artifact":
                    art = "pagination" if any(id(ln) in layout.artifact_lines for ln in b.lines) else "plain"
                    owner = None
                else:
                    art = None
                    owner = b
                same = run is not None and ((run[0] is owner) if owner is not None else (run[0] is None and run[3] == art))
                if same and not breaks_between(run[2], r.i):
                    run[2] = r.i
                    continue
                flush()
                run = [owner, r.i, r.i, art]
                continue
            flush()
            if r.kind in ("image", "form", "inline") and id(r) in fig_of and not fig_of[id(r)].decorative:
                f = fig_of[id(r)]
                wrap(r.i, r.i, "Figure", Dictionary(MCID=mcid))
                mc_targets.append((mcid, f))
                mcid += 1
            elif r.kind == "path":
                wrap(r.start, r.i, "Artifact")
            else:
                wrap(r.i, r.i, "Artifact")
        flush()

        # rewrite the content stream
        new_ops = []
        for i, ins in enumerate(ops):
            new_ops.extend(before.get(i, ()))
            if i not in drop:
                new_ops.append(ins)
            new_ops.extend(after.get(i, ()))
        pageobj.Contents = pdf.make_stream(pikepdf.unparse_content_stream(new_ops))

        # structure elements for this page, in reading order
        owners_in_order = []
        seen = set()
        for m, owner in mc_targets:
            if id(owner) not in seen:
                seen.add(id(owner))
                owners_in_order.append(owner)
        mc_of = defaultdict(list)
        for m, owner in mc_targets:
            mc_of[id(owner)].append(m)
        parent_arr = [None] * mcid
        for owner in owners_in_order:
            e, mc_parent = _make_elem(pdf, owner, pageobj, mc_of[id(owner)])
            elem_of[id(owner)] = e
            lbody_of[id(owner)] = mc_parent
            for m in mc_of[id(owner)]:
                parent_arr[m] = mc_parent
            page_items.append((s.pageno, owner, e))
            counts[owner.kind if isinstance(owner, Block) else "Figure"] += 1
        if mcid:
            pageobj.StructParents = next_key
            nums += [next_key, pdf.make_indirect(Array(parent_arr))]
            next_key += 1

    # assemble the tree: lists and TOC entries get grouped
    k = doc_elem.K
    cur_list = None
    cur_toc = None
    table_rows = {}  # table id -> {row: TR elem}
    cell_x = {}
    for page, owner, e in page_items:
        kind = owner.kind if isinstance(owner, Block) else "Figure"
        if kind in ("TH", "TD"):
            cur_list = cur_toc = None
            if owner.table not in table_rows:
                t_el = pdf.make_indirect(Dictionary(Type=Name.StructElem, S=Name.Table, P=doc_elem, Pg=pdf.pages[page].obj, K=Array()))
                k.append(t_el)
                nrows = max(b.row for b in layout.blocks if b.table == owner.table) + 1
                rows = {}
                for ri in range(nrows):
                    tr = pdf.make_indirect(Dictionary(Type=Name.StructElem, S=Name.TR, P=t_el, Pg=pdf.pages[page].obj, K=Array()))
                    t_el.K.append(tr)
                    rows[ri] = tr
                table_rows[owner.table] = rows
                counts["Table"] += 1
            tr = table_rows[owner.table][owner.row]
            e.P = tr
            tr.K.append(e)
            cell_x[(tr.objgen, e.objgen)] = owner.bbox[0]
            continue
        if kind == "LI":
            if cur_list is None:
                cur_list = pdf.make_indirect(Dictionary(Type=Name.StructElem, S=Name.L, P=doc_elem, K=Array()))
                k.append(cur_list)
            e.P = cur_list
            cur_list.K.append(e)
            continue
        cur_list = None
        if kind == "TOCI":
            if cur_toc is None:
                cur_toc = pdf.make_indirect(Dictionary(Type=Name.StructElem, S=Name.TOC, P=doc_elem, K=Array()))
                k.append(cur_toc)
            e.P = cur_toc
            cur_toc.K.append(e)
            continue
        cur_toc = None
        e.P = doc_elem
        k.append(e)

    # cells left to right within each row, whatever order the PDF drew them in
    for rows in table_rows.values():
        for tr in rows.values():
            cells = sorted(list(tr.K), key=lambda c: cell_x.get((tr.objgen, c.objgen), 0))
            tr.K = Array(cells)

    # annotations (links, form fields, others)
    nlinks = 0
    for s in scans:
        pageobj = pdf.pages[s.pageno].obj
        annots = pageobj.get("/Annots")
        if not annots:
            continue
        for a in annots:
            if not isinstance(a, pikepdf.Dictionary):
                continue
            st = str(a.get("/Subtype", ""))
            if st in ("/Popup", "/PrinterMark") or "/StructParent" in a:
                continue
            rect = [float(v) for v in a.get("/Rect", [0, 0, 0, 0])]
            rect = (min(rect[0], rect[2]), min(rect[1], rect[3]), max(rect[0], rect[2]), max(rect[1], rect[3]))
            role = {"/Link": "Link", "/Widget": "Form"}.get(st, "Annot")
            host = doc_elem
            text = ""
            if role == "Link":
                best, bo = None, 0
                for b in blocks_by_page[s.pageno]:
                    if b.kind == "Artifact" or id(b) not in elem_of:
                        continue
                    o = _overlap(b.bbox, rect)
                    if o > bo:
                        best, bo = b, o
                if best is not None:
                    host = lbody_of[id(best)]
                    text = " ".join(r.text for r in best.recs if _overlap(r.bbox, rect) > 0).strip()
            objr = Dictionary(Type=Name.OBJR, Obj=a, Pg=pageobj)
            le = pdf.make_indirect(Dictionary(Type=Name.StructElem, S=Name("/" + role), P=host, Pg=pageobj, K=Array([objr])))
            if host is doc_elem:
                doc_elem.K.append(le)
            else:
                kk = host.get("/K")
                if not isinstance(kk, pikepdf.Array):
                    host.K = Array([kk]) if kk is not None else Array()
                host.K.append(le)
            a.StructParent = next_key
            nums += [next_key, le]
            next_key += 1
            if role != "Form" and not str(a.get("/Contents", "")).strip():
                uri = ""
                try:
                    uri = str(a.A.get("/URI", "")) if "/A" in a else ""
                except Exception:
                    pass
                a.Contents = pikepdf.String(text or (f"Link to {uri}" if uri else role))
            if role == "Link":
                nlinks += 1

    struct_root.ParentTree = pdf.make_indirect(Dictionary(Nums=Array(nums)))
    struct_root.ParentTreeNextKey = next_key
    root.StructTreeRoot = struct_root
    actions.append(
        "Auto-tagged document: " + ", ".join(f"{v} {k}" for k, v in sorted(counts.items()))
        + (f", {nlinks} links" if nlinks else "")
    )
    return elem_of


def _make_elem(pdf, owner, pageobj, mcids):
    if isinstance(owner, Figure):
        b = owner.bbox
        d = Dictionary(Type=Name.StructElem, S=Name.Figure, Pg=pageobj, K=Array(mcids),
                       A=Dictionary(O=Name.Layout, BBox=Array([round(v, 2) for v in b]), Placement=Name.Block),
                       ID=pikepdf.String(owner.id))
        if owner.alt:
            d.Alt = pikepdf.String(owner.alt)
        e = pdf.make_indirect(d)
        return e, e
    kind = owner.kind
    if kind == "H":
        role = "H%d" % max(1, min(owner.level or 1, 6))
    elif kind in ("TH", "TD"):
        d = Dictionary(Type=Name.StructElem, S=Name("/" + kind), Pg=pageobj, K=Array(mcids))
        if kind == "TH":
            d.A = Dictionary(O=Name.Table, Scope=Name.Column)
        e = pdf.make_indirect(d)
        return e, e
    elif kind in ("Caption", "TOCI", "P"):
        role = kind
    elif kind == "LI":
        li = pdf.make_indirect(Dictionary(Type=Name.StructElem, S=Name.LI, Pg=pageobj, K=Array()))
        body = pdf.make_indirect(Dictionary(Type=Name.StructElem, S=Name.LBody, P=li, Pg=pageobj, K=Array(mcids)))
        li.K.append(body)
        return li, body
    else:
        role = "P"
    e = pdf.make_indirect(Dictionary(Type=Name.StructElem, S=Name("/" + role), Pg=pageobj, K=Array(mcids)))
    return e, e


def _strip_tags(pdf):
    root = pdf.Root
    for key in ("/StructTreeRoot",):
        if key in root:
            del root[key]
    for p in pdf.pages:
        if "/StructParents" in p.obj:
            del p.obj["/StructParents"]
        for a in p.obj.get("/Annots", []) or []:
            if isinstance(a, pikepdf.Dictionary) and "/StructParent" in a:
                del a["/StructParent"]

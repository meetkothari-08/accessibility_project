"""Repair of PDFs that are already tagged (typical Word / InDesign exports):
adds missing figure alt text, turns visually-styled "fake" headings into real
heading tags, and fixes skipped heading levels."""
from __future__ import annotations

from collections import Counter, defaultdict

import pikepdf

from .layout import CAPTION_RE, Block, assign_levels, body_size, build_lines, is_heading_candidate, numbering_depth
from .structure import HEADINGS, Tree, set_role


class _Head:
    def __init__(self, elem, block, level=0, fixed=False, role=""):
        self.elem = elem
        self.block = block
        self.style = block.style
        self.num_depth = numbering_depth(block.text)
        self.level = level
        self.fixed = fixed
        self.role = role
        self.page = block.page
        self.text = block.text


def _block_for(tree, elem, recmap):
    by_page = defaultdict(list)
    for page, mcid in tree.content(elem):
        for r in recmap.get((page, mcid), []):
            if r.kind == "text":
                by_page[page].append(r)
    if not by_page:
        return None
    page = min(by_page)
    recs = sorted(by_page[page], key=lambda r: r.i)
    lines = build_lines(page, recs)
    lines = [ln for ln in lines if ln.text]
    if not lines:
        return None
    return Block(page, lines)


# ---------------------------------------------------------------------------
# Figure clean-up: PowerPoint / Word often tag text boxes, shapes, logos and
# background cards as Figure. Text inside a Figure is hidden from screen
# readers, and decorative shapes shouldn't need alt text.

def _low_detail_image(pdf, objgen, cache={}):
    """Flat-colour images (card backgrounds, shadows, colour bars) are decorative."""
    if objgen in cache:
        return cache[objgen]
    res = False
    try:
        im = pikepdf.PdfImage(pdf.get_object(objgen)).as_pil_image().convert("RGB").resize((64, 64))
        res = len(set(im.getdata())) <= 32
    except Exception:
        res = False
    cache[objgen] = res
    return res


def _hidden_under_opaque_image(pdf, scan, rec) -> bool:
    """True when a later, fully opaque image covers this one (e.g. a flattened
    picture of the whole slide pasted on top), so nobody can see it."""
    def clip(bb):  # only the part on the visible page matters
        p = scan.box
        return (max(bb[0], p[0]), max(bb[1], p[1]), min(bb[2], p[2]), min(bb[3], p[3]))

    b = clip(rec.bbox)
    for r in scan.recs:
        if r.i <= rec.i or r.kind != "image" or not r.xobj_key:
            continue
        c = clip(r.bbox)
        if c[0] - 2 <= b[0] and c[1] - 2 <= b[1] and c[2] + 2 >= b[2] and c[3] + 2 >= b[3]:
            try:
                o = pdf.get_object(r.xobj_key)
                if "/SMask" not in o and "/Mask" not in o and not o.get("/ImageMask", False):
                    return True
            except Exception:
                pass
    return False


def _parent_array(struct_root, key):
    def find(node):
        if "/Nums" in node:
            nums = node.Nums
            for i in range(0, len(nums) - 1, 2):
                if int(nums[i]) == key:
                    return nums[i + 1]
        for kid in node.get("/Kids", []) or []:
            lim = kid.get("/Limits")
            if lim is not None and not (int(lim[0]) <= key <= int(lim[1])):
                continue
            r = find(kid)
            if r is not None:
                return r
        return None
    pt = struct_root.get("/ParentTree")
    return find(pt) if pt is not None else None


def _remove_kid(parent, elem):
    k = parent.get("/K")
    if k is None:
        return
    items = list(k) if isinstance(k, pikepdf.Array) else [k]
    keep = [x for x in items if not (isinstance(x, pikepdf.Object) and x.is_indirect and elem.is_indirect and x.objgen == elem.objgen)]
    parent.K = pikepdf.Array(keep)


def _drop_mcids_from(elem, refs):
    """Remove the given (page, mcid) refs from elem's own /K."""
    from .structure import kids, is_elem
    drop = {m for _, m in refs}
    keep = []
    for x in kids(elem):
        if isinstance(x, int) and int(x) in drop:
            continue
        if isinstance(x, pikepdf.Dictionary) and not is_elem(x) and "/MCID" in x and int(x.MCID) in drop:
            continue
        keep.append(x)
    elem.K = pikepdf.Array(keep)


def artifactize(pdf, scans, page_mcids: dict):
    """Turn tagged content (by MCID) into artifacts in the content streams."""
    from pikepdf import ContentStreamInstruction as CSI, Operator, Name
    root = pdf.Root.StructTreeRoot
    for pageno, mset in page_mcids.items():
        if not mset:
            continue
        s = scans[pageno]
        new = []
        for ins in s.ops:
            if str(ins.operator) == "BDC" and len(ins.operands) > 1:
                props = s._props(ins.operands[1])
                if props is not None and "/MCID" in props and int(props.MCID) in mset:
                    new.append(CSI([Name.Artifact], Operator("BMC")))
                    continue
            new.append(ins)
        pdf.pages[pageno].obj.Contents = pdf.make_stream(pikepdf.unparse_content_stream(new))
        s.ops = new  # later passes must build on this rewrite, not the original
        sp = pdf.pages[pageno].obj.get("/StructParents")
        arr = _parent_array(root, int(sp)) if sp is not None else None
        if arr is not None:
            for m in mset:
                if m < len(arr):
                    arr[m] = None
        for r in s.recs:  # keep the scan in step for later stages
            if r.mcid in mset:
                r.mcid, r.artifact = None, True


def clean_figures(pdf, scans, recmap, actions, warnings):
    tree = Tree(pdf)
    img_pages = defaultdict(set)
    for s in scans:
        for r in s.recs:
            if r.xobj_key:
                img_pages[r.xobj_key].add(s.pageno)
    to_artifact = defaultdict(set)
    removals = []
    n_text = n_dec = 0
    for elem, depth, parent in list(tree.walk()):
        if tree.role(elem) != "Figure":
            continue
        own = tree.own_content(elem)
        children = tree.child_elems(elem)
        has_text = any(r.kind == "text" and r.text.strip() for ref in own for r in recmap.get(ref, []))
        if children or has_text:
            # a text box / shape with text: let its text be read, drop the box graphics
            elem.S = pikepdf.Name("/Div" if children else "/P")
            if "/Alt" in elem and not str(elem.Alt).strip():
                del elem["/Alt"]
            graphic = [ref for ref in own if not any(r.kind == "text" and r.text.strip() for r in recmap.get(ref, []))]
            if graphic and children:
                _drop_mcids_from(elem, graphic)
                for p, m in graphic:
                    to_artifact[p].add(m)
            n_text += 1
            continue
        recs = [r for ref in own for r in recmap.get(ref, [])]
        imgs = [r for r in recs if r.kind in ("image", "inline", "form")]
        paths = [r for r in recs if r.kind in ("path", "shading")]
        page = own[0][0] if own else None
        if not recs:
            decorative = True
        elif imgs:
            big = [r for r in imgs if (r.bbox[2] - r.bbox[0]) * (r.bbox[3] - r.bbox[1]) > 600]
            decorative = not big or all(
                (r.xobj_key and len(img_pages[r.xobj_key]) >= 3) or (r.kind == "image" and r.xobj_key and _low_detail_image(pdf, r.xobj_key))
                or _hidden_under_opaque_image(pdf, scans[page], r)
                for r in big)
        else:
            x0 = min(r.bbox[0] for r in paths); y0 = min(r.bbox[1] for r in paths)
            x1 = max(r.bbox[2] for r in paths); y1 = max(r.bbox[3] for r in paths)
            pa = scans[page].box
            page_area = (pa[2] - pa[0]) * (pa[3] - pa[1])
            decorative = not (len(paths) >= 25 and (x1 - x0) * (y1 - y0) > 0.08 * page_area)  # many paths over a big area = vector chart
        if decorative:
            for p, m in own:
                to_artifact[p].add(m)
            removals.append((parent, elem))
            n_dec += 1
    artifactize(pdf, scans, to_artifact)
    for parent, elem in removals:
        _remove_kid(parent if parent is not None else tree.root, elem)
    # wrappers (e.g. PowerPoint "Float") left empty
    tree = Tree(pdf)
    for elem, depth, parent in list(tree.walk()):
        k = elem.get("/K")
        items = (list(k) if isinstance(k, pikepdf.Array) else [k]) if k is not None else []
        if not items and tree.role(elem) != "Figure":
            _remove_kid(parent if parent is not None else tree.root, elem)
    if n_text:
        actions.append(f"Made the text in {n_text} text box(es) readable (they were tagged as figures, which hides text from screen readers)")
    if n_dec:
        actions.append(f"Marked {n_dec} decorative graphic(s) as artifacts (logos, shapes, background cards)")


def clean_running_text(pdf, scans, recmap, actions):
    """Footers / headers repeated on most pages but tagged as real text
    (slide-master taglines, running titles) become artifacts."""
    import re as _re
    tree = Tree(pdf)
    npages = len(scans)
    if npages < 4:
        return
    cands = defaultdict(list)
    for elem, _, parent in tree.walk():
        if tree.role(elem) != "P" or tree.child_elems(elem):
            continue
        refs = tree.content(elem)
        if not refs:
            continue
        b = _block_for(tree, elem, recmap)
        if b is None:
            continue
        box = scans[b.page].box
        h = box[3] - box[1]
        bb = b.bbox
        if bb[1] > box[3] - 0.1 * h or bb[3] < box[1] + 0.1 * h:
            key = _re.sub(r"\d+", "#", _re.sub(r"\s+", "", b.text.lower()))
            cands[key].append((elem, parent, refs, b.page))
    to_art = defaultdict(set)
    n = 0
    for key, items in cands.items():
        pages = {p for *_, p in items}
        if len(pages) >= max(3, 0.5 * npages) or _re.fullmatch(r"(page)?#+(of#+)?", key or "x"):
            for elem, parent, refs, _ in items:
                for p, m in refs:
                    to_art[p].add(m)
                _remove_kid(parent if parent is not None else tree.root, elem)
                n += 1
    if n:
        artifactize(pdf, scans, to_art)
        actions.append(f"Marked {n} repeated header/footer text item(s) as artifacts")


def fix_rolemap(pdf, actions):
    from .structure import STANDARD
    tree = Tree(pdf)
    missing = {tree.raw_role(e) for e, _, _ in tree.walk() if tree.role(e) not in STANDARD}
    if not missing:
        return
    root = pdf.Root.StructTreeRoot
    if "/RoleMap" not in root:
        root.RoleMap = pikepdf.Dictionary()
    for m in sorted(missing):
        root.RoleMap[pikepdf.Name("/" + m)] = pikepdf.Name("/Span" if m.lower() in ("inline", "span", "char") else "/Div")
    actions.append("Mapped custom tag(s) to standard tags: " + ", ".join(sorted(missing)))


def fix_tables(pdf, actions, warnings):
    tree = Tree(pdf)
    fixed = []
    for elem, _, _ in tree.walk():
        if tree.role(elem) != "Table":
            continue
        rows = []

        def collect(e):
            for k in tree.child_elems(e):
                r = tree.role(k)
                if r == "TR":
                    rows.append(k)
                elif r in ("THead", "TBody", "TFoot"):
                    collect(k)
        collect(elem)
        if not rows or any(tree.role(c) == "TH" for row in rows for c in tree.child_elems(row)):
            continue
        for cell in tree.child_elems(rows[0]):
            if tree.role(cell) == "TD":
                cell.S = pikepdf.Name("/TH")
                cell.A = pikepdf.Dictionary(O=pikepdf.Name("/Table"), Scope=pikepdf.Name("/Column"))
        fixed.append((tree.first_page(elem) or 0) + 1)
    if fixed:
        actions.append(f"Marked the first row as column headers in {len(fixed)} table(s) (pages {', '.join(map(str, fixed))})")
        warnings.append(f"Table headers were set to the first row on page(s) {', '.join(map(str, fixed))}; confirm in Acrobat if a table also has row headers.")


def repair_tagged(pdf: pikepdf.Pdf, scans, engine, title_hint: str, actions: list, warnings: list):
    def build_recmap():
        rm = defaultdict(list)
        for s in scans:
            for r in s.recs:
                if r.mcid is not None:
                    rm[(s.pageno, r.mcid)].append(r)
        return rm

    clean_figures(pdf, scans, build_recmap(), actions, warnings)
    clean_running_text(pdf, scans, build_recmap(), actions)
    recmap = build_recmap()
    fix_rolemap(pdf, actions)
    fix_tables(pdf, actions, warnings)
    tree = Tree(pdf)
    all_lines = []
    for s in scans:
        all_lines += build_lines(s.pageno, [r for r in s.recs if r.kind == "text" and not r.artifact])
    body = body_size([ln for ln in all_lines if ln.text])
    npages = len(scans)

    order = list(tree.walk())
    roles = [tree.role(e) for e, _, _ in order]
    parent_of = {id(e): p for e, _, p in order}

    def inside(elem, kinds):
        p = parent_of.get(id(elem))
        hops = 0
        while p is not None and hops < 50:
            if tree.role(p) in kinds:
                return True
            p = parent_of.get(id(p))
            hops += 1
        return False

    NO_HEADINGS_IN = {"TD", "TH", "TR", "Table", "LI", "LBody", "L", "Caption", "TOC", "TOCI", "Note", "Link"}

    # ---- headings -------------------------------------------------------
    existing, candidates, leaf_ps = [], [], []
    for (elem, depth, parent), role in zip(order, roles):
        if role in HEADINGS:
            b = _block_for(tree, elem, recmap)
            if b is None:
                continue
            lvl = int(role[1]) if role != "H" else 0
            existing.append(_Head(elem, b, lvl, fixed=bool(lvl), role=role))
        elif role == "P" and not tree.child_elems(elem) and not inside(elem, NO_HEADINGS_IN):
            b = _block_for(tree, elem, recmap)
            if b is None or CAPTION_RE.match(b.text):
                continue
            leaf_ps.append(_Head(elem, b, role="P"))
            if is_heading_candidate(b.text, b.size, b.bold, b.caps, len(b.lines), body, b.italic):
                candidates.append(_Head(elem, b, role="P"))

    if is_slide_deck(scans) and not existing:
        heads, title_guess = deck_headings(pdf, tree, scans, leaf_ps, body, parent_of, actions)
        _apply_heads(tree, heads, actions)
        return _figures_stage(pdf, tree, scans, recmap, engine, title_guess or title_hint, actions, warnings, heads, title_guess)
    style_level = {}
    for h in existing:
        if h.level:
            style_level.setdefault(h.style, Counter())[h.level] += 1
    style_level = {s: c.most_common(1)[0][0] for s, c in style_level.items()}
    accepted = []
    for h in candidates:
        if len(existing) >= 3 and h.style not in style_level and not h.num_depth and h.block.size < body * 1.15:
            continue  # document already uses real headings; a stray bold line is probably not one
        if npages > 3 and h.page == 0 and existing:
            continue
        if h.style in style_level:
            h.level, h.fixed = style_level[h.style], True
        accepted.append(h)
    if npages > 3:  # title page: at most one new heading
        first = [h for h in accepted if h.page == 0]
        if len(first) > 1:
            keep = max(first, key=lambda h: h.block.size)
            accepted = [h for h in accepted if h.page != 0 or h is keep]
    pos = {id(e): i for i, (e, _, _) in enumerate(order)}
    heads = sorted(existing + accepted, key=lambda h: pos.get(id(h.elem), 0))
    assign_levels(heads)
    _apply_heads(tree, heads, actions)
    return _figures_stage(pdf, tree, scans, recmap, engine, title_hint, actions, warnings, heads, None)


def _apply_heads(tree, heads, actions):
    promoted = relevelled = 0
    for h in heads:
        new_role = "H%d" % h.level
        if h.role == "P":
            promoted += 1
        elif h.role != new_role:
            relevelled += 1
        if tree.raw_role(h.elem) != new_role:
            set_role(h.elem, new_role)
    if promoted:
        actions.append(f"Tagged {promoted} visually-styled paragraph(s) as headings")
    if relevelled:
        actions.append(f"Fixed {relevelled} heading level(s) (skipped levels or generic H)")


# ---------------------------------------------------------------------------
# Slide decks (PowerPoint / Keynote / Google Slides exports)

def is_slide_deck(scans) -> bool:
    if len(scans) < 3:
        return False
    wide = sum(1 for s in scans if (s.box[2] - s.box[0]) >= 1.25 * (s.box[3] - s.box[1]))
    return wide >= 0.8 * len(scans)


def deck_headings(pdf, tree, scans, leaf_ps, body, parent_of, actions):
    """One H1 per slide (its title), an optional H2 subtitle under it, and H3
    for short bold card/box headings. Titles are moved first in reading order."""
    by_page = defaultdict(list)
    for h in leaf_ps:
        by_page[h.page].append(h)
    heads = []
    title_guess = ""
    moved = 0
    for page, items in sorted(by_page.items()):
        box = scans[page].box
        ph = box[3] - box[1]
        top_zone = box[3] - 0.32 * ph

        def ok_text(h):
            t = h.text
            alpha = sum(c.isalpha() for c in t)
            return alpha >= 3 and sum(c.isdigit() for c in t) <= alpha and len(t) <= 160 and "@" not in t and "://" not in t

        sized = [h for h in items if ok_text(h)]
        if not sized:
            continue
        top = [h for h in sized if h.block.bbox[3] >= top_zone]
        pool = top or sized
        tmax = max(h.block.size for h in pool)
        if tmax < body * 1.35:
            continue
        # the title may span several tagged paragraphs (two-line titles in different colours)
        title = max((h for h in pool if h.block.size >= 0.85 * tmax), key=lambda h: h.block.bbox[3])
        title_parts = [title]
        for h in sorted((h for h in sized if h is not title and h.block.size >= 0.85 * tmax), key=lambda h: -h.block.bbox[3]):
            if title_parts[-1].block.bbox[1] - h.block.bbox[3] < 1.0 * tmax:  # stacked directly below
                title_parts.append(h)
        if len(title_parts) > 1 and page == 0:
            title_guess = " ".join(h.text for h in title_parts)
        elif page == 0:
            title_guess = title.text
        title.level = 1
        heads.append(title)
        if len(title_parts) > 1:
            title.text = " ".join(h.text for h in title_parts)  # bookmark shows the whole title
            for extra in title_parts[1:]:
                extra.level = 1
                extra.no_outline = True
                heads.append(extra)
        used = {id(h) for h in title_parts}
        # subtitle: next prominent text near the top
        rest = [h for h in sized if id(h) not in used]
        subs = [h for h in rest if h.block.bbox[3] >= box[3] - 0.42 * ph and h.block.size >= body * 1.25 and len(h.block.lines) <= 2]
        sub = max(subs, key=lambda h: h.block.bbox[3]) if subs else None  # topmost
        if sub is not None:
            # one of several matching cards in a row is not a subtitle
            row_mates = [h for h in rest if h is not sub and abs(h.block.bbox[3] - sub.block.bbox[3]) < 0.8 * sub.block.size
                         and abs(h.block.size - sub.block.size) < 1.5]
            if row_mates:
                sub = None
        if sub is not None and page != 0:
            sub.level = 2
            heads.append(sub)
            used.add(id(sub))
        # card / box headings
        if page != 0:
            for h in rest:
                if id(h) in used:
                    continue
                b = h.block
                words = len(h.text.split())
                t = h.text.strip()
                if not t[:1].isalnum() or sum(c.isdigit() for c in t) >= sum(c.isalpha() for c in t):
                    continue  # "$0 surcharge", "(70% FLA)", "933.33 kW avg": callouts, not headings
                if b.bold and b.size >= body * 1.1 and words <= 9 and len(b.lines) <= 3 and not h.text.rstrip().endswith((".", ",", ";", ":")) and b.size < tmax:
                    h.level = 3 if sub is not None else 2
                    heads.append(h)
        moved += _title_first(tree, title, sub, parent_of)
    # outline order: page, then level, then position on the slide
    heads.sort(key=lambda h: (h.page, h.level, -round(h.block.bbox[3] / 25), h.block.bbox[0]))
    prev_page, prev = -1, 0
    for h in heads:
        if h.page != prev_page:
            prev = 0
            prev_page = h.page
        h.level = max(1, min(h.level, prev + 1))
        prev = h.level
    if moved:
        actions.append(f"Moved the slide title to the start of the reading order on {moved} slide(s)")
    return heads, title_guess


def _top_ancestor(elem, parent_of, doc):
    cur = elem
    hops = 0
    while hops < 50:
        p = parent_of.get(id(cur))
        if p is None or (doc is not None and p.is_indirect and doc.is_indirect and p.objgen == doc.objgen):
            return cur
        cur = p
        hops += 1
    return cur


def _title_first(tree, title, sub, parent_of) -> int:
    """Move the containers holding the slide title (and subtitle) before the
    slide's other content in the Document element."""
    root_kids = tree.child_elems(tree.root)
    doc = root_kids[0] if len(root_kids) == 1 else None
    holder = doc if doc is not None else tree.root
    k = holder.get("/K")
    if not isinstance(k, pikepdf.Array):
        return 0
    items = list(k)

    def idx_of(e):
        for i, x in enumerate(items):
            if isinstance(x, pikepdf.Dictionary) and x.is_indirect and e.is_indirect and x.objgen == e.objgen:
                return i
        return None

    page = title.page
    page_idx = [i for i, x in enumerate(items) if isinstance(x, pikepdf.Dictionary) and "/S" in x and tree.first_page(x) == page]
    if not page_idx:
        return 0
    first = min(page_idx)
    targets = [_top_ancestor(title.elem, parent_of, doc)]
    if sub is not None:
        targets.append(_top_ancestor(sub.elem, parent_of, doc))
    changed = False
    for offset, t in enumerate(targets):
        i = idx_of(t)
        if i is None or i == first + offset:
            continue
        x = items.pop(i)
        items.insert(first + offset, x)
        changed = True
    if changed:
        holder.K = pikepdf.Array(items)
    return 1 if changed else 0


def _figures_stage(pdf, tree, scans, recmap, engine, title_hint, actions, warnings, heads, title_guess):
    order = list(tree.walk())
    roles = [tree.role(e) for e, _, _ in order]
    figures = []
    n = Counter()
    page_text = defaultdict(list)
    for (elem, _, _), role in zip(order, roles):
        if role in ("P", "LI", "LBody", "Caption"):
            b = _block_for(tree, elem, recmap)
            if b is not None:
                page_text[b.page].append((b, role))
    for k, ((elem, _, _), role) in enumerate(zip(order, roles)):
        if role != "Figure":
            continue
        refs = tree.content(elem)
        page = refs[0][0] if refs else tree.page_of(elem)
        recs = [r for p, m in refs for r in recmap.get((p, m), [])]
        bbox = None
        vis = [r for r in recs if r.kind != "text"] or recs
        if vis:
            bbox = (min(r.bbox[0] for r in vis), min(r.bbox[1] for r in vis), max(r.bbox[2] for r in vis), max(r.bbox[3] for r in vis))
        elif "/A" in elem:
            try:
                attrs = elem.A if isinstance(elem.A, pikepdf.Dictionary) else elem.A[0]
                bbox = tuple(float(v) for v in attrs.BBox)
            except Exception:
                bbox = None
        if page is None:
            page = 0
        n[page] += 1
        fid = str(elem.get("/ID")) if elem.get("/ID") is not None else f"fig-p{page + 1}-{n[page]}"
        elem.ID = pikepdf.String(fid)
        alt = str(elem.get("/Alt", "") or elem.get("/ActualText", "") or "")
        rec = {"id": fid, "page": page + 1, "alt": alt, "source": "existing", "needs_review": False, "caption": "", "thumb": "", "elem": elem}
        if alt.strip():
            if engine and bbox:
                try:
                    rec["thumb"] = engine.thumbnail(page, bbox)
                except Exception:
                    pass
            figures.append(rec)
            continue
        caption = ""
        for j in list(range(k + 1, min(k + 4, len(order)))) + list(range(k - 1, max(k - 4, -1), -1)):
            if roles[j] in ("Caption", "P"):
                b = _block_for(tree, order[j][0], recmap)
                if b is not None and CAPTION_RE.match(b.text):
                    caption = b.text
                    break
        context = " ".join(b.text for b, _ in page_text.get(page, [])[:3])[:900]
        rec["caption"] = caption
        if bbox is None:
            warnings.append(f"Figure {fid}: could not locate it on the page (empty figure tag); add alt text manually.")
            rec["needs_review"] = True
            figures.append(rec)
            continue
        info = engine.describe({"page": page, "bbox": bbox, "caption": caption, "context": context, "title": title_hint}) if engine else {"alt": "", "source": "none", "needs_review": True}
        rec.update({k2: info.get(k2) for k2 in ("alt", "source", "needs_review", "thumb") if k2 in info})
        if info.get("decorative"):
            rec["needs_review"] = True
            rec["note"] = "AI judged this decorative; mark it as an artifact in Acrobat (or write alt text)."
        if rec["alt"]:
            elem.Alt = pikepdf.String(rec["alt"])
        figures.append(rec)
    added = sum(1 for f in figures if f["source"] not in ("existing",) and f["alt"])
    if added:
        actions.append(f"Added alt text to {added} figure(s)")

    # untagged images in a tagged document
    loose = sum(1 for s in scans for r in s.recs if r.kind in ("image", "inline") and r.mcid is None and not r.artifact
                and (r.bbox[2] - r.bbox[0]) * (r.bbox[3] - r.bbox[1]) > 2500)
    if loose:
        warnings.append(f"{loose} image(s) are not tagged at all; use --retag or tag them in Acrobat.")

    outline = [(h.level, h.text, h.page, h.block.bbox[3]) for h in heads if not getattr(h, "no_outline", False)]
    return figures, outline, title_guess

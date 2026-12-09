"""Accessibility checker.

Implements the machine-checkable items that matter most for WCAG 2.1 AA /
PDF/UA (the same ground Acrobat's Full Check and PAC cover), and lists the
items only a person can judge. Produces a weighted score out of 100.
"""
from __future__ import annotations

import re
from collections import Counter

import pikepdf

from .interp import scan_document
from .structure import HEADINGS, STANDARD, Tree, kids, is_elem

BAD_TITLE_RE = re.compile(r"(\.(docx?|tex|pdf|dvi|rtf|pptx?)$)|^(untitled|microsoft word|document\d*|slide \d+|title|thesis)$|^microsoft word -", re.I)

MANUAL_CHECKS = [
    "Alt text is accurate and conveys the figure's meaning (AI drafts should be spot-checked)",
    "Reading order is logical (especially multi-column pages, sidebars, footnotes)",
    "Tables: header cells correctly identified and data tables tagged as tables",
    "Color is not the only way information is conveyed; text contrast is sufficient",
    "Equations have meaningful alternate text",
]


def _check(cid, name, status, weight, detail="", critical=False, score=None):
    return {"id": cid, "name": name, "status": status, "weight": weight, "detail": detail, "critical": critical,
            "score": score if score is not None else (1.0 if status == "pass" else 0.0)}


def good_title(t: str | None) -> bool:
    if not t:
        return False
    t = t.strip()
    return len(t) >= 4 and not BAD_TITLE_RE.search(t)


def doc_title(pdf: pikepdf.Pdf) -> str:
    t = ""
    try:
        t = str(pdf.docinfo.get("/Title", "")) if pdf.docinfo is not None else ""
    except Exception:
        t = ""
    if not t:
        try:
            with pdf.open_metadata() as m:
                t = m.get("dc:title", "") or ""
        except Exception:
            pass
    return t.strip()


def audit(path: str, scans=None, pdf: pikepdf.Pdf | None = None) -> dict:
    own = pdf is None
    if own:
        pdf = pikepdf.open(path)
    try:
        return _audit(pdf, path, scans)
    finally:
        if own:
            pdf.close()


def _audit(pdf: pikepdf.Pdf, path: str, scans) -> dict:
    scans = scans or scan_document(pdf, path)
    tree = Tree(pdf)
    root = pdf.Root
    npages = len(pdf.pages)
    checks = []
    facts = {"pages": npages}

    # --- text / scanned ---------------------------------------------------
    text_chars = Counter()
    untagged = 0
    total = 0
    unmapped = 0
    image_only_pages = []
    for s in scans:
        tchars = sum(len(r.text.strip()) for r in s.recs if r.kind == "text")
        text_chars[s.pageno] = tchars
        big_img = any(r.kind in ("image", "inline") and _area(r.bbox) > 0.4 * _area(s.box) for r in s.recs)
        if tchars < 15 and big_img:
            image_only_pages.append(s.pageno + 1)
        for r in s.recs:
            if r.kind == "text" and r.text.strip():
                n = len(r.text.strip())
                total += n
                unmapped += r.unmapped
                if r.mcid is None and not r.artifact:
                    untagged += n
    facts["text_chars"] = total
    if image_only_pages:
        checks.append(_check("text", "Pages contain real text (not scanned images)", "fail", 10,
                             f"{len(image_only_pages)} page(s) look scanned with no text layer: {image_only_pages[:15]}. Run OCR first.", critical=True))
    else:
        checks.append(_check("text", "Pages contain real text (not scanned images)", "pass", 10))

    # --- tagged -----------------------------------------------------------
    marked = bool(root.get("/MarkInfo") is not None and root.MarkInfo.get("/Marked", False))
    tagged = tree.exists
    facts["tagged"] = tagged
    checks.append(_check("tagged", "Document is tagged (has a structure tree)", "pass" if tagged and marked else "fail", 15,
                         "" if tagged else "No tags: screen readers get no headings, figures or reading order.", critical=True))

    if tagged:  # every marked-content id on a page must resolve to a structure element
        from .repair import _parent_array
        broken = 0
        sroot = root.StructTreeRoot
        for s in scans:
            ids = {r.mcid for r in s.recs if r.mcid is not None}
            if not ids:
                continue
            sp = pdf.pages[s.pageno].obj.get("/StructParents")
            arr = _parent_array(sroot, int(sp)) if sp is not None else None
            for m in ids:
                if arr is None or m >= len(arr) or arr[m] is None:
                    broken += 1
        checks.append(_check("links_tree", "Tagged content links to the tag tree (parent tree intact)", "pass" if not broken else "fail", 6,
                             f"{broken} tagged item(s) point to no tag" if broken else "", critical=bool(broken)))

    if total:
        ratio = 1 - untagged / total
        st = "pass" if ratio >= 0.99 else ("warn" if ratio >= 0.9 else "fail")
        checks.append(_check("content", "All text is tagged or marked as artifact", st, 8,
                             f"{ratio:.0%} of text is tagged", score=ratio if tagged else 0.0))

    # --- metadata ---------------------------------------------------------
    title = doc_title(pdf)
    facts["title"] = title
    checks.append(_check("title", "Document title is set", "pass" if good_title(title) else "fail", 6,
                         f'"{title}"' if title else "Missing", critical=False))
    vp = root.get("/ViewerPreferences")
    ddt = bool(vp is not None and vp.get("/DisplayDocTitle", False))
    checks.append(_check("ddt", "Title shown in window title bar (DisplayDocTitle)", "pass" if ddt else "fail", 2))
    lang = str(root.get("/Lang", "")) if root.get("/Lang") is not None else ""
    facts["lang"] = lang
    checks.append(_check("lang", "Document language is set", "pass" if lang.strip() else "fail", 6, lang or "Missing"))

    # --- structure: figures / headings / tables / lists -----------------
    figures = []
    headings = []
    tables = []
    lists_bad = 0
    nonstandard = set()
    if tagged:
        for elem, depth, parent in tree.walk():
            role = tree.role(elem)
            raw = tree.raw_role(elem)
            if raw not in STANDARD and role == raw:
                nonstandard.add(raw)
            if role == "Figure":
                alt = elem.get("/Alt") or elem.get("/ActualText")
                figures.append({"page": (tree.first_page(elem) or 0) + 1, "alt": str(alt) if alt is not None else "",
                                "id": str(elem.get("/ID", "")) if elem.get("/ID") is not None else ""})
            elif role in HEADINGS:
                headings.append({"level": int(role[1]) if role != "H" else 0, "role": role,
                                 "page": (tree.first_page(elem) or 0) + 1})
            elif role == "Table":
                has_th = any(tree.role(e) == "TH" for e, _, _ in _subtree(tree, elem))
                tables.append({"page": (tree.first_page(elem) or 0) + 1, "has_th": has_th})
            elif role == "L":
                if not any(tree.role(k) == "LI" for k in tree.child_elems(elem)):
                    lists_bad += 1

    # untagged images in a tagged doc are also figures without alt
    if tagged:
        untagged_imgs = sum(1 for s in scans for r in s.recs if r.kind in ("image", "inline", "form") and r.mcid is None and not r.artifact and _area(r.bbox) > 400)
    else:  # untagged: count likely figures (skip logos repeated in running headers)
        pages_of = {}
        for s in scans:
            for r in s.recs:
                if r.xobj_key:
                    pages_of.setdefault(r.xobj_key, set()).add(s.pageno)
        untagged_imgs = sum(1 for s in scans for r in s.recs if r.kind in ("image", "inline") and _area(r.bbox) > 400
                            and not (r.xobj_key and len(pages_of[r.xobj_key]) >= 3))
    with_alt = sum(1 for f in figures if f["alt"].strip())
    nfig = len(figures) + untagged_imgs
    facts["figures"] = nfig
    if nfig == 0:
        checks.append(_check("alt", "Figures have alternate text", "na", 15, "No figures found"))
    else:
        frac = with_alt / nfig
        checks.append(_check("alt", "Figures have alternate text", "pass" if frac == 1 else "fail", 15,
                             f"{with_alt} of {nfig} figures have alt text", critical=frac < 1, score=frac))

    facts["headings"] = len(headings)
    if npages >= 2 and total > 1500:
        checks.append(_check("headings", "Headings are tagged", "pass" if headings else "fail", 12,
                             f"{len(headings)} heading(s)" if headings else "No headings: users can't navigate by section.", critical=not headings))
    else:
        checks.append(_check("headings", "Headings are tagged", "pass" if headings else "na", 12, f"{len(headings)} heading(s)"))
    if headings:
        skips, prev, generic = 0, 0, 0
        for h in headings:
            if h["level"] == 0:
                generic += 1
                continue
            if prev and h["level"] > prev + 1:
                skips += 1
            if not prev and h["level"] > 1:
                skips += 1
            prev = h["level"]
        ok = skips == 0 and (generic == 0 or generic == len(headings))
        detail = []
        if skips:
            detail.append(f"{skips} skipped level(s) (e.g. H1 followed by H3)")
        if generic and generic != len(headings):
            detail.append("mixes generic H with numbered H1-H6")
        checks.append(_check("hlevels", "Heading levels are nested correctly", "pass" if ok else "fail", 6, "; ".join(detail)))

    if tables:
        bad = [t["page"] for t in tables if not t["has_th"]]
        checks.append(_check("tables", "Tables have header cells", "pass" if not bad else "fail", 5,
                             f"tables without TH on pages {bad[:10]}" if bad else f"{len(tables)} table(s)"))
    if lists_bad:
        checks.append(_check("lists", "Lists contain list items", "fail", 2, f"{lists_bad} list(s) without LI"))
    if nonstandard:
        checks.append(_check("rolemap", "Custom tags are mapped to standard tags", "fail", 3, ", ".join(sorted(nonstandard))[:200]))

    # --- navigation -------------------------------------------------------
    has_outline = "/Outlines" in root and root.Outlines.get("/First") is not None
    if npages > 20:
        checks.append(_check("bookmarks", "Bookmarks present (long document)", "pass" if has_outline else "fail", 4))
    else:
        checks.append(_check("bookmarks", "Bookmarks present (long document)", "pass" if has_outline else "na", 4))

    # --- annotations ------------------------------------------------------
    annot_pages, tabs_bad, links, links_untagged = 0, 0, 0, 0
    for p in pdf.pages:
        annots = p.obj.get("/Annots")
        if not annots:
            continue
        real = [a for a in annots if isinstance(a, pikepdf.Dictionary) and str(a.get("/Subtype", "")) not in ("/Popup", "/PrinterMark")]
        if not real:
            continue
        annot_pages += 1
        if str(p.obj.get("/Tabs", "")) != "/S":
            tabs_bad += 1
        for a in real:
            if str(a.get("/Subtype", "")) == "/Link":
                links += 1
                if "/StructParent" not in a:
                    links_untagged += 1
    if annot_pages:
        checks.append(_check("tabs", "Tab order follows structure", "pass" if not tabs_bad else "fail", 2, f"{tabs_bad} page(s) without /Tabs /S" if tabs_bad else ""))
    if links:
        checks.append(_check("links", "Links are tagged", "pass" if not links_untagged else "fail", 4, f"{links_untagged} of {links} links untagged" if links_untagged else f"{links} link(s)"))

    # --- fonts ------------------------------------------------------------
    not_embedded = set()
    for s in scans:
        for k, f in s.fontfacts.items():
            if not f.get("embedded", True):
                not_embedded.add(f.get("base", k))
    checks.append(_check("fonts", "Fonts are embedded", "pass" if not not_embedded else "warn", 3,
                         ", ".join(sorted(not_embedded))[:200] if not_embedded else "", score=1.0 if not not_embedded else 0.5))
    if total:
        bad_ratio = unmapped / max(total + unmapped, 1)
        checks.append(_check("unicode", "Text maps to Unicode (readable by screen readers)", "pass" if bad_ratio < 0.01 else "fail", 4,
                             f"{unmapped} character(s) without Unicode mapping" if unmapped else ""))

    # --- security ---------------------------------------------------------
    if pdf.is_encrypted:
        ok = pdf.allow.accessibility if hasattr(pdf.allow, "accessibility") else True
        checks.append(_check("security", "Security settings allow assistive technology", "pass" if ok else "fail", 3))

    applicable = [c for c in checks if c["status"] != "na"]
    wsum = sum(c["weight"] for c in applicable) or 1
    score = round(100 * sum(c["weight"] * c["score"] for c in applicable) / wsum, 1)
    critical_fail = [c["name"] for c in applicable if c["critical"] and c["status"] == "fail"]
    return {
        "file": path,
        "score": score,
        "critical_failures": critical_fail,
        "checks": checks,
        "figures": figures,
        "headings": headings,
        "facts": facts,
        "manual_checks": MANUAL_CHECKS,
    }


def _area(b):
    return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])


def _subtree(tree, elem):
    for k in tree.child_elems(elem):
        yield k, 0, elem
        yield from _subtree(tree, k)

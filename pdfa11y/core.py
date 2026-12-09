"""The remediation pipeline: check -> tag or repair -> alt text -> fix
metadata -> bookmarks -> re-check -> decide ready / needs review."""
from __future__ import annotations

import json
import os
import time

import pikepdf

from .alttext import AltTextEngine
from .audit import audit, doc_title, good_title
from .fixes import apply_doc_fixes, build_bookmarks
from .interp import scan_document
from .layout import DocLayout
from .repair import repair_tagged
from .structure import Tree
from .tagger import autotag, figure_context, find_figures

READY_SCORE = 90.0


def _title_hint(pdf, layout: DocLayout | None, outline) -> str:
    t = doc_title(pdf)
    if good_title(t):
        return t
    if layout is not None:
        first = [b for b in layout.blocks if b.page == 0 and b.kind not in ("Artifact", "TOCI") and b.text]
        heads = [b for b in first if b.kind == "H"]
        if heads:
            return heads[0].text
        big = [b for b in first if len(b.text.split()) >= 3]
        if big:
            return max(big, key=lambda b: b.size).text
    for level, text, page, _ in outline or []:
        if page == 0 or level == 1:
            return text
    return ""


def _id_tree(pdf, figures):
    pairs = sorted((f["id"], f["elem"]) for f in figures if f.get("elem") is not None and f.get("id"))
    if not pairs:
        return
    names = pikepdf.Array()
    for k, e in pairs:
        names.append(pikepdf.String(k))
        names.append(e)
    pdf.Root.StructTreeRoot.IDTree = pdf.make_indirect(pikepdf.Dictionary(Names=names))


def remediate(inp: str, out: str, alt_backend: str = "auto", model: str = "gemma3:4b", lang: str = "en-US",
              retag: bool | None = None, ollama_host: str = "http://localhost:11434", log=print,
              api_key: str | None = None, gemini_model: str | None = None) -> dict:
    t0 = time.time()
    actions, warnings = [], []
    log(f"  checking {os.path.basename(inp)} ...")
    before = audit(inp)
    pdf = pikepdf.open(inp)
    scans = scan_document(pdf, inp)

    tree = Tree(pdf)
    mode = "repair"
    if not tree.exists:
        mode = "autotag"
    elif retag is None:
        n_elems = sum(1 for _ in tree.walk())
        content = next((c for c in before["checks"] if c["id"] == "content"), None)
        tagged_ratio = content["score"] if content else 1.0
        if n_elems < 3 or tagged_ratio < 0.75:
            mode = "retag"
            warnings.append(f"Existing tags were incomplete ({tagged_ratio:.0%} of text tagged); the document was re-tagged from scratch.")
    elif retag:
        mode = "retag"

    engine = None
    if alt_backend != "none":
        engine = AltTextEngine(inp, backend=alt_backend, model=model, host=ollama_host,
                               api_key=api_key, gemini_model=gemini_model or "")
        if engine.notice:
            warnings.append(engine.notice)

    figures, outline = [], []
    if mode in ("autotag", "retag"):
        layout = DocLayout(scans)
        title = _title_hint(pdf, layout, None)
        figs = find_figures(scans, layout, warnings)
        log(f"  {len(layout.headings)} headings, {len(figs)} figures found; writing alt text ({engine.backend if engine else 'none'}) ...")
        for f in figs:
            info = {"alt": "", "source": "none", "needs_review": True, "thumb": ""}
            if engine:
                info = engine.describe({"page": f.page, "bbox": f.bbox, "caption": f.caption.text if f.caption else "",
                                        "context": figure_context(f, layout), "title": title})
            f.alt = info.get("alt", "")
            f.decorative = info.get("decorative", False)
            figures.append({"id": f.id, "page": f.page + 1, "alt": f.alt, "source": info.get("source"),
                            "needs_review": info.get("needs_review", True) and not f.decorative, "decorative": f.decorative,
                            "caption": f.caption.text if f.caption else "", "thumb": info.get("thumb", ""), "_fig": f})
        elem_of = autotag(pdf, scans, layout, figs, retag=(mode == "retag"), actions=actions, warnings=warnings)
        for rec in figures:
            rec["elem"] = elem_of.get(id(rec.pop("_fig")))
        outline = [(b.level, b.text, b.page, b.bbox[3]) for b in layout.headings]
        dec = sum(1 for f in figures if f["decorative"])
        if dec:
            actions.append(f"Marked {dec} decorative image(s) as artifacts")
        if any(f["alt"] for f in figures):
            actions.append(f"Added alt text to {sum(1 for f in figures if f['alt'])} figure(s)")
        tables = [b for b in layout.blocks if b.kind == "Caption" and b.text.lower().startswith("table")]
        tagged_pages = {b.page for b in layout.blocks if b.kind in ("TH", "TD")}
        untagged = sorted({b.page + 1 for b in tables if b.page not in tagged_pages})
        if untagged:
            warnings.append("Table(s) found on page(s) " + ", ".join(map(str, untagged))
                            + ": tagged as text. Check them in Acrobat and tag as real tables (Table/TR/TH/TD).")
        if tagged_pages:
            warnings.append("Auto-tagged table(s) on page(s) " + ", ".join(str(p + 1) for p in sorted(tagged_pages))
                            + " with the first row as column headers; give them a quick look.")
    else:
        title = _title_hint(pdf, None, None)
        figures, outline, guess = repair_tagged(pdf, scans, engine, title, actions, warnings)
        if not title:
            title = guess or _title_hint(pdf, None, outline)

    apply_doc_fixes(pdf, title, lang, actions)
    build_bookmarks(pdf, outline, actions)
    _id_tree(pdf, figures)
    if engine:
        if engine.failures:
            warnings.append(f"AI alt text failed for {len(engine.failures)} figure(s), so captions were used "
                            f"(first error: {engine.failures[0]}).")
        engine.close()
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    pdf.save(out)
    pdf.close()

    for f in figures:
        f.pop("elem", None)
    result = {
        "input": inp,
        "output": out,
        "mode": mode,
        "before": before,
        "after": audit(out),
        "actions": actions,
        "warnings": warnings,
        "figures": figures,
        "outline": [{"level": l, "text": t, "page": p + 1} for l, t, p, _ in outline],
        "seconds": round(time.time() - t0, 1),
    }
    decide(result)
    return result


def decide(result: dict) -> dict:
    """Set status (ready / needs_review) and the reasons, from the latest audit."""
    after = result["after"]
    reasons = []
    if after["score"] < READY_SCORE:
        reasons.append(f"automated score {after['score']} is below {READY_SCORE}")
    if after["critical_failures"]:
        reasons.append("critical: " + "; ".join(after["critical_failures"]))
    nrev = [f["id"] for f in result["figures"] if f.get("needs_review")]
    if nrev:
        reasons.append(f"{len(nrev)} figure(s) need alt text review")
    if any("Table(s)" in w for w in result["warnings"]):
        reasons.append("tables need manual tagging check")
    result["reasons"] = reasons
    result["status"] = "ready" if not reasons else "needs_review"
    return result


def apply_review(result: dict, alt: dict, actual_text: dict | None = None) -> dict:
    """Write a reviewer's alt text / text corrections into the output PDF,
    mark those figures reviewed, re-check and re-decide."""
    apply_alt(result["output"], alt or {}, None, actual_text)
    for f in result["figures"]:
        if f["id"] in (alt or {}):
            f["alt"] = alt[f["id"]].strip()
            f["needs_review"] = not f["alt"]
            f["source"] = "reviewed"
    result["after"] = audit(result["output"])
    if alt or actual_text:
        result["actions"] = [a for a in result["actions"] if not a.startswith("Reviewer")] + [
            f"Reviewer saved alt text for {len(alt or {})} figure(s)" + (f" and {len(actual_text)} text correction(s)" if actual_text else "")]
    return decide(result)


def apply_alt(pdf_path: str, edits: dict, out: str | None = None, actual_text: dict | None = None) -> int:
    """edits: {figure_id: alt_text}. actual_text: {text as extracted: corrected text}
    for text a screen reader would misread (fonts with broken character maps).
    Writes the reviewer's corrections into the PDF."""
    pdf = pikepdf.open(pdf_path, allow_overwriting_input=True)
    tree = Tree(pdf)
    n = 0
    for elem, _, _ in tree.walk():
        fid = str(elem.get("/ID", "")) if elem.get("/ID") is not None else ""
        if fid in edits and edits[fid] is not None:
            elem.Alt = pikepdf.String(edits[fid].strip())
            n += 1
    if actual_text:
        from collections import defaultdict
        from .repair import _block_for
        scans = scan_document(pdf, pdf_path)
        recmap = defaultdict(list)
        for s in scans:
            for r in s.recs:
                if r.mcid is not None:
                    recmap[(s.pageno, r.mcid)].append(r)
        import re as _re

        def norm(t):  # ignore private-use glyphs (decorative ligatures) and spacing
            return " ".join(_re.sub("[\ue000-\uf8ff]", "", t).split())
        wanted = {norm(k): v for k, v in actual_text.items()}
        for elem, _, _ in tree.walk():
            if tree.child_elems(elem):
                continue
            b = _block_for(tree, elem, recmap)
            if b is not None and norm(b.text) in wanted:
                elem.ActualText = pikepdf.String(wanted[norm(b.text)])
                n += 1
        try:  # bookmarks made from the misread text
            with pdf.open_outline() as ol:
                stack = list(ol.root)
                while stack:
                    it = stack.pop()
                    if norm(it.title) in wanted:
                        it.title = wanted[norm(it.title)]
                    stack.extend(it.children)
        except Exception:
            pass
    pdf.save(out or pdf_path)
    pdf.close()
    return n

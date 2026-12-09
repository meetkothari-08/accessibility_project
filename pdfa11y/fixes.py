"""Document-level fixes shared by both modes: title, language, viewer
preferences, tab order and bookmarks."""
from __future__ import annotations

import re

import pikepdf
from pikepdf import Name, OutlineItem

from .audit import doc_title, good_title


def clean_title(t: str) -> str:
    t = re.sub(r"\s+", " ", t).strip(" .:-")
    if t.isupper() and len(t) > 12:  # all-caps thesis titles read badly; use title case
        small = {"a", "an", "and", "as", "at", "by", "for", "from", "in", "of", "on", "or", "the", "to", "with", "via", "vs"}
        words = t.lower().split()
        orig = t.split()
        t = " ".join(
            o if any(ch.isdigit() for ch in o)  # keep "4CP", "12CP", "2026" as written
            else (w if (i and w in small) else (w[:1].upper() + w[1:]))
            for i, (w, o) in enumerate(zip(words, orig)))
    return t[:250]


def apply_doc_fixes(pdf: pikepdf.Pdf, title_candidate: str | None, lang: str, actions: list):
    root = pdf.Root
    current = doc_title(pdf)
    if not good_title(current):
        new = clean_title(title_candidate or "")
        if new:
            pdf.docinfo[Name.Title] = new
            try:
                with pdf.open_metadata(set_pikepdf_as_editor=False) as m:
                    m["dc:title"] = new
            except Exception:
                pass
            actions.append(f'Set document title: "{new}"' + (f' (was "{current}")' if current else ""))
    else:
        # make sure XMP agrees with Info
        try:
            with pdf.open_metadata(set_pikepdf_as_editor=False) as m:
                if not m.get("dc:title"):
                    m["dc:title"] = current
        except Exception:
            pass
    if not str(root.get("/Lang", "")).strip():
        root.Lang = pikepdf.String(lang)
        actions.append(f"Set document language: {lang}")
    vp = root.get("/ViewerPreferences")
    if vp is None:
        root.ViewerPreferences = pikepdf.Dictionary()
        vp = root.ViewerPreferences
    if not vp.get("/DisplayDocTitle", False):
        vp.DisplayDocTitle = True
        actions.append("Show document title in window title bar")
    mi = root.get("/MarkInfo")
    if mi is None:
        root.MarkInfo = pikepdf.Dictionary(Marked=True)
    else:
        mi.Marked = True
        if "/Suspects" in mi:
            mi.Suspects = False
    n = 0
    for p in pdf.pages:
        if p.obj.get("/Annots") and str(p.obj.get("/Tabs", "")) != "/S":
            p.obj.Tabs = Name.S
            n += 1
    if n:
        actions.append(f"Set tab order to follow structure on {n} page(s)")


def build_bookmarks(pdf: pikepdf.Pdf, heads: list, actions: list, replace: bool = False):
    """heads: list of (level, text, page_index, top_y)."""
    if not heads:
        return
    has = "/Outlines" in pdf.Root and pdf.Root.Outlines.get("/First") is not None
    if has and not replace:
        return
    with pdf.open_outline() as ol:
        ol.root.clear()
        stack = [(0, ol.root)]
        for level, text, page, top in heads:
            title = re.sub(r"\s+", " ", text).strip()[:200]
            if not title:
                continue
            try:
                item = OutlineItem(title, page, "XYZ", top=top)
            except Exception:
                item = OutlineItem(title, page)
            while stack and stack[-1][0] >= level:
                stack.pop()
            parent = stack[-1][1] if stack else ol.root
            if parent is ol.root:
                ol.root.append(item)
            else:
                parent.children.append(item)
            stack.append((level, item))
    actions.append(f"Created {len(heads)} bookmarks from headings")

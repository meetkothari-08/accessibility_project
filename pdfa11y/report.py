"""Self-contained HTML review report for one remediated PDF. Reviewers can
edit the AI alt text in the page and download an edits file, which
`a11y.py apply-alt` writes back into the PDF."""
from __future__ import annotations

import html
import json
import os

CSS = """
:root{--fg:#1d1d1f;--muted:#5f6368;--line:#e2e2e2;--bg:#fff;--soft:#f6f6f4;--ok:#1e7d34;--bad:#b3261e;--warn:#9a6700;--accent:#500000}
@media (prefers-color-scheme:dark){:root{--fg:#ececec;--muted:#a3a3a3;--line:#333;--bg:#161616;--soft:#202020;--ok:#5cc275;--bad:#ff8a80;--warn:#e3b341;--accent:#d9a3a3}}
*{box-sizing:border-box}body{margin:0;font:15px/1.5 system-ui,-apple-system,Segoe UI,sans-serif;color:var(--fg);background:var(--bg)}
main{max-width:1080px;margin:0 auto;padding:32px 24px 64px}h1{font-size:22px;margin:0 0 4px}h2{font-size:17px;margin:36px 0 10px}
.muted{color:var(--muted)}.banner{display:flex;gap:24px;align-items:center;flex-wrap:wrap;border:1px solid var(--line);border-radius:10px;padding:16px 20px;margin:20px 0}
.status{font-weight:650;font-size:16px}.ready{color:var(--ok)}.needs_review{color:var(--warn)}
.score{font-size:28px;font-weight:650;font-variant-numeric:tabular-nums}.score small{font-size:14px;color:var(--muted);font-weight:400}
table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid var(--line);padding:8px 10px;text-align:left;vertical-align:top}
th{font-size:13px;color:var(--muted);font-weight:600}.pass{color:var(--ok)}.fail{color:var(--bad)}.warn{color:var(--warn)}.na{color:var(--muted)}
ul{margin:6px 0;padding-left:20px}.fig img{max-width:240px;max-height:200px;border:1px solid var(--line);border-radius:4px;background:#fff}
textarea{width:100%;min-height:96px;font:inherit;color:var(--fg);background:var(--soft);border:1px solid var(--line);border-radius:6px;padding:8px}
.tag{display:inline-block;font-size:12px;padding:1px 8px;border-radius:10px;border:1px solid var(--line);margin-right:4px}
.flag{border-color:var(--warn);color:var(--warn)}button{font:inherit;padding:8px 14px;border-radius:6px;border:1px solid var(--accent);background:var(--accent);color:#fff;cursor:pointer}
.outline div{padding:2px 0}.cap{font-size:13px;color:var(--muted);margin-bottom:6px}
"""


def _e(s):
    return html.escape(str(s or ""))


def render(result: dict, web: dict | None = None) -> str:
    """web: {"apply_url", "pdf_url", "home_url", "name"} when served by the web app;
    edits are then saved straight into the PDF instead of downloaded."""
    b, a = result["before"], result["after"]
    status = result["status"]
    st_text = "Ready for OAKTRUST" if status == "ready" else "Needs human review"
    name = (web or {}).get("name") or os.path.basename(result["input"])
    parts = [f"<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
             f"<title>Accessibility report: {_e(name)}</title><style>{CSS}</style></head><body><main>"]
    if web:
        parts.append(f"<p><a href='{_e(web['home_url'])}'>&larr; All files</a> &nbsp; <a href='{_e(web['pdf_url'])}'><button type='button'>Download accessible PDF</button></a></p>")
        result = dict(result, input=name, output=os.path.splitext(name)[0] + "_accessible.pdf")
    parts.append(f"<h1>Accessibility report</h1><div class='muted'>{_e(os.path.basename(result['input']))} &rarr; {_e(os.path.basename(result['output']))}"
                 f" &middot; {b['facts'].get('pages')} pages &middot; mode: {_e(result['mode'])} &middot; {result['seconds']} s</div>")
    parts.append(f"<div class='banner'><div class='status {status}'>{st_text}</div>"
                 f"<div class='score'>{b['score']:.0f} &rarr; {a['score']:.0f}<small> / 100 automated checks</small></div></div>")
    if result["reasons"]:
        parts.append("<p><strong>Why it needs review:</strong></p><ul>" + "".join(f"<li>{_e(r)}</li>" for r in result["reasons"]) + "</ul>")

    parts.append("<h2>What was fixed</h2><ul>" + "".join(f"<li>{_e(x)}</li>" for x in result["actions"]) + "</ul>")
    if result["warnings"]:
        parts.append("<h2>Warnings</h2><ul>" + "".join(f"<li>{_e(x)}</li>" for x in result["warnings"]) + "</ul>")

    figs = result["figures"]
    if figs:
        how = ("then click <em>Save alt text to PDF</em>." if web else
               "then click <em>Download edits</em> and run <code>python a11y.py apply-alt</code> with the file.")
        parts.append("<h2>Figures and alt text</h2><p class='muted'>Check each description against the image. Edit any that are wrong, "
                     f"{how}</p><table><tr><th>Figure</th><th>Alt text</th></tr>")
        for f in figs:
            tags = f"<span class='tag'>page {f['page']}</span><span class='tag'>{_e(f.get('source'))}</span>"
            if f.get("needs_review"):
                tags += "<span class='tag flag'>review</span>"
            if f.get("decorative"):
                tags += "<span class='tag'>decorative &rarr; artifact</span>"
            img = f"<img alt='' src='data:image/png;base64,{f['thumb']}'>" if f.get("thumb") else ""
            cap = f"<div class='cap'>Caption: {_e(f['caption'])}</div>" if f.get("caption") else ""
            note = f"<div class='cap'>{_e(f['note'])}</div>" if f.get("note") else ""
            ro = " readonly" if f.get("decorative") else ""
            parts.append(f"<tr class='fig'><td>{img}<div>{tags}</div><div class='muted'>{_e(f['id'])}</div></td>"
                         f"<td>{cap}{note}<textarea data-id='{_e(f['id'])}' aria-label='Alt text for {_e(f['id'])}'{ro}>{_e(f.get('alt'))}</textarea></td></tr>")
        if web:
            parts.append("</table><p><button id='save'>Save alt text to PDF</button> <span id='msg' class='muted' role='status'></span></p>")
        else:
            parts.append("</table><p><button id='dl'>Download edits</button></p>")

    if result["outline"]:
        parts.append("<h2>Heading outline</h2><p class='muted'>This is how a screen reader user navigates the document. Check that it matches the real sections.</p><div class='outline'>")
        for h in result["outline"]:
            parts.append(f"<div style='padding-left:{(h['level'] - 1) * 22}px'><span class='tag'>H{h['level']}</span>{_e(h['text'][:140])} <span class='muted'>p.{h['page']}</span></div>")
        parts.append("</div>")

    parts.append("<h2>Automated checks (after)</h2><table><tr><th>Check</th><th>Result</th><th>Details</th></tr>")
    bmap = {c["id"]: c for c in b["checks"]}
    for c in a["checks"]:
        prev = bmap.get(c["id"])
        was = f" <span class='muted'>(was {prev['status']})</span>" if prev and prev["status"] != c["status"] else ""
        parts.append(f"<tr><td>{_e(c['name'])}</td><td class='{c['status']}'>{c['status']}{was}</td><td>{_e(c['detail'])}</td></tr>")
    parts.append("</table>")
    parts.append("<h2>Still needs a person</h2><ul>" + "".join(f"<li>{_e(m)}</li>" for m in a["manual_checks"]) + "</ul>")
    src = os.path.basename(result["output"])
    parts.append("<script>document.getElementById('dl')&&document.getElementById('dl').addEventListener('click',()=>{"
                 "const e={};document.querySelectorAll('textarea[data-id]').forEach(t=>{if(!t.readOnly)e[t.dataset.id]=t.value});"
                 f"const blob=new Blob([JSON.stringify({{pdf:{json.dumps(src)},alt:e}},null,2)],{{type:'application/json'}});"
                 "const a=document.createElement('a');a.href=URL.createObjectURL(blob);"
                 f"a.download={json.dumps(os.path.splitext(src)[0] + '.alt-edits.json')};a.click();}});</script>")
    if web:
        parts.append("<script>const s=document.getElementById('save');s&&s.addEventListener('click',async()=>{"
                     "const e={};document.querySelectorAll('textarea[data-id]').forEach(t=>{if(!t.readOnly)e[t.dataset.id]=t.value});"
                     "const m=document.getElementById('msg');s.disabled=true;m.textContent='Saving and re-checking...';"
                     f"try{{const r=await fetch({json.dumps(web['apply_url'])},{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{alt:e}})}});"
                     "if(!r.ok)throw new Error(await r.text());location.reload();}catch(err){m.textContent='Could not save: '+err.message;s.disabled=false;}});</script>")
    parts.append("</main></body></html>")
    return "".join(parts)


def write(result: dict, path: str):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(render(result))
    slim = {k: v for k, v in result.items() if k != "figures"}
    slim["figures"] = [{k: v for k, v in f.items() if k != "thumb"} for f in result["figures"]]
    with open(os.path.splitext(path)[0] + ".json", "w", encoding="utf-8") as fh:
        json.dump(slim, fh, indent=2, default=str)

#!/usr/bin/env python
"""pdfa11y - free PDF accessibility checker and remediator for OAKTRUST submissions.

  python a11y.py check  thesis.pdf
  python a11y.py fix    thesis.pdf -o thesis_accessible.pdf
  python a11y.py batch  incoming/ processed/
  python a11y.py apply-alt processed/ready/thesis.pdf thesis.alt-edits.json
"""
import argparse
import csv
import glob
import json
import os
import sys
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from pdfa11y import report
from pdfa11y.audit import audit
from pdfa11y.core import apply_alt, remediate


def _opts(p):
    p.add_argument("--alt", default="auto", choices=["auto", "ollama", "gemini", "caption", "none"],
                   help="alt text source: local AI via Ollama, Google Gemini API (key in GEMINI_API_KEY), captions, or none (default: auto)")
    p.add_argument("--model", default="gemma3:4b", help="Ollama vision model (default gemma3:4b; qwen2.5vl:7b is stronger on charts)")
    p.add_argument("--ollama-host", default="http://localhost:11434")
    p.add_argument("--gemini-model", default="gemini-3.5-flash-lite", help="Gemini model for --alt gemini")
    p.add_argument("--lang", default="en-US", help="document language if missing (default en-US)")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--retag", dest="retag", action="store_true", default=None, help="discard existing tags and re-tag from scratch")
    g.add_argument("--no-retag", dest="retag", action="store_false", help="never discard existing tags")


def cmd_check(a):
    for f in a.files:
        r = audit(f)
        print(f"\n{f}\n  score {r['score']}/100" + (f"   critical: {', '.join(r['critical_failures'])}" if r["critical_failures"] else ""))
        for c in r["checks"]:
            mark = {"pass": "PASS", "fail": "FAIL", "warn": "WARN", "na": " -- "}.get(c["status"], c["status"])
            print(f"  [{mark}] {c['name']}" + (f"  - {c['detail']}" if c["detail"] else ""))
        if a.json:
            print(json.dumps(r, indent=2, default=str))


def _run_one(src, out_pdf, report_path, a):
    res = remediate(src, out_pdf, alt_backend=a.alt, model=a.model, lang=a.lang, retag=a.retag, ollama_host=a.ollama_host,
                    gemini_model=a.gemini_model)
    report.write(res, report_path)
    return res


def _summary(res):
    return (f"  {res['before']['score']:.0f} -> {res['after']['score']:.0f}/100  {res['status'].upper()}"
            + (f"  ({'; '.join(res['reasons'])})" if res["reasons"] else ""))


def cmd_fix(a):
    out = a.output or os.path.splitext(a.input)[0] + "_accessible.pdf"
    rep = os.path.splitext(out)[0] + "_report.html"
    res = _run_one(a.input, out, rep, a)
    for x in res["actions"]:
        print("  +", x)
    for w in res["warnings"]:
        print("  !", w)
    print(_summary(res))
    print(f"  output: {out}\n  report: {rep}")


def cmd_batch(a):
    files = sorted(glob.glob(os.path.join(a.input_dir, "**", "*.pdf"), recursive=True))
    if not files:
        print("no PDFs found in", a.input_dir)
        return
    for sub in ("ready", "needs_review", "reports", "failed"):
        os.makedirs(os.path.join(a.output_dir, sub), exist_ok=True)
    rows = []
    for i, f in enumerate(files, 1):
        name = os.path.splitext(os.path.basename(f))[0]
        print(f"[{i}/{len(files)}] {os.path.basename(f)}")
        tmp = os.path.join(a.output_dir, "reports", name + "_accessible.pdf")
        rep = os.path.join(a.output_dir, "reports", name + "_report.html")
        try:
            res = _run_one(f, tmp, rep, a)
            dest = os.path.join(a.output_dir, res["status"], name + ".pdf")
            os.replace(tmp, dest)
            print(_summary(res))
            rows.append([os.path.basename(f), res["status"], res["before"]["score"], res["after"]["score"], len(res["figures"]),
                         sum(1 for x in res["figures"] if x.get("needs_review")), len(res["outline"]), "; ".join(res["reasons"]), rep])
        except Exception as e:
            traceback.print_exc()
            rows.append([os.path.basename(f), "failed", "", "", "", "", "", str(e), ""])
            try:
                import shutil
                shutil.copy2(f, os.path.join(a.output_dir, "failed", os.path.basename(f)))
            except Exception:
                pass
    with open(os.path.join(a.output_dir, "summary.csv"), "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["file", "status", "score_before", "score_after", "figures", "figures_to_review", "headings", "reasons", "report"])
        w.writerows(rows)
    ready = sum(1 for r in rows if r[1] == "ready")
    print(f"\n{ready} ready, {sum(1 for r in rows if r[1] == 'needs_review')} need review, "
          f"{sum(1 for r in rows if r[1] == 'failed')} failed. Summary: {os.path.join(a.output_dir, 'summary.csv')}")


def cmd_apply(a):
    with open(a.edits, encoding="utf-8") as fh:
        data = json.load(fh)
    edits = data.get("alt", data) if "alt" in data or "actual_text" not in data else {}
    n = apply_alt(a.pdf, edits, a.output, data.get("actual_text"))
    print(f"applied {n} correction(s) -> {a.output or a.pdf}")


def main():
    ap = argparse.ArgumentParser(prog="pdfa11y", description="Free PDF accessibility checker / remediator")
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("check", help="check accessibility and print a score")
    p.add_argument("files", nargs="+")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_check)
    p = sp.add_parser("fix", help="remediate one PDF")
    p.add_argument("input")
    p.add_argument("-o", "--output")
    _opts(p)
    p.set_defaults(fn=cmd_fix)
    p = sp.add_parser("batch", help="remediate every PDF in a folder")
    p.add_argument("input_dir")
    p.add_argument("output_dir")
    _opts(p)
    p.set_defaults(fn=cmd_batch)
    p = sp.add_parser("apply-alt", help="write reviewed alt text (from the report's Download edits) into a PDF")
    p.add_argument("pdf")
    p.add_argument("edits")
    p.add_argument("-o", "--output")
    p.set_defaults(fn=cmd_apply)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()

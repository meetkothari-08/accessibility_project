"""Metadata tab: zip/PDFs (or the files made accessible in the first tab) in,
filled OAKTRUST metadata spreadsheet out. Batches run one at a time in their
own background thread, so they never hold up the accessibility queue."""
from __future__ import annotations

import json
import os
import queue
import shutil
import threading
import time
import traceback
import uuid
from pathlib import Path
from typing import Callable

from flask import Blueprint, abort, jsonify, request, send_file

from pdfmeta import pipeline
from pdfmeta.llm import Extractor, ollama_ready

bp = Blueprint("meta", __name__)

_ctx: dict = {}            # settings function, data folder, accessible-files function
_lock = threading.Lock()
_batches: dict[str, dict] = {}
_queue: "queue.Queue[str]" = queue.Queue()
CFG = pipeline.load_config()


# ---------- storage ----------
def _root() -> str:
    return os.path.join(_ctx["data"], "meta")


def _dir(bid: str) -> str:
    return os.path.join(_root(), bid)


def _save(b: dict):
    with open(os.path.join(_dir(b["id"]), "batch.json"), "w", encoding="utf-8") as fh:
        json.dump(b, fh, indent=1)


def _update(bid: str, **kw):
    with _lock:
        b = _batches[bid]
        b.update(kw)
        _save(b)


def _defaults_file() -> str:
    return os.path.join(_ctx["data"], "meta_defaults.json")


def batch_defaults() -> dict:
    d = dict(CFG["batch_defaults"])
    try:
        with open(_defaults_file(), encoding="utf-8") as fh:
            d.update({k: v for k, v in json.load(fh).items() if k in d and isinstance(v, str)})
    except (OSError, ValueError):
        pass
    return d


def _clean_batch(body) -> dict:
    d = batch_defaults()
    if isinstance(body, dict):
        d.update({k: v.strip() for k, v in body.items() if k in d and isinstance(v, str)})
    return d


# ---------- AI engine ----------
def engine(s: dict) -> tuple[Extractor | None, str]:
    """(extractor or None for rules-only, human-readable label)."""
    backend = s.get("meta_backend", "auto")
    model = s.get("meta_model") or s["model"]
    if backend == "rules":
        return None, "Rules only (set in Settings)"
    if backend == "gemini":
        if not s.get("gemini_api_key"):
            return None, "Rules only: Gemini selected but no API key saved"
        ex = Extractor("gemini", api_key=s["gemini_api_key"], gemini_model=s["gemini_model"],
                       timeout=CFG["ai"]["timeout_seconds"])
        return ex, ex.label
    if ollama_ready(s["ollama_host"], model):
        ex = Extractor("ollama", ollama_host=s["ollama_host"], model=model, timeout=CFG["ai"]["timeout_seconds"])
        return ex, "Local AI: " + ex.label
    return None, f"Rules only: Ollama with '{model}' is not running"


# ---------- worker ----------
def _inputs(bid: str) -> tuple[list[tuple[Path, str]], list[str]]:
    """Unzip any zips in the batch's input folder and list every PDF (path, display name)."""
    inp = Path(_dir(bid)) / "input"
    skipped: list[str] = []
    for z in sorted(inp.glob("*.zip")):
        dest = inp / (z.stem + "_unzipped")
        if not dest.exists():
            dest.mkdir()
            _, sk = pipeline.unzip_pdfs(z, dest)
            (dest / ".skipped.json").write_text(json.dumps(sk))
        try:
            skipped += json.loads((dest / ".skipped.json").read_text())
        except (OSError, ValueError):
            pass
    names = {}
    try:
        names = json.loads((inp / ".names.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    pdfs = sorted((p for p in inp.rglob("*") if p.suffix.lower() == ".pdf" and p.is_file()),
                  key=lambda p: p.name.lower())
    return [(p, names.get(p.name, p.name)) for p in pdfs], skipped


def _worker():
    while True:
        bid = _queue.get()
        with _lock:
            b = _batches.get(bid)
        if not b or b["state"] != "queued":
            continue
        _update(bid, state="processing", progress="starting", started=time.time())
        try:
            s = _ctx["settings"]()
            ai, label = engine(s)
            items, skipped = _inputs(bid)
            if not items:
                raise ValueError("No PDF files found in this upload.")
            _update(bid, total=len(items), engine=label, skipped=skipped)
            records = pipeline.run(items, CFG, ai,
                                   progress=lambda i, n, name: _update(bid, done=i - 1, progress=f"{i}/{n}: {name}"))
            xlsx = pipeline.write_excel(records, CFG, b["batch"], skipped)
            with open(os.path.join(_dir(bid), "metadata.xlsx"), "wb") as fh:
                fh.write(xlsx)
            with open(os.path.join(_dir(bid), "records.json"), "w", encoding="utf-8") as fh:
                json.dump([r.to_dict() for r in records], fh)
            counts = {k: sum(1 for r in records if r.status == k) for k in ("OK", "CHECK", "ERROR")}
            _update(bid, state="done", progress="", done=len(records), counts=counts, finished=time.time())
        except Exception as e:
            with open(os.path.join(_dir(bid), "error.txt"), "w", encoding="utf-8") as fh:
                fh.write(traceback.format_exc())
            _update(bid, state="failed", progress="", error=f"{e}"[:400], finished=time.time())


def _new_batch(name: str, source: str, batch: dict) -> dict:
    bid = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    os.makedirs(os.path.join(_dir(bid), "input"))
    return {"id": bid, "name": name, "source": source, "state": "queued", "created": time.time(),
            "batch": batch, "total": 0, "done": 0, "progress": "", "counts": {}, "skipped": []}


def _enqueue(b: dict):
    with _lock:
        _batches[b["id"]] = b
        _save(b)
    _queue.put(b["id"])


# ---------- routes ----------
@bp.get("/api/meta/config")
def config():
    s = _ctx["settings"]()
    _, label = engine(s)
    extracted = [c for c, src in CFG["columns"].items() if src.startswith(("extracted.", "license."))]
    return jsonify(defaults=batch_defaults(), order=list(CFG["batch_defaults"]), types=CFG["types"],
                   from_pdf=extracted, engine=label,
                   accessible=len(_ctx["accessible"]("ready")), accessible_all=len(_ctx["accessible"]("all")))


@bp.post("/api/meta/defaults")
def save_defaults():
    d = _clean_batch(request.get_json(force=True))
    with open(_defaults_file(), "w", encoding="utf-8") as fh:
        json.dump(d, fh, indent=1)
    return jsonify(defaults=d)


@bp.post("/api/meta/defaults/reset")
def reset_defaults():
    try:
        os.remove(_defaults_file())
    except OSError:
        pass
    return jsonify(defaults=batch_defaults())


@bp.post("/api/meta/upload")
def upload():
    files = request.files.getlist("files")
    try:
        batch = _clean_batch(json.loads(request.form.get("batch") or "{}"))
    except ValueError:
        batch = batch_defaults()
    kept = [f for f in files if (f.filename or "").lower().endswith((".pdf", ".zip"))]
    if not kept:
        return jsonify(error="Add PDF files or a .zip of PDFs."), 400
    first = os.path.basename(kept[0].filename)
    name = first if len(kept) == 1 else f"{first} + {len(kept) - 1} more"
    b = _new_batch(name, "upload", batch)
    inp = os.path.join(_dir(b["id"]), "input")
    used = set()
    for f in kept:
        fn = os.path.basename(f.filename)
        while fn.lower() in used:  # same name twice in one upload
            stem, ext = os.path.splitext(fn)
            fn = f"{stem}_{uuid.uuid4().hex[:4]}{ext}"
        used.add(fn.lower())
        f.save(os.path.join(inp, fn))
    _enqueue(b)
    return jsonify(id=b["id"])


@bp.post("/api/meta/from-accessible")
def from_accessible():
    body = request.get_json(force=True) or {}
    which = "all" if body.get("status") == "all" else "ready"
    files = _ctx["accessible"](which)
    if not files:
        return jsonify(error="No finished files in the Accessibility tab yet."), 400
    b = _new_batch(f"{len(files)} {'finished' if which == 'all' else 'ready'} file(s) from the Accessibility tab",
                   "accessible", _clean_batch(body.get("batch")))
    inp = os.path.join(_dir(b["id"]), "input")
    names = {}
    for i, (path, out_name) in enumerate(files):
        local = f"{i:04d}.pdf"
        shutil.copyfile(path, os.path.join(inp, local))
        names[local] = out_name  # the spreadsheet lists the accessible file's name
    with open(os.path.join(inp, ".names.json"), "w", encoding="utf-8") as fh:
        json.dump(names, fh)
    _enqueue(b)
    return jsonify(id=b["id"])


@bp.get("/api/meta/batches")
def batches():
    with _lock:
        items = sorted(_batches.values(), key=lambda b: b["created"], reverse=True)
        return jsonify(batches=[{k: v for k, v in b.items() if k != "batch"} for b in items])


def _batch_or_404(bid: str) -> dict:
    with _lock:
        b = _batches.get(bid)
    if not b:
        abort(404)
    return b


@bp.get("/api/meta/batch/<bid>")
def batch_detail(bid):
    _batch_or_404(bid)
    p = os.path.join(_dir(bid), "records.json")
    if not os.path.isfile(p):
        return jsonify(records=[])
    with open(p, encoding="utf-8") as fh:
        recs = json.load(fh)
    sep = CFG["multi_value_separator"]
    return jsonify(records=[{
        "file": r["filename"], "status": r["status"], "title": r["values"].get("title", ""),
        "creator": sep.join(r["values"].get("creators", [])), "date": r["values"].get("date", ""),
        "type": r["values"].get("type", ""),
        "check": "; ".join(f"{k}: {v}" for k, v in r["flags"].items()) or r.get("error", "")} for r in recs])


@bp.get("/api/meta/batch/<bid>/xlsx")
def batch_xlsx(bid):
    b = _batch_or_404(bid)
    p = os.path.join(_dir(bid), "metadata.xlsx")
    if b["state"] != "done" or not os.path.isfile(p):
        abort(404)
    stamp = time.strftime("%Y-%m-%d_%H%M", time.localtime(b.get("finished") or time.time()))
    return send_file(p, as_attachment=True, download_name=f"metadata_{stamp}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@bp.get("/api/meta/batch/<bid>/error")
def batch_error(bid):
    _batch_or_404(bid)
    p = os.path.join(_dir(bid), "error.txt")
    if not os.path.isfile(p):
        abort(404)
    return send_file(p, mimetype="text/plain")


@bp.post("/api/meta/batch/<bid>/retry")
def batch_retry(bid):
    b = _batch_or_404(bid)
    if b["state"] not in ("queued", "processing"):
        _update(bid, state="queued", error="", progress="", done=0)
        _queue.put(bid)
    return jsonify(ok=True)


@bp.delete("/api/meta/batch/<bid>")
def batch_delete(bid):
    b = _batch_or_404(bid)
    if b["state"] == "processing":
        abort(409, "Wait for this batch to finish before removing it.")
    with _lock:
        _batches.pop(bid, None)
    shutil.rmtree(_dir(bid), ignore_errors=True)
    return jsonify(ok=True)


# ---------- setup ----------
def init(app, settings: Callable[[], dict], data: str, accessible: Callable[[str], list]):
    """accessible(status) -> [(accessible pdf path, download name)] for finished jobs."""
    _ctx.update(settings=settings, data=data, accessible=accessible)
    os.makedirs(_root(), exist_ok=True)
    for bid in os.listdir(_root()):
        p = os.path.join(_root(), bid, "batch.json")
        try:
            with open(p, encoding="utf-8") as fh:
                b = json.load(fh)
        except (OSError, ValueError):
            continue
        if b["state"] in ("queued", "processing"):  # app was closed mid-batch
            b["state"] = "queued"
        _batches[bid] = b
    for bid in sorted((k for k, v in _batches.items() if v["state"] == "queued"), key=lambda k: _batches[k]["created"]):
        _queue.put(bid)
    app.register_blueprint(bp)
    threading.Thread(target=_worker, daemon=True).start()

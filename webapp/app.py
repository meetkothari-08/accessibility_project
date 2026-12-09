"""Local web app for pdfa11y: drop PDFs in the browser, get accessible PDFs
and review reports back. Runs only on this computer (127.0.0.1); files never
leave the machine."""
from __future__ import annotations

import hmac
import io
import json
import os
import queue
import shutil
import sys
import threading
import time
import traceback
import uuid
import zipfile

from flask import Flask, Response, abort, jsonify, request, send_file

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from pdfa11y import report  # noqa: E402
from pdfa11y.alttext import GEMINI_HOST, AltTextEngine  # noqa: E402
from pdfa11y.core import apply_review, remediate  # noqa: E402

DATA = os.environ.get("PDFA11Y_DATA") or os.path.join(ROOT, "jobs")
SETTINGS_FILE = os.path.join(DATA, "settings.json")
DEFAULTS = {"lang": "en-US", "alt_backend": "auto", "model": "gemma3:4b", "ollama_host": "http://localhost:11434",
            "gemini_model": "gemini-3.5-flash-lite", "gemini_api_key": "",
            "meta_backend": "auto", "meta_model": ""}
BACKENDS = ("auto", "ollama", "gemini", "caption", "none")
META_BACKENDS = ("auto", "gemini", "rules")  # Metadata tab: auto = local Ollama if running, else rules
os.makedirs(DATA, exist_ok=True)

# Hosted mode (shared test server, see serve.py / Dockerfile): password required,
# settings come from environment variables and cannot be changed in the page,
# and nobody can shut the server down. Off for the desktop app.
HOSTED = os.environ.get("PDFA11Y_HOSTED") == "1"

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024 * 1024  # 1 GB per upload


@app.before_request
def _password_gate():
    if not HOSTED or request.path == "/api/ping":  # ping: the host's health check (returns no data)
        return None
    pw =os.environ.get("APP_PASSWORD", "")
    if not pw:
        return Response("Server not configured: set the APP_PASSWORD secret.", 503, mimetype="text/plain")
    auth = request.authorization
    given = (auth.password or "") if auth else ""
    if not hmac.compare_digest(given.encode(), pw.encode()):
        return Response("Password required.", 401, {"WWW-Authenticate": 'Basic realm="OAKTRUST test server"'},
                        mimetype="text/plain")
    return None

_lock = threading.Lock()
_jobs: dict[str, dict] = {}
_queue: "queue.Queue[str]" = queue.Queue()


# ---------- storage ----------
def _dir(jid):
    return os.path.join(DATA, jid)


def _save_meta(job):
    with open(os.path.join(_dir(job["id"]), "meta.json"), "w", encoding="utf-8") as fh:
        json.dump(job, fh, indent=1)


def _update(jid, **kw):
    with _lock:
        job = _jobs[jid]
        job.update(kw)
        _save_meta(job)


def _load_result(jid):
    with open(os.path.join(_dir(jid), "result.json"), encoding="utf-8") as fh:
        res = json.load(fh)
    res["output"] = os.path.join(_dir(jid), "accessible.pdf")  # survives moving the folder
    res["input"] = os.path.join(_dir(jid), "original.pdf")
    return res


def _save_result(jid, res):
    with open(os.path.join(_dir(jid), "result.json"), "w", encoding="utf-8") as fh:
        json.dump(res, fh, default=str)


def _summary(res):
    return {"status": res["status"], "before": res["before"]["score"], "after": res["after"]["score"],
            "reasons": res["reasons"], "mode": res["mode"], "pages": res["before"]["facts"].get("pages"),
            "figures": len(res["figures"]), "review_figs": sum(1 for f in res["figures"] if f.get("needs_review")),
            "seconds": res["seconds"]}


def settings():
    s = dict(DEFAULTS)
    if HOSTED:  # fixed by the server's environment variables
        key = os.environ.get("GEMINI_API_KEY", "").strip()
        s.update(gemini_api_key=key,
                 gemini_model=os.environ.get("GEMINI_MODEL", "").strip() or s["gemini_model"],
                 alt_backend=os.environ.get("ALT_BACKEND", "").strip() or ("gemini" if key else "caption"),
                 meta_backend=os.environ.get("META_BACKEND", "").strip() or ("gemini" if key else "rules"))
        if s["alt_backend"] not in BACKENDS:
            s["alt_backend"] = "caption"
        if s["meta_backend"] not in META_BACKENDS:
            s["meta_backend"] = "rules"
        return s
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as fh:
            s.update({k: v for k, v in json.load(fh).items() if k in DEFAULTS})
    except (OSError, ValueError):
        pass
    return s


def _load_jobs():
    for jid in os.listdir(DATA):
        p = os.path.join(DATA, jid, "meta.json")
        if not os.path.isfile(p):
            continue
        try:
            with open(p, encoding="utf-8") as fh:
                job = json.load(fh)
        except (OSError, ValueError):
            continue
        if job["state"] in ("queued", "processing"):  # app was closed mid-job
            job["state"] = "queued"
        _jobs[jid] = job
    for jid in sorted((j for j in _jobs if _jobs[j]["state"] == "queued"), key=lambda j: _jobs[j]["created"]):
        _queue.put(jid)


# ---------- worker ----------
def _worker():
    while True:
        jid = _queue.get()
        with _lock:
            job = _jobs.get(jid)
        if not job or job["state"] != "queued":
            continue
        _update(jid, state="processing", progress="starting", started=time.time())
        d = _dir(jid)
        opts = dict(settings(), **(job.get("options") or {}))
        try:
            res = remediate(os.path.join(d, "original.pdf"), os.path.join(d, "accessible.pdf"),
                            alt_backend=opts["alt_backend"], model=opts["model"], lang=opts["lang"],
                            ollama_host=opts["ollama_host"], log=lambda m: _update(jid, progress=m.strip()),
                            api_key=settings()["gemini_api_key"], gemini_model=opts["gemini_model"])
            _save_result(jid, res)
            _update(jid, state="done", progress="", finished=time.time(), **_summary(res))
        except Exception as e:  # damaged / encrypted / unsupported file
            with open(os.path.join(d, "error.txt"), "w", encoding="utf-8") as fh:
                fh.write(traceback.format_exc())
            _update(jid, state="failed", progress="", error=f"{type(e).__name__}: {e}"[:400], finished=time.time())


# ---------- pages ----------
@app.get("/")
def index():
    with open(os.path.join(os.path.dirname(__file__), "index.html"), encoding="utf-8") as fh:
        # no-store: after an update the browser must not keep showing the old page
        return Response(fh.read(), mimetype="text/html", headers={"Cache-Control": "no-store"})


@app.get("/api/ping")
def ping():
    return jsonify(app="pdfa11y")


def _public(s):
    """Settings without the API key itself."""
    p = {k: v for k, v in s.items() if k != "gemini_api_key"}
    k = s.get("gemini_api_key", "")
    p["gemini_key_hint"] = ("set on the server" if HOSTED else "…" + k[-4:]) if k else ""
    return p


def _job_options():
    return {k: v for k, v in settings().items() if k != "gemini_api_key"}


_gem_cache = {"at": 0.0, "sig": None, "err": None}


def _gemini_status(s):
    """'' when the key works, otherwise a reason. Cached for 5 minutes."""
    sig = (s["gemini_api_key"], s["gemini_model"])
    if _gem_cache["sig"] == sig and time.time() - _gem_cache["at"] < 300:
        return _gem_cache["err"]
    eng = AltTextEngine.__new__(AltTextEngine)
    eng.api_key, eng.gemini_model, eng.gemini_host = s["gemini_api_key"], s["gemini_model"], GEMINI_HOST
    err = eng.gemini_check()
    _gem_cache.update(at=time.time(), sig=sig, err=err)
    return err


@app.get("/api/status")
def status():
    s = settings()
    eng = AltTextEngine.__new__(AltTextEngine)
    eng.host, eng.model = s["ollama_host"].rstrip("/"), s["model"]
    ready = False
    if s["alt_backend"] in ("auto", "ollama"):
        try:
            ready = eng.ollama_ready()
        except Exception:
            pass
    gem = _gemini_status(s) if s["alt_backend"] == "gemini" else None
    return jsonify(ollama=ready, gemini_error=gem, settings=_public(s), hosted=HOSTED)


@app.post("/api/settings")
def save_settings():
    if HOSTED:
        return jsonify(error="Settings are fixed on the shared test server."), 403
    s = settings()
    body = request.get_json(force=True) or {}
    for k in DEFAULTS:
        if isinstance(body.get(k), str) and body[k].strip():
            s[k] = body[k].strip()
    if body.get("clear_key"):
        s["gemini_api_key"] = ""
    if s["alt_backend"] not in BACKENDS:
        s["alt_backend"] = "auto"
    if s["meta_backend"] not in META_BACKENDS:
        s["meta_backend"] = "auto"
    with open(SETTINGS_FILE, "w", encoding="utf-8") as fh:
        json.dump(s, fh, indent=1)
    _gem_cache["sig"] = None
    return jsonify(_public(s))


@app.get("/api/jobs")
def jobs():
    with _lock:
        items = sorted(_jobs.values(), key=lambda j: j["created"], reverse=True)
        return jsonify(jobs=[dict(j) for j in items], queued=_queue.qsize())


@app.post("/api/upload")
def upload():
    files = request.files.getlist("files")
    added, skipped = [], []
    for f in files:
        name = os.path.basename(f.filename or "document.pdf")
        head = f.stream.read(1024)
        f.stream.seek(0)
        if b"%PDF" not in head:
            skipped.append(name)
            continue
        jid = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        os.makedirs(_dir(jid))
        f.save(os.path.join(_dir(jid), "original.pdf"))
        job = {"id": jid, "name": name, "state": "queued", "created": time.time(), "options": _job_options(), "progress": ""}
        with _lock:
            _jobs[jid] = job
            _save_meta(job)
        _queue.put(jid)
        added.append(jid)
    return jsonify(added=added, skipped=skipped)


def _job_or_404(jid):
    with _lock:
        job = _jobs.get(jid)
    if not job:
        abort(404)
    return job


def _web(job):
    return {"apply_url": f"/job/{job['id']}/apply", "pdf_url": f"/job/{job['id']}/pdf", "home_url": "/", "name": job["name"]}


@app.get("/job/<jid>/report")
def job_report(jid):
    job = _job_or_404(jid)
    if job["state"] != "done":
        abort(409, "This file has not finished processing.")
    return Response(report.render(_load_result(jid), web=_web(job)), mimetype="text/html")


@app.post("/job/<jid>/apply")
def job_apply(jid):
    job = _job_or_404(jid)
    if job["state"] != "done":
        abort(409, "This file has not finished processing.")
    body = request.get_json(force=True) or {}
    alt = {k: v for k, v in (body.get("alt") or {}).items() if isinstance(v, str)}
    actual = {k: v for k, v in (body.get("actual_text") or {}).items() if isinstance(v, str)} or None
    with _lock:  # one writer per PDF at a time
        res = apply_review(_load_result(jid), alt, actual)
        _save_result(jid, res)
        job.update(_summary(res))
        _save_meta(job)
    return jsonify(_summary(res))


def _out_name(job):
    return os.path.splitext(job["name"])[0] + "_accessible.pdf"


@app.get("/job/<jid>/pdf")
def job_pdf(jid):
    job = _job_or_404(jid)
    p = os.path.join(_dir(jid), "accessible.pdf")
    if job["state"] != "done" or not os.path.isfile(p):
        abort(404)
    return send_file(p, as_attachment=True, download_name=_out_name(job), mimetype="application/pdf")


@app.get("/job/<jid>/error")
def job_error(jid):
    _job_or_404(jid)
    p = os.path.join(_dir(jid), "error.txt")
    if not os.path.isfile(p):
        abort(404)
    return send_file(p, mimetype="text/plain")


@app.post("/job/<jid>/retry")
def job_retry(jid):
    job = _job_or_404(jid)
    if job["state"] in ("queued", "processing"):
        return jsonify(ok=True)
    _update(jid, state="queued", error="", progress="", options=_job_options())
    _queue.put(jid)
    return jsonify(ok=True)


@app.delete("/job/<jid>")
def job_delete(jid):
    job = _job_or_404(jid)
    if job["state"] == "processing":
        abort(409, "Wait for this file to finish before removing it.")
    with _lock:
        _jobs.pop(jid, None)
    shutil.rmtree(_dir(jid), ignore_errors=True)
    return jsonify(ok=True)


@app.get("/api/zip")
def zip_ready():
    want = request.args.get("status", "ready")
    with _lock:
        sel = [j for j in _jobs.values() if j["state"] == "done" and (want == "all" or j.get("status") == want)]
    buf = io.BytesIO()
    used = set()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for j in sel:
            n = _out_name(j)
            while n in used:
                n = n[:-4] + "_" + j["id"][-6:] + ".pdf"
            used.add(n)
            z.write(os.path.join(_dir(j["id"]), "accessible.pdf"), n)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=f"accessible_{want}_{time.strftime('%Y-%m-%d')}.zip", mimetype="application/zip")


@app.post("/api/quit")
def quit_app():
    if HOSTED:
        return jsonify(error="The shared test server cannot be closed from the page."), 403
    threading.Timer(0.5, lambda: os._exit(0)).start()
    return jsonify(ok=True)


def accessible_files(status="ready"):
    """[(accessible pdf, download name)] of finished jobs, for the Metadata tab."""
    with _lock:
        sel = sorted((j for j in _jobs.values() if j["state"] == "done" and (status == "all" or j.get("status") == status)),
                     key=lambda j: j["created"])
    out, used = [], set()
    for j in sel:
        p = os.path.join(_dir(j["id"]), "accessible.pdf")
        if not os.path.isfile(p):
            continue
        n = _out_name(j)
        while n in used:  # same naming rule as the ZIP download
            n = n[:-4] + "_" + j["id"][-6:] + ".pdf"
        used.add(n)
        out.append((p, n))
    return out


def start():
    _load_jobs()
    threading.Thread(target=_worker, daemon=True).start()
    from webapp import meta_routes  # Metadata tab
    meta_routes.init(app, settings, DATA, accessible_files)

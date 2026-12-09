"""End-to-end check of the Metadata tab inside the web app, using a throwaway data
folder (your real jobs/ folder is not touched) and no internet.

    python tests/make_meta_samples.py
    python tests/test_metadata_tab.py [some_thesis.pdf]
"""
import io
import json
import os
import sys
import tempfile
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = tempfile.mkdtemp(prefix="pdfa11y_test_")
os.environ["PDFA11Y_DATA"] = DATA
sys.path.insert(0, str(ROOT))
with open(os.path.join(DATA, "settings.json"), "w") as fh:  # no AI: captions + rules, fully offline
    json.dump({"alt_backend": "caption", "meta_backend": "rules"}, fh)

from openpyxl import load_workbook  # noqa: E402

from pdfmeta.llm import Extractor  # noqa: E402
from webapp.app import app, start  # noqa: E402

SAMPLES = Path(__file__).parent / "samples"


def wait(client, url, key, done=("done", "failed"), timeout=300):
    end = time.time() + timeout
    while time.time() < end:
        items = client.get(url).get_json()[key]
        if items and all(i["state"] in done for i in items):
            return items
        time.sleep(0.5)
    raise TimeoutError(url)


def rows(xlsx: bytes) -> dict:
    ws = load_workbook(io.BytesIO(xlsx)).worksheets[0]
    h = [c.value for c in ws[1]]
    return {r[0]: dict(zip(h, r)) for r in ws.iter_rows(min_row=2, values_only=True)}


def gemini_check():
    """Gemini request shape + JSON parsing, against a fake server."""
    answer = {"title": "A Title", "creators": ["Jane Smith"], "contributors": [], "date": "2024",
              "abstract": "x", "abstract_is_verbatim": True, "publisher": "", "is_part_of": "", "type": "Thesis",
              "language": "English", "license_name": "", "license_uri": "", "confidence": {}}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert self.headers["x-goog-api-key"] == "test-key"
            assert body["generationConfig"]["responseMimeType"] == "application/json"
            out = json.dumps({"candidates": [{"content": {"parts": [{"text": json.dumps(answer)}]}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(out)

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    ex = Extractor("gemini", api_key="test-key", gemini_host=f"http://127.0.0.1:{srv.server_port}")
    got = ex.extract("A Title by Jane Smith", "a.pdf", types=["Thesis"], field_rules={})
    assert got.title == "A Title" and got.creators == ["Jane Smith"], got
    srv.shutdown()
    print("  Gemini extractor: OK")


def main():
    thesis = Path(sys.argv[1]) if len(sys.argv) > 1 else SAMPLES / "Raman_thesis.pdf"
    start()
    c = app.test_client()
    assert c.get("/").status_code == 200 and b"Metadata spreadsheet" in c.get("/").data

    # 1. Accessibility tab still works
    r = c.post("/api/upload", data={"files": (open(thesis, "rb"), thesis.name)}, content_type="multipart/form-data")
    assert r.get_json()["added"], r.get_json()
    jobs = wait(c, "/api/jobs", "jobs")
    print(f"  Accessibility job: {jobs[0]['state']} / {jobs[0].get('status')} score {jobs[0].get('after')}")
    assert jobs[0]["state"] == "done"

    cfg = c.get("/api/meta/config").get_json()
    assert cfg["accessible_all"] == 1 and "Rules only" in cfg["engine"], cfg
    assert "{month_year}" in cfg["defaults"]["dc.description"]

    # 2. Metadata from the accessible files of tab 1, with a custom batch value
    batch = dict(cfg["defaults"], **{"dc.publisher.digital": "Test Libraries"})
    r = c.post("/api/meta/from-accessible", json={"status": "all", "batch": batch})
    assert r.status_code == 200, r.get_json()

    # 3. Metadata from an uploaded zip (+ a loose PDF) with a non-PDF inside
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as z:
        z.write(SAMPLES / "green_roofs.pdf", "articles/green_roofs.pdf")
        z.write(SAMPLES / "broken.pdf", "broken.pdf")
        z.writestr("notes.txt", "hi")
    zbuf.seek(0)
    r = c.post("/api/meta/upload", content_type="multipart/form-data",
               data={"files": [(zbuf, "batch.zip"), (open(SAMPLES / "Raman_thesis.pdf", "rb"), "Raman_thesis.pdf")],
                     "batch": json.dumps(cfg["defaults"])})
    assert r.status_code == 200, r.get_json()

    batches = wait(c, "/api/meta/batches", "batches")
    by_src = {b["source"]: b for b in batches}
    for b in batches:
        print(f"  Metadata batch [{b['source']}]: {b['state']} {b.get('counts')} engine={b.get('engine')}")
        assert b["state"] == "done", b

    acc = rows(c.get(f"/api/meta/batch/{by_src['accessible']['id']}/xlsx").data)
    (name, row), = acc.items()
    assert name.endswith("_accessible.pdf"), name
    assert row["dc.publisher.digital"] == "Test Libraries"
    assert "{month_year}" not in row["dc.description"] and time.strftime("%Y") in row["dc.description"]
    print(f"  accessible row: {name} | {row['dc.title']} | {row['dc.creator']} | {row['dc.date.created']} | {row['dc.description']}")

    up = rows(c.get(f"/api/meta/batch/{by_src['upload']['id']}/xlsx").data)
    assert set(up) == {"green_roofs.pdf", "broken.pdf", "Raman_thesis.pdf"}, set(up)
    assert up["broken.pdf"]["review_status"] == "ERROR"
    assert by_src["upload"]["skipped"] == ["notes.txt"]
    detail = c.get(f"/api/meta/batch/{by_src['upload']['id']}").get_json()["records"]
    assert len(detail) == 3

    # 4. defaults are remembered, and reset works
    c.post("/api/meta/defaults", json={"dc.format.medium": "Online"})
    assert c.get("/api/meta/config").get_json()["defaults"]["dc.format.medium"] == "Online"
    c.post("/api/meta/defaults/reset")
    assert c.get("/api/meta/config").get_json()["defaults"]["dc.format.medium"] == "Digital"

    # 5. settings round-trip for the new fields; delete works
    s = c.post("/api/settings", json={"meta_backend": "gemini", "meta_model": "qwen2.5:7b"}).get_json()
    assert s["meta_backend"] == "gemini" and s["meta_model"] == "qwen2.5:7b"
    assert "no API key" in c.get("/api/meta/config").get_json()["engine"]
    assert c.delete(f"/api/meta/batch/{by_src['upload']['id']}").status_code == 200

    gemini_check()
    print("All checks passed. Test data in", DATA)


if __name__ == "__main__":
    main()

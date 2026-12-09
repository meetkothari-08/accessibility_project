"""Start the OAKTRUST PDF Accessibility app and open it in the browser.
If it is already running, just open the browser."""
import os
import sys
import threading
import urllib.request
import webbrowser

PORT = int(os.environ.get("PDFA11Y_PORT", "8765"))
URL = f"http://127.0.0.1:{PORT}/"
ROOT = os.path.dirname(os.path.abspath(__file__))


def running() -> bool:
    try:
        with urllib.request.urlopen(URL + "api/ping", timeout=2) as r:
            return b"pdfa11y" in r.read()
    except Exception:
        return False


if running():
    webbrowser.open(URL)
    sys.exit(0)

# pythonw has no console: send output to a log file
os.makedirs(os.path.join(ROOT, "jobs"), exist_ok=True)
log = open(os.path.join(ROOT, "jobs", "app.log"), "a", encoding="utf-8", buffering=1)
sys.stdout = sys.stderr = log

sys.path.insert(0, ROOT)
from waitress import serve  # noqa: E402
from webapp.app import app, start  # noqa: E402

start()
if "--no-browser" not in sys.argv:
    threading.Timer(1.0, lambda: webbrowser.open(URL)).start()
serve(app, host="127.0.0.1", port=PORT, threads=4)

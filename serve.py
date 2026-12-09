"""Run the app as a shared test server (Docker / Render).

Unlike launch.pyw (the desktop app, reachable only from this computer), this
listens on all network interfaces and turns on hosted mode: a password is
required (APP_PASSWORD) and settings come from environment variables.

    APP_PASSWORD     required; testers enter it in the browser's sign-in box
    GEMINI_API_KEY   optional; without it alt text uses captions and the
                     metadata tab uses rules only
    ALT_BACKEND      optional: gemini / caption / none (default: gemini if a key is set)
    META_BACKEND     optional: gemini / rules (default: gemini if a key is set)
    PORT             default 7860 (Render sets its own)
"""
import os
import sys

os.environ.setdefault("PDFA11Y_HOSTED", "1")
ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

from waitress import serve  # noqa: E402
from webapp.app import app, start  # noqa: E402

if __name__ == "__main__":
    if not os.environ.get("APP_PASSWORD"):
        print("WARNING: APP_PASSWORD is not set; every page will say the server is not configured.", flush=True)
    start()
    port = int(os.environ.get("PORT", "7860"))
    print(f"OAKTRUST test server on port {port}", flush=True)
    serve(app, host="0.0.0.0", port=port, threads=8, max_request_body_size=1024 * 1024 * 1024)

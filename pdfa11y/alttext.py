"""Alt-text generation for figures.

Backends:
  ollama  - a vision model running locally through Ollama (https://ollama.com).
            Free, and nothing leaves the computer, which suits unpublished theses.
  gemini  - Google's Gemini API (free tier with an API key from Google AI Studio).
            Only the cropped figure, caption and nearby text are sent. On the free
            tier Google may use and human-review what is sent: demo / public files only.
  caption - no AI: uses the figure's caption. Always flagged for review.
  none    - leave alt text empty (the figure stays flagged).
  auto    - ollama if it is running, otherwise caption.
"""
from __future__ import annotations

import base64
import os
import re
import time

import pymupdf

try:
    import requests
except Exception:  # pragma: no cover
    requests = None

GEMINI_MODEL = "gemini-3.5-flash-lite"
GEMINI_HOST = os.environ.get("PDFA11Y_GEMINI_HOST", "https://generativelanguage.googleapis.com")

PROMPT = """You are writing alternative text (alt text) for a figure in an academic {doctype} that will be published in a university repository. Blind and low-vision readers will hear your alt text through a screen reader instead of seeing the figure.

Document title: {title}
Figure caption (read aloud separately): {caption}
Text near the figure: {context}

Write the alt text following these rules:
- Say what kind of figure it is (bar chart, line graph, scatter plot, photograph, map, diagram, flowchart, table image, equation, ...).
- Convey the information the figure communicates: the variables or axes, the main trend, comparison or result, and key values if they are readable. For photos and diagrams, describe what matters for the paper.
- Don't repeat the caption word for word; add what a sighted reader learns from looking at the figure.
- 1 to 3 sentences, normally under 300 characters (up to 600 for a complex data chart).
- Don't start with "Image of", "Picture of" or "This figure shows".
- If the image is purely decorative (a logo, border, divider or background) reply with exactly: DECORATIVE
- If it is an equation, write it out in words as it would be read aloud.
Reply with the alt text only, no preamble."""


class AltTextEngine:
    def __init__(self, pdf_path: str, backend: str = "auto", model: str = "gemma3:4b",
                 host: str = "http://localhost:11434", doctype: str = "thesis or research paper", timeout: int = 600,
                 api_key: str | None = None, gemini_model: str = GEMINI_MODEL, gemini_host: str = GEMINI_HOST):
        self.pdf_path = pdf_path
        self.model = model
        self.host = host.rstrip("/")
        self.api_key = (api_key or os.environ.get("GEMINI_API_KEY") or "").strip()
        self.gemini_model = gemini_model or GEMINI_MODEL
        self.gemini_host = gemini_host.rstrip("/")
        self.failures: list[str] = []
        self._thinking = True  # drop thinkingConfig if a model rejects it
        self.doctype = doctype
        self.timeout = timeout
        self.doc = pymupdf.open(pdf_path)
        self.backend = backend
        self.notice = ""
        if backend == "auto":
            self.backend = "ollama" if self.ollama_ready() else "caption"
            if self.backend == "caption":
                self.notice = (f"Ollama with model '{model}' not found at {self.host}; alt text drafted from captions "
                               f"and flagged for review. Install Ollama and run `ollama pull {model}` for AI alt text.")
        elif backend == "gemini" and not self.api_key:
            raise RuntimeError("Gemini needs an API key: create one at https://aistudio.google.com/apikey and enter it in Settings.")
        elif backend == "ollama" and not self.ollama_ready():
            raise RuntimeError(f"Ollama is not running at {self.host} or model '{model}' is not pulled. "
                               f"Start Ollama and run: ollama pull {model}")

    # ------------------------------------------------------------------
    def ollama_ready(self) -> bool:
        if requests is None:
            return False
        try:
            r = requests.get(self.host + "/api/tags", timeout=3)
            names = {m.get("name", "") for m in r.json().get("models", [])}
            return self.model in names or f"{self.model}:latest" in names or any(n.split(":")[0] == self.model for n in names)
        except Exception:
            return False

    def gemini_check(self) -> str:
        """'' if the key and model work, otherwise a short reason."""
        if not self.api_key:
            return "no API key"
        try:
            r = requests.get(f"{self.gemini_host}/v1beta/models/{self.gemini_model}",
                             headers={"x-goog-api-key": self.api_key}, timeout=10)
        except Exception as e:
            return f"cannot reach Google ({type(e).__name__})"
        if r.ok:
            return ""
        try:
            msg = r.json().get("error", {}).get("message", "")
        except Exception:
            msg = r.text[:200]
        return f"{r.status_code}: {msg}"[:300]

    def render(self, page_index: int, bbox, zoom: float = 2.0, max_px: int = 1400) -> bytes:
        """PNG of a region given in PDF user space (y up)."""
        page = self.doc[page_index]
        r = pymupdf.Rect(bbox[0], bbox[1], bbox[2], bbox[3]) * page.transformation_matrix
        r.normalize()
        pad = 4
        r = pymupdf.Rect(r.x0 - pad, r.y0 - pad, r.x1 + pad, r.y1 + pad) & page.rect
        if r.is_empty or r.width < 2 or r.height < 2:
            r = page.rect
        z = min(zoom, max_px / max(r.width, r.height, 1))
        z = max(z, 0.5)
        pix = page.get_pixmap(matrix=pymupdf.Matrix(z, z), clip=r)
        return pix.tobytes("png")

    def thumbnail(self, page_index: int, bbox) -> str:
        return base64.b64encode(self.render(page_index, bbox, zoom=1.0, max_px=360)).decode()

    # ------------------------------------------------------------------
    def describe(self, fig: dict) -> dict:
        """fig: {page, bbox, caption, context, title}. Returns
        {alt, source, decorative, needs_review, thumb}."""
        out = {"alt": "", "source": self.backend, "decorative": False, "needs_review": True, "thumb": ""}
        try:
            out["thumb"] = self.thumbnail(fig["page"], fig["bbox"])
        except Exception:
            pass
        cap = (fig.get("caption") or "").strip()
        if self.backend in ("ollama", "gemini"):
            try:
                text = self._ollama(fig) if self.backend == "ollama" else self._gemini(fig)
                if text.strip().upper().startswith("DECORATIVE"):
                    out.update(alt="", decorative=True, needs_review=False)
                    return out
                out["alt"] = clean_alt(text)
                # AI text on a captioned chart is usually right; complex figures still get a human look
                out["needs_review"] = not bool(out["alt"])
                return out
            except Exception as e:
                out["error"] = str(e)[:300]
                out["source"] = "caption"
                self.failures.append(str(e)[:300])
                if re.match(r"Gemini 40[0134]", str(e)):  # bad key / model: stop trying for this file
                    self.backend = "caption"
        if self.backend in ("caption", "ollama", "gemini"):
            if cap:
                out["alt"] = re.sub(r"\s+", " ", cap)[:600]
                out["source"] = "caption"
            return out
        return out  # none

    def _prompt(self, fig: dict) -> str:
        return PROMPT.format(
            doctype=self.doctype,
            title=fig.get("title") or "(unknown)",
            caption=fig.get("caption") or "(none)",
            context=(fig.get("context") or "(none)")[:900],
        )

    def _gemini(self, fig: dict) -> str:
        img = base64.b64encode(self.render(fig["page"], fig["bbox"])).decode()
        body = {"contents": [{"role": "user", "parts": [
            {"inlineData": {"mimeType": "image/png", "data": img}},
            {"text": self._prompt(fig)}]}],
            "generationConfig": {"temperature": 0.2, "maxOutputTokens": 1024}}
        url = f"{self.gemini_host}/v1beta/models/{self.gemini_model}:generateContent"
        delay = 5.0
        for attempt in range(6):
            if self._thinking:
                body["generationConfig"]["thinkingConfig"] = {"thinkingLevel": "LOW"}
            else:
                body["generationConfig"].pop("thinkingConfig", None)
            r = requests.post(url, json=body, headers={"x-goog-api-key": self.api_key}, timeout=120)
            if r.status_code == 400 and self._thinking and "thinking" in r.text.lower():
                self._thinking = False  # this model has no thinking control
                continue
            if r.status_code in (429, 500, 503) and attempt < 5:  # free-tier rate limit / busy
                wait = float(r.headers.get("retry-after") or delay)
                time.sleep(min(wait, 60))
                delay = min(delay * 2, 60)
                continue
            if not r.ok:
                try:
                    msg = r.json().get("error", {}).get("message", "")
                except Exception:
                    msg = r.text[:200]
                raise RuntimeError(f"Gemini {r.status_code}: {msg}")
            data = r.json()
            cands = data.get("candidates") or []
            if not cands:
                reason = (data.get("promptFeedback") or {}).get("blockReason", "no answer")
                raise RuntimeError(f"Gemini returned no text ({reason})")
            parts = (cands[0].get("content") or {}).get("parts") or []
            return " ".join(p.get("text", "") for p in parts if not p.get("thought"))
        raise RuntimeError("Gemini rate limit: try again in a minute")

    def _ollama(self, fig: dict) -> str:
        img = base64.b64encode(self.render(fig["page"], fig["bbox"])).decode()
        prompt = self._prompt(fig)
        r = requests.post(
            self.host + "/api/chat",
            json={"model": self.model, "stream": False, "options": {"temperature": 0.2},
                  "messages": [{"role": "user", "content": prompt, "images": [img]}]},
            timeout=self.timeout,
        )
        r.raise_for_status()
        return r.json().get("message", {}).get("content", "")

    def close(self):
        self.doc.close()


def clean_alt(text: str) -> str:
    t = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    t = re.sub(r"^\s*(alt[ -]?text\s*:|\*\*alt text:?\*\*)\s*", "", t, flags=re.I)
    t = t.strip().strip('"“”').strip()
    t = re.sub(r"^(an? )?(image|picture|photo) of\s+", "", t, flags=re.I)
    t = re.sub(r"^this figure shows\s+", "", t, flags=re.I)
    t = re.sub(r"\s+", " ", t)
    if t and t[0].islower():
        t = t[0].upper() + t[1:]
    if len(t) > 700:
        cut = t[:700].rfind(". ")
        t = t[: cut + 1] if cut > 200 else t[:700]
    return t

"""AI metadata extraction: local Ollama (free, nothing leaves the computer) or the
Gemini API (free tier). Both return the same fields, checked afterwards by
postprocess.py against the PDF text."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

import requests

FIELDS_CONF = ["title", "creators", "contributors", "date", "abstract", "publisher", "is_part_of", "type"]


@dataclass
class ExtractedMetadata:
    title: str = ""
    creators: list = field(default_factory=list)
    contributors: list = field(default_factory=list)
    date: str = ""
    abstract: str = ""
    abstract_is_verbatim: bool = True
    publisher: str = ""
    is_part_of: str = ""
    type: str = ""
    language: str = ""
    license_name: str = ""
    license_uri: str = ""
    confidence: dict = field(default_factory=dict)

    @classmethod
    def from_json(cls, raw: str) -> "ExtractedMetadata":
        raw = (raw or "").strip()
        if raw.startswith("```"):  # some models wrap JSON in a code fence
            raw = raw.strip("`").removeprefix("json").strip()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as e:
            raise AIError(f"model returned invalid JSON ({e.msg})") from e
        if not isinstance(data, dict):
            raise AIError("model returned JSON that is not an object")
        out = cls()
        for k in ("title", "date", "abstract", "publisher", "is_part_of", "type", "language",
                  "license_name", "license_uri"):
            v = data.get(k)
            setattr(out, k, v.strip() if isinstance(v, str) else "")
        for k in ("creators", "contributors"):
            v = data.get(k)
            if isinstance(v, str):
                v = [x for x in v.split(";")]
            setattr(out, k, [x.strip() for x in (v or []) if isinstance(x, str) and x.strip()])
        out.abstract_is_verbatim = data.get("abstract_is_verbatim") is not False
        conf = data.get("confidence")
        out.confidence = {k: v for k, v in conf.items() if isinstance(v, str)} if isinstance(conf, dict) else {}
        return out


SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "creators": {"type": "array", "items": {"type": "string"}},
        "contributors": {"type": "array", "items": {"type": "string"}},
        "date": {"type": "string"},
        "abstract": {"type": "string"},
        "abstract_is_verbatim": {"type": "boolean"},
        "publisher": {"type": "string"},
        "is_part_of": {"type": "string"},
        "type": {"type": "string"},
        "language": {"type": "string"},
        "license_name": {"type": "string"},
        "license_uri": {"type": "string"},
        "confidence": {"type": "object",
                       "properties": {k: {"type": "string", "enum": ["high", "medium", "low"]} for k in FIELDS_CONF}},
    },
    "required": ["title", "creators", "contributors", "date", "abstract", "abstract_is_verbatim", "publisher",
                 "is_part_of", "type", "language", "license_name", "license_uri", "confidence"],
}

SYSTEM_PROMPT = """You are a metadata librarian. You read the first and last pages of a scholarly \
document (research article, thesis, dissertation, report) and extract Dublin Core metadata.

Rules:
- Use ONLY information printed in the document text. Never invent names, dates or titles.
- If a field is not present in the text, return an empty string or empty list and set its confidence to "low".
- Copy the title exactly as printed, including any subtitle. Remove line breaks.
- Write every person name as "Last, First Middle" (e.g. "Smith, Jane Q."). Drop titles like Dr. or Ph.D.
- Dates: ISO format YYYY-MM-DD, YYYY-MM or YYYY, only as precise as the document states.
- "type" must be exactly one of: {types}.
{field_rules}
Set confidence per field: "high" when the value is printed clearly, "medium" when you had to infer, \
"low" when it is missing or uncertain.

Answer with one JSON object with exactly these keys: title, creators (list), contributors (list), date, \
abstract, abstract_is_verbatim (true/false), publisher, is_part_of, type, language, license_name, \
license_uri, confidence (object of field -> high/medium/low)."""


class AIError(RuntimeError):
    pass


def ollama_ready(host: str, model: str) -> bool:
    try:
        r = requests.get(host.rstrip("/") + "/api/tags", timeout=3)
        names = {m.get("name", "") for m in r.json().get("models", [])}
    except Exception:
        return False
    return model in names or f"{model}:latest" in names or any(n.split(":")[0] == model for n in names)


def build_prompt(document_text: str, filename: str, types: list[str], field_rules: dict[str, str],
                 max_chars: int) -> tuple[str, str]:
    rules = "\n".join(f"- {f}: {r}" for f, r in field_rules.items())
    system = SYSTEM_PROMPT.format(types=", ".join(types), field_rules=rules)
    if len(document_text) > max_chars:
        head = int(max_chars * 0.85)  # keep the front (title page, abstract) and the end (licence)
        document_text = (document_text[:head] + "\n\n[... middle omitted ...]\n\n"
                         + document_text[-(max_chars - head):])
    user = f"File name: {filename}\n\nDocument text:\n<<<\n{document_text}\n>>>\n\nReturn the metadata JSON."
    return system, user


class Extractor:
    """backend: 'ollama' or 'gemini'."""

    def __init__(self, backend: str, *, ollama_host: str = "http://localhost:11434", model: str = "gemma3:4b",
                 api_key: str = "", gemini_model: str = "gemini-3.5-flash-lite",
                 gemini_host: str = "https://generativelanguage.googleapis.com", timeout: float = 600):
        self.backend, self.host, self.model = backend, ollama_host.rstrip("/"), model
        self.api_key, self.gemini_model, self.gemini_host = api_key, gemini_model, gemini_host
        self.timeout = timeout
        self._thinking = True

    @property
    def label(self) -> str:
        return f"Ollama ({self.model})" if self.backend == "ollama" else f"Gemini ({self.gemini_model})"

    def extract(self, document_text: str, filename: str, *, types, field_rules, max_chars=12000) -> ExtractedMetadata:
        system, user = build_prompt(document_text, filename, types, field_rules, max_chars)
        raw = self._ollama(system, user) if self.backend == "ollama" else self._gemini(system, user)
        return ExtractedMetadata.from_json(raw)

    def _ollama(self, system: str, user: str) -> str:
        payload = {"model": self.model, "stream": False, "format": SCHEMA,
                   "options": {"temperature": 0, "num_ctx": 8192},
                   "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        try:
            r = requests.post(self.host + "/api/chat", json=payload, timeout=self.timeout)
            r.raise_for_status()
        except requests.RequestException as e:
            raise AIError(f"Ollama request failed: {e}") from e
        return r.json().get("message", {}).get("content", "")

    def _gemini(self, system: str, user: str) -> str:
        if not self.api_key:
            raise AIError("no Gemini API key")
        body = {"systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": user}]}],
                "generationConfig": {"temperature": 0, "maxOutputTokens": 4096,
                                     "responseMimeType": "application/json"}}
        url = f"{self.gemini_host}/v1beta/models/{self.gemini_model}:generateContent"
        delay = 5.0
        for attempt in range(6):
            if self._thinking:
                body["generationConfig"]["thinkingConfig"] = {"thinkingLevel": "LOW"}
            else:
                body["generationConfig"].pop("thinkingConfig", None)
            try:
                r = requests.post(url, json=body, headers={"x-goog-api-key": self.api_key}, timeout=120)
            except requests.RequestException as e:
                raise AIError(f"cannot reach Google ({type(e).__name__})") from e
            if r.status_code == 400 and self._thinking and "thinking" in r.text.lower():
                self._thinking = False  # this model has no thinking control
                continue
            if r.status_code in (429, 500, 503) and attempt < 5:  # free-tier rate limit / busy
                time.sleep(min(float(r.headers.get("retry-after") or delay), 60))
                delay = min(delay * 2, 60)
                continue
            if not r.ok:
                try:
                    msg = r.json().get("error", {}).get("message", "")
                except ValueError:
                    msg = r.text[:200]
                raise AIError(f"Gemini {r.status_code}: {msg}"[:300])
            data = r.json()
            cands = data.get("candidates") or []
            if not cands:
                raise AIError("Gemini returned no answer ("
                              + (data.get("promptFeedback") or {}).get("blockReason", "unknown") + ")")
            parts = (cands[0].get("content") or {}).get("parts") or []
            return "".join(p.get("text", "") for p in parts if not p.get("thought"))
        raise AIError("Gemini rate limit: try again in a minute")

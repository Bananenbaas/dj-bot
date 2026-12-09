"""Minimale REST-client voor de Gemini API (geen SDK nodig)."""
import base64
import copy
import json
import os
import urllib.error
import urllib.request

API_BASE = os.environ.get("GEMINI_API_BASE", "https://generativelanguage.googleapis.com/v1beta")

# Vooraf ingestelde stemmen; gelden voor de gespreksmodus (Live) én het voorleesmodel (TTS).
VOICES = ["Orus", "Charon", "Fenrir", "Puck", "Algenib", "Iapetus", "Kore", "Aoede", "Leda", "Zephyr"]

RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "heard": {"type": "STRING", "description": "Letterlijke transcriptie van wat de spreker vroeg, zonder wekwoord."},
        "addressed": {"type": "BOOLEAN", "description": "Of de spreker Johan echt iets vraagt of zegt."},
        "answer": {"type": "STRING", "description": "Wat Johan hardop terugzegt; leeg als addressed false is."},
        "remember": {
            "type": "ARRAY",
            "description": "Alleen als iemand expliciet vraagt iets te onthouden; anders leeg.",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "who": {"type": "STRING", "description": "Id van de persoon, bijv. P1."},
                    "fact": {"type": "STRING", "description": "Kort feit in de derde persoon."},
                },
                "required": ["who", "fact"],
            },
        },
    },
    "required": ["heard", "addressed", "answer"],
}


NO_TOOL = "geen"


def response_schema(tools: list[dict]) -> dict:
    """RESPONSE_SCHEMA plus een optioneel 'tool'-veld met de parameters van alle functies samen."""
    if not tools:
        return RESPONSE_SCHEMA
    props: dict = {"name": {"type": "STRING", "enum": [NO_TOOL] + [t["name"] for t in tools],
                            "description": "Welke functie; 'geen' als er geen nodig is."}}
    for t in tools:
        for key, val in ((t.get("parameters") or {}).get("properties") or {}).items():
            props.setdefault(key, val)
    schema = copy.deepcopy(RESPONSE_SCHEMA)
    schema["properties"]["tool"] = {"type": "OBJECT", "properties": props, "required": ["name"],
                                    "description": "Alleen als een functie nodig is; anders name 'geen'."}
    return schema


class LLMError(Exception):
    def __init__(self, message: str, status: int | None = None, details: list | None = None):
        super().__init__(message)
        self.status = status
        self.details = details or []  # error.details van Google (QuotaFailure, RetryInfo, ...)


def _request(method: str, path: str, key: str, body: dict | None = None, timeout: float = 45) -> dict:
    req = urllib.request.Request(
        f"{API_BASE}/{path}",
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
        headers={"x-goog-api-key": key, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read(10 * 1024 * 1024))
    except urllib.error.HTTPError as exc:
        detail, details = "", []
        try:
            err = json.loads(exc.read(65536)).get("error", {})
            detail = str(err.get("message", ""))
            details = [d for d in err.get("details", []) if isinstance(d, dict)]
        except Exception:
            pass
        raise LLMError(f"Gemini HTTP {exc.code}: {detail[:200]}", exc.code, details) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise LLMError(f"Gemini onbereikbaar: {exc}") from exc


def generate_speech(key: str, model: str, voice: str, prompt: str, timeout: float = 10,
                    style: str = "") -> tuple[bytes, str]:
    """Voorleesmodel: geeft (audio, mimeType). Gezien: audio/wav (24 kHz) of audio/L16;rate=24000.
    style gaat als speech_metadata mee (3.8 leest de tekst letterlijk voor)."""
    part: dict = {"text": prompt}
    if style:
        part["speech_metadata"] = {"style": style}
    body = {
        "contents": [{"parts": [part]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}},
        },
    }
    data = _request("POST", f"models/{model}:generateContent", key, body, timeout=timeout)
    try:
        part = data["candidates"][0]["content"]["parts"][0]["inlineData"]
        return base64.b64decode(part["data"]), str(part.get("mimeType", ""))
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise LLMError("Gemini gaf geen audio terug") from exc


def list_models(key: str) -> list[str]:
    data = _request("GET", "models?pageSize=200", key, timeout=15)
    out = []
    for m in data.get("models", []):
        if "generateContent" in m.get("supportedGenerationMethods", []):
            out.append(m.get("name", "").removeprefix("models/"))
    return sorted(out)


def _fast(model: str) -> dict:
    # Gemma denkt standaard lang na (12-22 s); "minimal" geeft vrijwel dezelfde zin in ~1 s.
    return {"thinkingConfig": {"thinkingLevel": "minimal"}} if model.startswith("gemma") else {}


def retryable(exc: LLMError) -> bool:
    """Fouten waarbij een ander model wel kan werken: overbelast, quotum, time-out."""
    return exc.status is None or exc.status == 429 or exc.status >= 500


def ask(key: str, model: str, system: str, history: list[dict], text: str, wav: bytes | None,
        timeout: float = 12, schema: dict | None = None) -> dict:
    """Blokkerend. Geeft {'heard', 'addressed', 'answer', 'remember', 'tool'}; tool is None of
    {'name', 'args'}."""
    parts: list[dict] = [{"text": text}]
    if wav is not None:
        parts.append({"inlineData": {"mimeType": "audio/wav", "data": base64.b64encode(wav).decode()}})
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [*history, {"role": "user", "parts": parts}],
        "generationConfig": {"responseMimeType": "application/json", "responseSchema": schema or RESPONSE_SCHEMA,
                             **_fast(model)},
    }
    data = _request("POST", f"models/{model}:generateContent", key, body, timeout=timeout)
    candidates = data.get("candidates") or []
    if not candidates:
        reason = (data.get("promptFeedback") or {}).get("blockReason", "geen antwoord")
        raise LLMError(f"Gemini gaf geen antwoord ({reason})")
    raw = "".join(p.get("text", "") for p in (candidates[0].get("content") or {}).get("parts", []) if not p.get("thought"))
    try:
        result = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise LLMError("Gemini gaf geen geldige JSON") from exc
    remember = []
    for item in result.get("remember") or []:
        if isinstance(item, dict) and str(item.get("fact", "")).strip():
            remember.append({"who": str(item.get("who", "")).strip(), "fact": str(item["fact"]).strip()})
    tool = result.get("tool")
    if isinstance(tool, dict) and str(tool.get("name", "")).strip() not in ("", NO_TOOL):
        tool = {"name": str(tool["name"]).strip(),
                "args": {k: v for k, v in tool.items() if k != "name" and v not in (None, "", [])}}
    else:
        tool = None
    return {
        "tool": tool,
        "heard": str(result.get("heard", "")).strip(),
        "addressed": bool(result.get("addressed", False)),
        "answer": str(result.get("answer", "")).strip(),
        "remember": remember,
    }


def generate_text(key: str, model: str, system: str, prompt: str, timeout: float = 25) -> str:
    """Blokkerend. Vrije tekst zonder schema (bijv. een aankondiging)."""
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": _fast(model),
    }
    data = _request("POST", f"models/{model}:generateContent", key, body, timeout=timeout)
    candidates = data.get("candidates") or []
    if not candidates:
        raise LLMError("geen antwoord")
    text = "".join(p.get("text", "") for p in (candidates[0].get("content") or {}).get("parts", []) if not p.get("thought"))
    return " ".join(text.split()).strip().strip('"')

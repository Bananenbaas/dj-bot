"""Gemini-voorleesmodel: dezelfde stemmen als de gespreksmodus. Teksten die terugkomen (welkom, vaste
berichten) worden op schijf bewaard, zodat ze geen limiet kosten en direct spelen."""
import asyncio
import hashlib
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from .. import audio
from ..ai import gemini as llm

# Elk model heeft een eigen gratis limiet (dec 2026: 10 per dag, 3 per minuut). 2.5 Flash TTS bewust niet: 48 s per zin.
MODELS = [
    ("gemini-3.8-flash-tts", "3.8 Flash (aanbevolen)"),
    ("gemini-3.8-flash-lite-tts", "3.8 Flash Lite (sneller)"),
    ("gemini-3.1-flash-tts-preview", "3.1 Flash"),
]
SHORT = {"gemini-3.8-flash-tts": "3.8 Flash", "gemini-3.8-flash-lite-tts": "3.8 Flash Lite",
         "gemini-3.1-flash-tts-preview": "3.1 Flash"}
DEFAULT_MODEL = MODELS[0][0]
# 3.1 kent geen speech_metadata en volgt een regieaanwijzing in de tekst; 3.8 zou die hardop voorlezen.
INLINE_STYLE = {"gemini-3.1-flash-tts-preview"}
CACHE_MAX_FILES = 500
CACHE_MAX_BYTES = 200 * 1024 * 1024
PAUSE_ERROR_S = 60
PAUSE_MINUTE_S = 60  # minuutlimiet zonder wachttijd van Google
PAUSE_QUOTA_S = 600  # onbekende limiet zonder wachttijd van Google
MAX_PAUSE_S = 26 * 3600
GOOGLE_TZ = ZoneInfo("America/Los_Angeles")  # daglimieten beginnen om middernacht Pacific-tijd opnieuw

REASONS = {"quota": "limiet bereikt", "timeout": "time-out", "error": "fout bij Google",
           "paused": "pauze na eerdere fout", "nokey": "geen sleutel"}
LIMITS = {"day": "daglimiet", "minute": "minuutlimiet", "quota": "limiet"}


class GeminiVoiceError(Exception):
    def __init__(self, message: str, reason: str = "error", logged: bool = False):
        super().__init__(message)
        self.reason = reason
        self.logged = logged  # al in het logboek gemeld (pauze) of bewust stil


class GeminiVoicePaused(GeminiVoiceError):
    """Niet geprobeerd: pauze na een fout, of de limiet van alle modellen is op (niet opnieuw loggen)."""

    def __init__(self, message: str, reason: str = "paused"):
        super().__init__(message, reason, logged=True)


@dataclass
class Pause:
    until: float  # monotonic
    until_ms: int
    kind: str  # day / minute / quota


def next_reset(now: datetime | None = None) -> datetime:
    """Volgende middernacht Pacific-tijd: dan beginnen de daglimieten van Google opnieuw."""
    now = (now or datetime.now(GOOGLE_TZ)).astimezone(GOOGLE_TZ)
    return datetime.combine(now.date() + timedelta(days=1), dtime(0), GOOGLE_TZ)


def _reason(exc: llm.LLMError) -> str:
    if exc.status == 429:
        return "quota"
    cause = exc.__cause__
    if exc.status is None and (isinstance(cause, TimeoutError) or isinstance(getattr(cause, "reason", None), TimeoutError)
                               or "timed out" in str(exc)):
        return "timeout"
    return "error"


def quota_pause(exc: llm.LLMError) -> tuple[str, int]:
    """(soort limiet, seconden) uit de 429-details: QuotaFailure.quotaId en RetryInfo.retryDelay."""
    kind, delay = "quota", None
    for det in exc.details:
        typ = str(det.get("@type", ""))
        if typ.endswith("QuotaFailure"):
            ids = " ".join(str(v.get("quotaId", "")) for v in det.get("violations", []))
            kind = "day" if "PerDay" in ids else "minute" if "PerMinute" in ids else kind
        elif typ.endswith("RetryInfo"):
            m = re.fullmatch(r"([\d.]+)s", str(det.get("retryDelay", "")))
            delay = float(m.group(1)) if m else None
    if kind == "day":  # een daglimiet loopt altijd tot de reset, ook als Google een kortere wachttijd noemt
        delay = max(delay or 0, (next_reset() - datetime.now(GOOGLE_TZ)).total_seconds())
    elif delay is None:
        delay = PAUSE_MINUTE_S if kind == "minute" else PAUSE_QUOTA_S
    return kind, int(min(max(delay, 5), MAX_PAUSE_S))


class GeminiVoiceTTS:
    id = "gemini"
    name = "Gemini (zelfde stem als de gespreksmodus)"

    def __init__(self, cache_dir: Path):
        self.cache_dir = cache_dir
        self.paused_until = 0.0  # pauze na een fout (geen limiet): geldt voor alle modellen
        self.paused_until_ms = 0
        self.pause_reason = ""
        self.limits: dict[str, Pause] = {}  # per model: limiet bereikt
        self.last_error = ""
        self.last_error_ms = 0
        self.log: Callable[[str], None] = lambda message: None  # Bot zet hier het logboek in
        self.tz = ZoneInfo("Europe/Amsterdam")

    # --- status ---

    @staticmethod
    def chain(model: str, fallback: bool) -> list[str]:
        model = model if model in SHORT else DEFAULT_MODEL
        return [model] + [m for m, _ in MODELS if m != model] if fallback else [model]

    def _limit(self, model: str) -> Pause | None:
        p = self.limits.get(model)
        return p if p and time.monotonic() < p.until else None

    def _hhmm(self, ms: int) -> str:
        return datetime.fromtimestamp(ms / 1000, self.tz).strftime("%H:%M")

    def available(self, chain: list[str]) -> bool:
        return time.monotonic() >= self.paused_until and any(self._limit(m) is None for m in chain)

    def status(self, chain: list[str] | None = None) -> dict:
        """Voor de GUI: per model beschikbaar of limiet (tot wanneer), pauze na een fout, de laatste fout."""
        chain = chain or [DEFAULT_MODEL]
        models = []
        for m in chain:
            p = self._limit(m)
            models.append({"id": m, "label": SHORT.get(m, m), "limit": LIMITS[p.kind] if p else "",
                           "until_ms": p.until_ms if p else 0})
        error_pause = time.monotonic() < self.paused_until
        limited = [x for x in models if x["limit"]]
        all_out = len(limited) == len(models)
        if error_pause:
            paused, until, reason = True, self.paused_until_ms, self.pause_reason
        elif all_out:
            first = min(limited, key=lambda x: x["until_ms"])
            paused, until = True, first["until_ms"]
            reason = f"{first['limit']} van {'alle modellen' if len(models) > 1 else first['label']}"
        else:
            paused, until, reason = False, 0, ""
        using = next((x["label"] for x in models if not x["limit"]), "")
        return {"paused": paused, "until_ms": until, "reason": reason, "models": models,
                "using": using if limited and not paused else "", "last_error": self.last_error,
                "last_error_ms": self.last_error_ms}

    def _failed(self, message: str) -> None:
        self.last_error = message
        self.last_error_ms = int(time.time() * 1000)

    # --- opslag ---

    def voices(self) -> list[tuple[str, str]]:
        return [(v, v) for v in llm.VOICES]

    async def synth(self, text: str, voice: str) -> bytes:
        return (await self.speak(text, voice))[0]

    @staticmethod
    def prompt(model: str, text: str, style: str) -> tuple[str, str]:
        """(tekst voor Google, stijl als speech_metadata)."""
        if style and model in INLINE_STYLE:
            return f"Zeg {style}: {text}", ""
        return text, style

    def _path(self, model: str, voice: str, text: str, style: str) -> Path:
        sent, meta = self.prompt(model, text, style)
        # Stijl apart in de sleutel: oude opnames met de voorgelezen aanwijzing worden niet hergebruikt.
        key = f"{model}\n{voice}\n{sent}" + (f"\nstyle={meta}" if meta else "")
        digest = hashlib.sha256(key.encode()).hexdigest()
        return self.cache_dir / f"{digest}.pcm"

    def cached(self, text: str, voice: str, style: str, chain: list[str]) -> Path | None:
        """Bewaarde versie van deze tekst, van welk model in de rij ook (eerst het gekozen model)."""
        for m in chain:
            path = self._path(m, voice, text, style)
            if path.is_file() and path.stat().st_size:
                return path
        return None

    def forget(self, text: str, voice: str, style: str, chain: list[str]) -> None:
        for m in chain:
            self._path(m, voice, text, style).unlink(missing_ok=True)

    # --- spreken ---

    async def speak(self, text: str, voice: str, model: str = DEFAULT_MODEL, style: str = "",
                    persist: bool = True, fallback: bool = False) -> tuple[bytes, bool, str]:
        """Geeft (PCM 48 kHz mono, uit opslag, model). Fout → GeminiVoiceError; de beller valt terug op Piper.
        Met fallback: is de limiet van een model op, dan het volgende model uit MODELS."""
        chain = self.chain(model, fallback)
        hit = self.cached(text, voice, style, chain)
        if hit:
            try:
                pcm = await asyncio.to_thread(hit.read_bytes)
                os.utime(hit)  # minst recent gebruikt gaat het eerst weg
                if pcm:
                    return pcm, True, ""
            except OSError:
                pass  # net opgeruimd: gewoon opnieuw maken
        if time.monotonic() < self.paused_until:
            raise GeminiVoicePaused(f"tijdelijk uit ({self.pause_reason})")
        key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not key:
            raise GeminiVoiceError("GEMINI_API_KEY ontbreekt", "nokey")
        tried = False
        for m in chain:
            if self._limit(m):
                continue
            tried = True
            try:
                sent, meta = self.prompt(m, text, style)
                raw, mime = await asyncio.to_thread(llm.generate_speech, key, m, voice, sent, style=meta)
            except llm.LLMError as exc:
                self._failed(str(exc))
                reason = _reason(exc)
                if reason == "quota":
                    self._set_limit(m, exc, chain)
                    continue
                self.paused_until = time.monotonic() + PAUSE_ERROR_S
                self.paused_until_ms = int(time.time() * 1000) + PAUSE_ERROR_S * 1000
                self.pause_reason = REASONS[reason]
                self.log(f"Gemini-stem {PAUSE_ERROR_S // 60} min gepauzeerd ({self.pause_reason}), "
                         f"tot {self._hhmm(self.paused_until_ms)} Piper: {exc}")
                raise GeminiVoiceError(str(exc), reason, logged=True) from exc
            pcm = await self._decode(raw, mime)
            if persist:
                await asyncio.to_thread(self._store, self._path(m, voice, text, style), pcm)
            return pcm, False, m
        if not tried:
            raise GeminiVoicePaused("limiet van alle modellen bereikt", "quota")
        raise GeminiVoiceError("limiet van alle modellen bereikt", "quota", logged=True)

    def _set_limit(self, model: str, exc: llm.LLMError, chain: list[str]) -> None:
        kind, seconds = quota_pause(exc)
        until_ms = int(time.time() * 1000) + seconds * 1000
        self.limits[model] = Pause(time.monotonic() + seconds, until_ms, kind)
        rest = next((m for m in chain if self._limit(m) is None), None)
        then = f"tot dan via {SHORT.get(rest, rest)}" if rest else "tot dan Piper"
        self.log(f"Gemini-stem: {LIMITS[kind]} van {SHORT.get(model, model)} bereikt, weer om {self._hhmm(until_ms)}; {then}")

    async def _decode(self, raw: bytes, mime: str) -> bytes:
        if raw[:4] == b"RIFF":
            pcm = await audio.decode_bytes(raw)
        else:
            rate = re.search(r"rate=(\d+)", mime)
            pcm = await audio.resample(raw, int(rate.group(1)) if rate else 24000)
        if not pcm:
            self._failed("lege audio van Google")
            raise GeminiVoiceError("lege audio van Google")
        return pcm

    def _store(self, path: Path, pcm: bytes) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(pcm)
        tmp.replace(path)
        self.prune()

    def prune(self) -> None:
        files = sorted((p for p in self.cache_dir.glob("*.pcm")), key=lambda p: p.stat().st_mtime)
        total = sum(p.stat().st_size for p in files)
        while files and (len(files) > CACHE_MAX_FILES or total > CACHE_MAX_BYTES):
            oldest = files.pop(0)
            total -= oldest.stat().st_size
            oldest.unlink(missing_ok=True)

"""Gemini-voorleesmodel: dezelfde stemmen als de gespreksmodus. Teksten die terugkomen (welkom, vaste
berichten) worden op schijf bewaard, zodat ze geen limiet kosten en direct spelen."""
import asyncio
import hashlib
import os
import re
import time
from pathlib import Path

from .. import audio
from ..ai import gemini as llm

MODELS = [
    ("gemini-3.8-flash-tts", "3.8 Flash (aanbevolen)"),
    ("gemini-3.8-flash-lite-tts", "3.8 Flash Lite (sneller)"),
]
DEFAULT_MODEL = MODELS[0][0]
CACHE_MAX_FILES = 500
CACHE_MAX_BYTES = 200 * 1024 * 1024
PAUSE_QUOTA_S = 600  # na "limiet bereikt" even niet proberen: anders wacht elk bericht op een fout
PAUSE_ERROR_S = 60


class GeminiVoiceError(Exception):
    pass


class GeminiVoicePaused(GeminiVoiceError):
    """Na een fout tijdelijk niet geprobeerd (niet opnieuw loggen)."""


class GeminiVoiceTTS:
    id = "gemini"
    name = "Gemini (zelfde stem als de gespreksmodus)"

    def __init__(self, cache_dir: Path):
        self.cache_dir = cache_dir
        self.paused_until = 0.0
        self.pause_reason = ""

    def voices(self) -> list[tuple[str, str]]:
        return [(v, v) for v in llm.VOICES]

    async def synth(self, text: str, voice: str) -> bytes:
        return (await self.speak(text, voice))[0]

    @staticmethod
    def prompt(text: str, style: str) -> str:
        return f"Zeg {style}: {text}" if style else text

    def _path(self, model: str, voice: str, prompt: str) -> Path:
        digest = hashlib.sha256(f"{model}\n{voice}\n{prompt}".encode()).hexdigest()
        return self.cache_dir / f"{digest}.pcm"

    async def speak(self, text: str, voice: str, model: str = DEFAULT_MODEL, style: str = "",
                    persist: bool = True) -> tuple[bytes, bool]:
        """Geeft (PCM 48 kHz mono, uit opslag). Fout → GeminiVoiceError; de beller valt terug op Piper."""
        prompt = self.prompt(text, style)
        path = self._path(model, voice, prompt)
        if path.is_file():
            pcm = await asyncio.to_thread(path.read_bytes)
            if pcm:
                os.utime(path)  # minst recent gebruikt gaat het eerst weg
                return pcm, True
        if time.monotonic() < self.paused_until:
            raise GeminiVoicePaused(f"tijdelijk uit ({self.pause_reason})")
        key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not key:
            raise GeminiVoiceError("GEMINI_API_KEY ontbreekt")
        try:
            raw, mime = await asyncio.to_thread(llm.generate_speech, key, model, voice, prompt)
        except llm.LLMError as exc:
            quota = exc.status == 429
            self.paused_until = time.monotonic() + (PAUSE_QUOTA_S if quota else PAUSE_ERROR_S)
            self.pause_reason = "limiet bereikt" if quota else "fout bij Google"
            raise GeminiVoiceError(str(exc)) from exc
        if raw[:4] == b"RIFF":
            pcm = await audio.decode_bytes(raw)
        else:
            rate = re.search(r"rate=(\d+)", mime)
            pcm = await audio.resample(raw, int(rate.group(1)) if rate else 24000)
        if not pcm:
            raise GeminiVoiceError("lege audio van Google")
        if persist:
            await asyncio.to_thread(self._store, path, pcm)
        return pcm, False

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

"""Tekst-naar-spraak providers. Elke provider levert PCM s16le 48 kHz mono."""
import asyncio
import logging
import re
import urllib.parse
import urllib.request
from collections import OrderedDict
from pathlib import Path
from typing import Protocol

from .. import audio
from .gemini_voice import GeminiVoiceTTS
from .piper import PiperTTS

log = logging.getLogger("djbot.tts")


class TTSError(Exception):
    pass


class Provider(Protocol):
    id: str
    name: str

    def voices(self) -> list[tuple[str, str]]: ...

    async def synth(self, text: str, voice: str) -> bytes: ...


class GoogleTranslateTTS:
    """De (onofficiële) Google Translate-stem die SinusBot gebruikte. Alleen vrouwelijk."""

    id = "google"
    name = "Google Translate (onofficieel, vrouwenstem)"
    URL = "https://translate.google.com/translate_tts?ie=UTF-8&client=tw-ob&tl={lang}&q={q}"
    MAX_CHARS = 180

    def voices(self) -> list[tuple[str, str]]:
        return [("nl", "Nederlands"), ("en", "Engels"), ("de", "Duits")]

    @classmethod
    def _split(cls, text: str) -> list[str]:
        parts, cur = [], ""
        for word in text.split():
            if len(cur) + len(word) + 1 > cls.MAX_CHARS and cur:
                parts.append(cur)
                cur = ""
            cur = f"{cur} {word}".strip()
        if cur:
            parts.append(cur)
        return parts

    def _fetch(self, url: str) -> bytes:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status != 200:
                raise TTSError(f"google tts http {resp.status}")
            return resp.read(5 * 1024 * 1024)

    async def synth(self, text: str, voice: str) -> bytes:
        lang = voice if re.fullmatch(r"[a-z]{2}(-[A-Z]{2})?", voice or "") else "nl"
        out = b""
        for part in self._split(text):
            url = self.URL.format(lang=lang, q=urllib.parse.quote(part))
            mp3 = await asyncio.to_thread(self._fetch, url)
            out += await audio.decode_bytes(mp3)
        return out


class TTS:
    def __init__(self, data_dir: Path):
        self.gemini = GeminiVoiceTTS(data_dir / "tts-cache")
        self.providers: dict[str, Provider] = {
            "piper": PiperTTS(data_dir / "voices"),
            "google": GoogleTranslateTTS(),
            "gemini": self.gemini,
        }
        self._cache: OrderedDict[tuple[str, str, str], bytes] = OrderedDict()

    async def synth(self, text: str, provider: str, voice: str) -> bytes:
        text = " ".join(text.split())
        if not text:
            return b""
        prov = self.providers.get(provider) or self.providers["piper"]
        key = (prov.id, voice, text)
        if key in self._cache:
            self._cache.move_to_end(key)
            return self._cache[key]
        pcm = await prov.synth(text, voice)
        self._cache[key] = pcm
        while len(self._cache) > 64:
            self._cache.popitem(last=False)
        return pcm

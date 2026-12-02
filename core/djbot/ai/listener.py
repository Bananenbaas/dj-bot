"""Luistert per spreker: knipt spraak in uitingen, zoekt lokaal naar het wake word en
geeft een vraag door aan de assistent. Audio wordt nooit opgeslagen."""
from __future__ import annotations

import asyncio
import io
import logging
import re
import time
import wave
from dataclasses import dataclass, field
from typing import Awaitable, Callable

import numpy as np

from .stt import LocalSTT

log = logging.getLogger("djbot.ai.listener")

IN_RATE = 48000
OUT_RATE = 16000
MAX_UTTERANCE_S = 15.0
MIN_UTTERANCE_S = 0.35
SILENCE_END_S = 0.8
WAKE_WINDOW_S = 5.0
ARMED_S = 8.0
STOP_WORDS = {"stop", "stil", "ophouden", "hou", "kop"}

# Laagdoorlaatfilter (gevensterde sinc, 7,2 kHz) vóór decimatie 48 → 16 kHz.
_TAPS = 63
_n = np.arange(_TAPS) - (_TAPS - 1) / 2
_FIR = np.sinc(2 * 7200 / IN_RATE * _n) * np.hamming(_TAPS)
_FIR = (_FIR / _FIR.sum()).astype(np.float32)


def to_16k(pcm48: bytes) -> bytes:
    x = np.frombuffer(pcm48, dtype="<i2").astype(np.float32)
    y = np.convolve(x, _FIR, mode="same")[::3]
    return np.clip(y, -32768, 32767).astype("<i2").tobytes()


def wav_bytes(pcm16k: bytes) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(OUT_RATE)
        w.writeframes(pcm16k)
    return buf.getvalue()


def normalize(word: str) -> str:
    return re.sub(r"[^a-z]", "", word.lower().replace("é", "e").replace("è", "e"))


@dataclass
class Speaker:
    chunks: list[bytes] = field(default_factory=list)
    samples: int = 0
    last_frame: float = 0.0
    armed_until: float = 0.0


@dataclass
class Detection:
    clid: int
    pcm16k: bytes
    words: list[str]
    kind: str  # "question" | "wake_only" | "stop" | "followup"


Handler = Callable[[Detection], Awaitable[None]]


class Listener:
    def __init__(self, stt: LocalSTT, handler: Handler, should_listen: Callable[[int], bool],
                 diagnose: Callable[[int, float, str, str], None] | None = None):
        self.stt = stt
        self.handler = handler
        self.should_listen = should_listen
        # diagnose(clid, duur, verstaan, uitkomst): alleen aangeroepen voor wie diagnose aan heeft.
        self.diagnose = diagnose
        # Gespreksmodus: audio van de gesprekspartner gaat rechtstreeks naar de sessie.
        self.route_voice: Callable[[int, bytes], bool] | None = None
        self.route_end: Callable[[int], bool] | None = None
        self.enabled = False
        self.wake_words: set[str] = {"johan"}
        self.speakers: dict[int, Speaker] = {}
        self._sweeper: asyncio.Task | None = None
        self._jobs: set[asyncio.Task] = set()

    def start(self) -> None:
        self._sweeper = asyncio.create_task(self._sweep())

    def configure(self, enabled: bool, wake_words: list[str]) -> None:
        self.enabled = enabled
        self.wake_words = {normalize(w) for w in wake_words if normalize(w)} or {"johan"}
        if not enabled:
            self.speakers.clear()

    def armed(self) -> bool:
        """Wacht Johan nog op een vraag (na een kaal "Hé Johan")?"""
        now = time.monotonic()
        return any(sp.armed_until > now for sp in self.speakers.values())

    def arm(self, clid: int) -> None:
        if not self.should_listen(clid):
            return  # bijv. privacy aangezet terwijl de vraag nog liep
        self.speakers.setdefault(clid, Speaker()).armed_until = time.monotonic() + ARMED_S

    # --- invoer van de bridge (moet snel zijn) ---

    def on_voice(self, clid: int, pcm48: bytes) -> None:
        if self.route_voice and self.route_voice(clid, pcm48):
            return
        if not self.enabled or not self.stt.ready:
            return
        sp = self.speakers.get(clid)
        if sp is None:
            # Wie niet mag (UID-lijst), wordt ook lokaal niet verwerkt.
            if not self.should_listen(clid):
                return
            sp = self.speakers[clid] = Speaker()
        sp.last_frame = time.monotonic()
        if sp.samples < MAX_UTTERANCE_S * IN_RATE:
            sp.chunks.append(pcm48)
            sp.samples += len(pcm48) // 2

    def on_talk(self, clid: int, talking: bool) -> None:
        if not talking:
            if self.route_end and self.route_end(clid):
                return
            self._finish(clid)

    def take_buffered(self, clid: int) -> bytes:
        """Audio die al binnenkwam na de wake-zin (gaat naar de gespreksessie)."""
        sp = self.speakers.get(clid)
        if not sp or not sp.chunks:
            return b""
        pcm = b"".join(sp.chunks)
        sp.chunks, sp.samples = [], 0
        return pcm

    def forget(self, clid: int) -> None:
        self.speakers.pop(clid, None)

    # --- verwerking ---

    async def _sweep(self) -> None:
        # Vangnet als er geen "talk"-event komt: einde na SILENCE_END_S stilte.
        while True:
            await asyncio.sleep(0.25)
            now = time.monotonic()
            for clid, sp in list(self.speakers.items()):
                if sp.chunks and now - sp.last_frame > SILENCE_END_S:
                    self._finish(clid)

    def _finish(self, clid: int) -> None:
        sp = self.speakers.get(clid)
        if not sp or not sp.chunks:
            return
        pcm48 = b"".join(sp.chunks)
        sp.chunks, sp.samples = [], 0
        log.debug("utterance from clid %d: %.2f s", clid, len(pcm48) / 2 / IN_RATE)
        if len(pcm48) / 2 / IN_RATE < MIN_UTTERANCE_S:
            return
        armed = sp.armed_until > time.monotonic()
        if armed:
            sp.armed_until = 0.0
        job = asyncio.create_task(self._process(clid, pcm48, armed))
        self._jobs.add(job)
        job.add_done_callback(self._jobs.discard)

    async def _process(self, clid: int, pcm48: bytes, armed: bool) -> None:
        pcm16 = await asyncio.to_thread(to_16k, pcm48)
        if armed:
            # Vervolgvraag na alleen "Hé Johan": geen wake word nodig.
            if self.diagnose:
                self.diagnose(clid, len(pcm16) / 2 / OUT_RATE, "", "vervolgvraag, direct naar Gemini")
            await self.handler(Detection(clid, pcm16, [], "followup"))
            return
        window = pcm16[: int(WAKE_WINDOW_S * OUT_RATE) * 2]
        words = await asyncio.to_thread(self.stt.transcribe, window)
        tokens = [normalize(w.get("word", "")) for w in words]
        hits = [i for i, t in enumerate(tokens) if t in self.wake_words]
        duration = len(pcm16) / 2 / OUT_RATE
        if not hits:
            log.debug("no wake word in: %s", " ".join(tokens))
            if self.diagnose:
                self.diagnose(clid, duration, " ".join(tokens), "geen wake word")
            return
        rest = [t for t in tokens[hits[0] + 1:] if t]
        if rest and len(tokens) <= 4 and set(rest) & STOP_WORDS:
            kind = "stop"
        elif not rest and duration - float(words[hits[0]].get("end", 0)) < 0.7:
            kind = "wake_only"
        else:
            kind = "question"
        log.info("wake word from clid %d: %s (%s)", clid, " ".join(tokens), kind)
        if self.diagnose:
            self.diagnose(clid, duration, " ".join(tokens), f"wake word → {kind}")
        await self.handler(Detection(clid, pcm16, tokens, kind))

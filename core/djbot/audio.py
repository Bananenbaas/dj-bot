"""Audio-hulpmiddelen. Alle audio richting TeamSpeak is PCM s16le, 48 kHz, mono."""
import asyncio
import logging
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from .bridge import Bridge

RATE = 48000
BYTES_PER_SEC = RATE * 2
CHUNK_SEC = 0.2
LEAD_SEC = 0.6

log = logging.getLogger("djbot.audio")


class AudioError(Exception):
    pass


async def _ffmpeg(args: list[str], data: bytes | None = None, timeout: float = 120) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", *args,
        stdin=asyncio.subprocess.PIPE if data is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(data), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise AudioError("ffmpeg timeout")
    if proc.returncode != 0:
        raise AudioError(err.decode(errors="replace").strip()[:300] or "ffmpeg failed")
    return out


async def decode_file(path: Path) -> bytes:
    return await _ffmpeg(["-i", str(path), "-f", "s16le", "-ac", "1", "-ar", str(RATE), "pipe:1"])


async def decode_bytes(data: bytes) -> bytes:
    return await _ffmpeg(["-i", "pipe:0", "-f", "s16le", "-ac", "1", "-ar", str(RATE), "pipe:1"], data)


async def resample(pcm: bytes, rate: int) -> bytes:
    if rate == RATE:
        return pcm
    return await _ffmpeg(
        ["-f", "s16le", "-ar", str(rate), "-ac", "1", "-i", "pipe:0", "-f", "s16le", "-ac", "1", "-ar", str(RATE), "pipe:1"],
        pcm,
    )


def read_wav(path: Path) -> bytes:
    with wave.open(str(path), "rb") as w:
        if w.getframerate() != RATE or w.getnchannels() != 1 or w.getsampwidth() != 2:
            raise AudioError(f"{path.name}: expected 48 kHz mono 16-bit")
        return w.readframes(w.getnframes())


def write_wav(path: Path, pcm: bytes) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with wave.open(str(tmp), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)
    tmp.replace(path)


def volume_to_gain(volume: int) -> float:
    """0-100 naar amplitude; kwadratisch zodat de schuif ongeveer lineair klinkt."""
    v = max(0, min(100, volume)) / 100.0
    return v * v


def apply_volume(pcm: bytes, volume: int) -> bytes:
    gain = volume_to_gain(volume)
    if gain >= 0.999:
        return pcm
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) * gain
    return np.clip(samples, -32768, 32767).astype("<i2").tobytes()


def duration_ms(pcm: bytes) -> int:
    return int(len(pcm) / BYTES_PER_SEC * 1000)


@dataclass
class PlayItem:
    pcm: bytes
    label: str
    source: str = ""
    done: asyncio.Event = field(default_factory=asyncio.Event)


class Player:
    """Speelt items na elkaar af en streamt ze in realtime naar de connector,
    zodat stoppen direct werkt en de buffer in de plugin klein blijft."""

    def __init__(self, bridge: Bridge):
        self.bridge = bridge
        self.queue: asyncio.Queue[PlayItem] = asyncio.Queue()
        self.current: PlayItem | None = None
        self._skip = asyncio.Event()
        self._waiting: dict[str, int] = {}  # bron -> aantal items in de wachtrij
        self.finished: dict[str, float] = {}  # bron -> monotonic einde van het laatste item

    def enqueue(self, pcm: bytes, label: str, source: str = "") -> PlayItem:
        item = PlayItem(pcm, label, source)
        self.queue.put_nowait(item)
        self._waiting[source] = self._waiting.get(source, 0) + 1
        return item

    def _dequeued(self, item: PlayItem) -> None:
        self._waiting[item.source] = max(0, self._waiting.get(item.source, 0) - 1)

    def has_source(self, source: str) -> bool:
        """Speelt of wacht er iets van deze bron?"""
        return (self.current is not None and self.current.source == source) or self._waiting.get(source, 0) > 0

    async def drop(self, sources: set[str]) -> int:
        """Haalt items van deze bronnen uit de wachtrij en breekt het lopende item af als het daarvan is."""
        keep, dropped = [], 0
        while not self.queue.empty():
            item = self.queue.get_nowait()
            self._dequeued(item)
            if item.source in sources:
                item.done.set()
                dropped += 1
            else:
                keep.append(item)
        for item in keep:
            self.queue.put_nowait(item)
            self._waiting[item.source] = self._waiting.get(item.source, 0) + 1
        if self.current is not None and self.current.source in sources:
            dropped += 1
            self._skip.set()
            await self.bridge.clear_audio()
        return dropped

    async def stop(self, clear_queue: bool = True) -> None:
        if clear_queue:
            while not self.queue.empty():
                item = self.queue.get_nowait()
                self._dequeued(item)
                item.done.set()
        self._skip.set()
        await self.bridge.clear_audio()

    @property
    def busy(self) -> bool:
        return self.current is not None or not self.queue.empty()

    async def run(self) -> None:
        while True:
            item = await self.queue.get()
            self._dequeued(item)
            self.current = item
            self._skip.clear()
            try:
                await self._stream(item)
            except Exception:
                log.exception("playback of %s failed", item.label)
            finally:
                self.current = None
                if item.source:
                    self.finished[item.source] = time.monotonic()
                item.done.set()

    async def _stream(self, item: PlayItem) -> None:
        if not self.bridge.connected.is_set():
            log.info("not connected, skipping %s", item.label)
            return
        chunk = int(CHUNK_SEC * BYTES_PER_SEC)
        start = time.monotonic()
        sent_sec = 0.0
        for offset in range(0, len(item.pcm), chunk):
            if self._skip.is_set():
                return
            # Niet meer dan LEAD_SEC vooruit sturen.
            ahead = sent_sec - (time.monotonic() - start)
            if ahead > LEAD_SEC:
                try:
                    await asyncio.wait_for(self._skip.wait(), ahead - LEAD_SEC)
                    return
                except asyncio.TimeoutError:
                    pass
            part = item.pcm[offset:offset + chunk]
            if not await self.bridge.send_audio(part):
                return
            sent_sec += len(part) / BYTES_PER_SEC
        # Wachten tot het laatste stuk echt is afgespeeld (+ staart in de plugin).
        remaining = sent_sec - (time.monotonic() - start) + 0.25
        if remaining > 0:
            try:
                await asyncio.wait_for(self._skip.wait(), remaining)
            except asyncio.TimeoutError:
                pass

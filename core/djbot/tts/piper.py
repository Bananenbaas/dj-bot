"""Lokale TTS met Piper. Stemmen worden bij eerste gebruik gedownload (gepinde revisie)."""
import asyncio
import io
import json
import logging
import urllib.request
import wave
from pathlib import Path

from .. import audio

log = logging.getLogger("djbot.tts.piper")

# Gepinde revisie van huggingface.co/rhasspy/piper-voices
REVISION = "03b8afc6a42ab34599a268d00c874e0024f4345c"
BASE = f"https://huggingface.co/rhasspy/piper-voices/resolve/{REVISION}/"

VOICES: dict[str, tuple[str, str]] = {
    "nl_NL-pim-medium": ("nl/nl_NL/pim/medium", "Pim (NL, man)"),
    "nl_NL-ronnie-medium": ("nl/nl_NL/ronnie/medium", "Ronnie (NL, man)"),
    "nl_NL-alex-medium": ("nl/nl_NL/alex/medium", "Alex (NL)"),
    "nl_NL-mls-medium": ("nl/nl_NL/mls/medium", "MLS (NL)"),
    "nl_BE-rdh-medium": ("nl/nl_BE/rdh/medium", "RDH (Vlaams, man)"),
    "nl_BE-flemishguy-medium": ("nl/nl_BE/flemishguy/medium", "Flemish guy (Vlaams, man)"),
    "nl_BE-nathalie-medium": ("nl/nl_BE/nathalie/medium", "Nathalie (Vlaams, vrouw)"),
}
DEFAULT_VOICE = "nl_NL-pim-medium"


class PiperTTS:
    id = "piper"
    name = "Piper (lokaal, gratis)"

    def __init__(self, voice_dir: Path):
        self.voice_dir = voice_dir
        self.voice_dir.mkdir(parents=True, exist_ok=True)
        self._loaded: dict[str, object] = {}
        self._lock = asyncio.Lock()

    def voices(self) -> list[tuple[str, str]]:
        return [(k, v[1]) for k, v in VOICES.items()]

    def _download(self, name: str) -> Path:
        rel, _ = VOICES[name]
        model = self.voice_dir / f"{name}.onnx"
        conf = self.voice_dir / f"{name}.onnx.json"
        if model.exists() and conf.exists():
            return model
        for target, suffix in ((conf, ".onnx.json"), (model, ".onnx")):
            tmp = target.with_suffix(target.suffix + ".part")
            log.info("downloading piper voice file %s%s", name, suffix)
            with urllib.request.urlopen(f"{BASE}{rel}/{name}{suffix}", timeout=120) as resp, open(tmp, "wb") as f:
                while chunk := resp.read(1 << 20):
                    f.write(chunk)
            # Download valideren vóór activeren: niet leeg, config is geldige JSON.
            if tmp.stat().st_size < 1000 or (suffix == ".onnx.json" and "audio" not in json.loads(tmp.read_text())):
                tmp.unlink(missing_ok=True)
                raise RuntimeError(f"invalid download for {name}{suffix}")
            tmp.replace(target)
        return model

    def _load(self, name: str):
        from piper import PiperVoice

        if name not in self._loaded:
            self._loaded[name] = PiperVoice.load(str(self._download(name)))
        return self._loaded[name]

    def _synth_wav(self, text: str, name: str) -> tuple[bytes, int]:
        voice = self._load(name)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            voice.synthesize_wav(text, w)
        buf.seek(0)
        with wave.open(buf, "rb") as w:
            return w.readframes(w.getnframes()), w.getframerate()

    async def synth(self, text: str, voice: str) -> bytes:
        name = voice if voice in VOICES else DEFAULT_VOICE
        async with self._lock:
            pcm, rate = await asyncio.to_thread(self._synth_wav, text, name)
        return await audio.resample(pcm, rate)

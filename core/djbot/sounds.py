"""Geluiden toevoegen: type controleren op magic bytes, decoderen en opnieuw opslaan
als 48 kHz mono WAV. Afspelen raakt het originele bestand daarna nooit meer."""
import re
import uuid
from pathlib import Path

from . import audio
from .db import Database

MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_DURATION_MS = 10 * 60 * 1000
ID_RE = re.compile(r"^[0-9a-f-]{36}$")


class SoundError(Exception):
    pass


def sniff(data: bytes) -> str | None:
    if data[:3] == b"ID3" or (len(data) > 1 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0):
        return "mp3"
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "wav"
    if data[:4] == b"OggS":
        return "ogg"
    if data[:4] == b"fLaC":
        return "flac"
    if data[4:8] == b"ftyp":
        return "m4a"
    return None


async def add_sound(db: Database, sounds_dir: Path, data: bytes, title: str, sound_id: str | None = None) -> str:
    if not data:
        raise SoundError("leeg bestand")
    if len(data) > MAX_UPLOAD_BYTES:
        raise SoundError("bestand is groter dan 25 MB")
    if sniff(data) is None:
        raise SoundError("geen ondersteund audioformaat (mp3, wav, ogg, flac, m4a)")
    sound_id = sound_id or str(uuid.uuid4())
    if not ID_RE.match(sound_id):
        raise SoundError("ongeldig id")
    try:
        pcm = await audio.decode_bytes(data)
    except audio.AudioError as exc:
        raise SoundError(f"kan audio niet lezen: {exc}") from exc
    dur = audio.duration_ms(pcm)
    if dur == 0:
        raise SoundError("geen audio gevonden")
    if dur > MAX_DURATION_MS:
        raise SoundError("geluid is langer dan 10 minuten")
    filename = f"{sound_id}.wav"
    audio.write_wav(sounds_dir / filename, pcm)
    title = " ".join(title.split())[:120] or "Naamloos"
    db.add_sound(sound_id, title, filename, len(pcm), dur)
    return sound_id


def delete_sound(db: Database, sounds_dir: Path, sound_id: str) -> None:
    row = db.get_sound(sound_id)
    if not row:
        return
    (sounds_dir / row["filename"]).unlink(missing_ok=True)
    db.delete_sound(sound_id)

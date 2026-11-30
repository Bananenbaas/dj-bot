"""Lokale spraakherkenning (Vosk) voor het wake word. Er gaat niets naar internet:
pas na het wake word wordt audio naar het taalmodel gestuurd."""
import hashlib
import json
import logging
import shutil
import threading
import urllib.request
import zipfile
from pathlib import Path

log = logging.getLogger("djbot.ai.stt")

MODEL_NAME = "vosk-model-small-nl-0.22"
MODEL_URL = f"https://alphacephei.com/vosk/models/{MODEL_NAME}.zip"
MODEL_SHA256 = "039811c3b829de64e4f123a9f684a53784005b212a346ac0b899dc7efce2ed0a"
RATE = 16000


class LocalSTT:
    def __init__(self, models_dir: Path):
        self.models_dir = models_dir
        self._model = None
        self._lock = threading.Lock()
        self.error: str | None = None

    @property
    def ready(self) -> bool:
        return self._model is not None

    def _download(self) -> Path:
        target = self.models_dir / MODEL_NAME
        if (target / "conf" / "model.conf").exists():
            return target
        self.models_dir.mkdir(parents=True, exist_ok=True)
        tmp_zip = self.models_dir / f"{MODEL_NAME}.zip.part"
        log.info("downloading %s", MODEL_URL)
        sha = hashlib.sha256()
        with urllib.request.urlopen(MODEL_URL, timeout=120) as resp, open(tmp_zip, "wb") as f:
            while chunk := resp.read(1 << 20):
                sha.update(chunk)
                f.write(chunk)
        if sha.hexdigest() != MODEL_SHA256:
            tmp_zip.unlink(missing_ok=True)
            raise RuntimeError("vosk model checksum mismatch")
        # Uitpakken naar een tijdelijke map en atomisch hernoemen.
        tmp_dir = self.models_dir / f".{MODEL_NAME}.tmp"
        shutil.rmtree(tmp_dir, ignore_errors=True)
        with zipfile.ZipFile(tmp_zip) as z:
            for name in z.namelist():
                if name.startswith("/") or ".." in Path(name).parts:
                    raise RuntimeError("unsafe path in model zip")
            z.extractall(tmp_dir)
        (tmp_dir / MODEL_NAME).replace(target)
        shutil.rmtree(tmp_dir, ignore_errors=True)
        tmp_zip.unlink(missing_ok=True)
        return target

    def load(self) -> None:
        """Blokkerend; aanroepen vanuit een thread."""
        with self._lock:
            if self._model is not None:
                return
            try:
                from vosk import Model, SetLogLevel

                SetLogLevel(-1)
                self._model = Model(str(self._download()))
                self.error = None
                log.info("vosk model loaded")
            except Exception as exc:
                self.error = str(exc)
                log.exception("vosk model unavailable")

    def transcribe(self, pcm16k: bytes) -> list[dict]:
        """Blokkerend. Geeft woorden met begin/eind (s) en zekerheid."""
        if self._model is None:
            return []
        from vosk import KaldiRecognizer

        rec = KaldiRecognizer(self._model, RATE)
        rec.SetWords(True)
        rec.AcceptWaveform(pcm16k)
        return json.loads(rec.FinalResult()).get("result", [])

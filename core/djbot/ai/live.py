"""Gespreksmodus via de Gemini Live API: na "Hé Johan" een doorlopend spraakgesprek met
één spreker. Alleen de audio van die spreker gaat naar Google."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from typing import TYPE_CHECKING, Callable

import numpy as np
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from .. import audio
from .listener import to_16k

if TYPE_CHECKING:
    from ..runtime import Bot, Client

log = logging.getLogger("djbot.ai.live")

WS_URL = ("wss://generativelanguage.googleapis.com/ws/"
          "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent?key={key}")
IN_CHUNK_48K = 4800 * 2  # 100 ms op 48 kHz, in bytes
# TeamSpeak stuurt niets als iemand zwijgt, maar Gemini herkent het einde van een beurt aan
# stilte in de audio (audioStreamEnd alleen is niet genoeg): na elke beurt 1 s stilte sturen.
SILENCE_16K = b"\0" * 3200
END_SILENCE_CHUNKS = 10
MAX_SESSION_S = 300

VOICES = ["Orus", "Charon", "Fenrir", "Puck", "Algenib", "Iapetus", "Kore", "Aoede", "Leda", "Zephyr"]

REMEMBER_TOOL = {
    "functionDeclarations": [{
        "name": "onthoud",
        "description": "Sla een kort feit op over een persoon in het kanaal. Alleen gebruiken als iemand "
                       "expliciet vraagt iets te onthouden.",
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "wie": {"type": "STRING", "description": "Id van de persoon, bijv. P1."},
                "feit": {"type": "STRING", "description": "Kort feit in de derde persoon."},
            },
            "required": ["wie", "feit"],
        },
    }]
}

# Laagdoorlaat voor 24 → 48 kHz (verdubbelen + filter op 11 kHz).
_TAPS = 31
_n = np.arange(_TAPS) - (_TAPS - 1) / 2
_UP_FIR = np.sinc(2 * 11000 / 48000 * _n) * np.hamming(_TAPS)
_UP_FIR = (_UP_FIR / _UP_FIR.sum() * 2).astype(np.float32)


def to_48k(pcm24: bytes) -> bytes:
    x = np.frombuffer(pcm24, dtype="<i2").astype(np.float32)
    up = np.zeros(len(x) * 2, dtype=np.float32)
    up[::2] = x
    y = np.convolve(up, _UP_FIR, mode="same")
    return np.clip(y, -32768, 32767).astype("<i2").tobytes()


class LiveSession:
    def __init__(self, bot: "Bot", client: "Client", key: str, model: str, voice: str, system: str,
                 ids: dict[str, str], idle_s: int, memory: bool, on_end: Callable[["LiveSession"], None]):
        self.bot = bot
        self.client = client
        self.key = key
        self.model = model
        self.voice = voice
        self.system = system
        self.ids = ids
        self.idle_s = idle_s
        self.memory = memory
        self.on_end = on_end
        self._ws = None
        self._out: asyncio.Queue[str] = asyncio.Queue()
        self._buf = b""
        self._last_activity = time.monotonic()
        self._last_feed = 0.0
        self._pending = False  # spraak ontvangen sinds de laatste afgesloten beurt
        self._started = time.monotonic()
        self._heard = ""
        self._said = ""
        self._closed = asyncio.Event()
        self._task: asyncio.Task | None = None
        self.turns = 0

    @property
    def clid(self) -> int:
        return self.client.clid

    @property
    def active(self) -> bool:
        return not self._closed.is_set()

    def start(self, first_pcm16: bytes) -> None:
        self._task = asyncio.create_task(self._run(first_pcm16))

    # --- invoer (aangeroepen vanuit de bridge-leeslus; moet snel zijn) ---

    def feed(self, pcm48: bytes) -> None:
        if not self.active:
            return
        self._last_activity = self._last_feed = time.monotonic()
        self._pending = True
        self._buf += pcm48
        while len(self._buf) >= IN_CHUNK_48K:
            chunk, self._buf = self._buf[:IN_CHUNK_48K], self._buf[IN_CHUNK_48K:]
            self._send_audio(to_16k(chunk))

    def end_of_speech(self) -> None:
        """Spreker is gestopt met praten: rest versturen en het einde van de beurt melden."""
        if not self.active or not self._pending:
            return
        self._pending = False
        if self._buf:
            self._send_audio(to_16k(self._buf))
            self._buf = b""
        for _ in range(END_SILENCE_CHUNKS):
            self._send_audio(SILENCE_16K)

    def _send_audio(self, pcm16: bytes) -> None:
        self._send({"realtimeInput": {"audio": {"data": base64.b64encode(pcm16).decode(),
                                                "mimeType": "audio/pcm;rate=16000"}}})

    def _send(self, msg: dict) -> None:
        # Via één wachtrij en één zender, zodat audioblokjes in volgorde aankomen.
        if self.active:
            self._out.put_nowait(json.dumps(msg))

    async def _sender(self, ws) -> None:
        while True:
            data = await self._out.get()
            try:
                await ws.send(data)
            except WebSocketException:
                return

    async def close(self, reason: str) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        if self._ws is not None:
            try:
                await self._ws.close()
            except WebSocketException:
                pass
        self._flush_log()
        self.bot.db.log("info", "ai", f"gesprek met {self.client.nick} gesloten ({reason}, {self.turns} beurten)")
        self.on_end(self)

    # --- verbinding ---

    async def _run(self, first_pcm16: bytes) -> None:
        reason = "fout"
        try:
            async with connect(WS_URL.format(key=self.key), max_size=None, open_timeout=10) as ws:
                setup: dict = {
                    "model": f"models/{self.model}",
                    "generationConfig": {
                        "responseModalities": ["AUDIO"],
                        "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": self.voice}}},
                    },
                    "systemInstruction": {"parts": [{"text": self.system}]},
                    "inputAudioTranscription": {},
                    "outputAudioTranscription": {},
                }
                if self.memory:
                    setup["tools"] = [REMEMBER_TOOL]
                await ws.send(json.dumps({"setup": setup}))
                first = json.loads(await asyncio.wait_for(ws.recv(), 10))
                if "setupComplete" not in first:
                    raise RuntimeError(f"setup geweigerd: {str(first)[:200]}")
                self._ws = ws
                self.bot.db.log("info", "ai", f"gesprek met {self.client.nick} gestart ({self.model}, {self.voice})")
                # De zin met het wake word als eerste beurt.
                for i in range(0, len(first_pcm16), 3200):
                    await ws.send(json.dumps({"realtimeInput": {"audio": {
                        "data": base64.b64encode(first_pcm16[i:i + 3200]).decode(), "mimeType": "audio/pcm;rate=16000"}}}))
                for _ in range(END_SILENCE_CHUNKS):
                    await ws.send(json.dumps({"realtimeInput": {"audio": {
                        "data": base64.b64encode(SILENCE_16K).decode(), "mimeType": "audio/pcm;rate=16000"}}}))
                watchdog = asyncio.create_task(self._watchdog())
                sender = asyncio.create_task(self._sender(ws))
                try:
                    reason = await self._receive(ws)
                finally:
                    watchdog.cancel()
                    sender.cancel()
        except (OSError, WebSocketException, asyncio.TimeoutError, RuntimeError, json.JSONDecodeError) as exc:
            log.warning("live session failed: %s", exc)
            self.bot.db.log("error", "ai", f"gesprek mislukt: {exc}")
            self.bot.assistant.last_error = (time.time(), f"Live: {exc}")
            reason = "fout"
        finally:
            self._ws = None
            await self.close(reason)

    async def _watchdog(self) -> None:
        while self.active:
            await asyncio.sleep(0.25)
            now = time.monotonic()
            if self._pending and now - self._last_feed > 0.8:
                self.end_of_speech()  # vangnet als er geen talk-event komt
            if now - self._last_activity > self.idle_s:
                await self._ws_close("stilte")
                return
            if now - self._started > MAX_SESSION_S:
                await self._ws_close("maximale duur")
                return

    async def _ws_close(self, reason: str) -> None:
        self._close_reason = reason
        if self._ws is not None:
            await self._ws.close()

    async def _receive(self, ws) -> str:
        vol = self.bot.setting("tts_volume")
        try:
            async for raw in ws:
                msg = json.loads(raw)
                if "toolCall" in msg:
                    await self._tool_call(ws, msg["toolCall"])
                    continue
                if "goAway" in msg:
                    return "Google sloot de sessie"
                sc = msg.get("serverContent")
                if not sc:
                    continue
                if sc.get("interrupted"):
                    await self.bot.bridge.clear_audio()
                for part in (sc.get("modelTurn") or {}).get("parts", []):
                    data = (part.get("inlineData") or {}).get("data")
                    if data:
                        self._last_activity = time.monotonic()
                        pcm = audio.apply_volume(to_48k(base64.b64decode(data)), vol)
                        await self.bot.bridge.send_audio(pcm)
                self._heard += (sc.get("inputTranscription") or {}).get("text", "")
                self._said += (sc.get("outputTranscription") or {}).get("text", "")
                if sc.get("turnComplete"):
                    self.turns += 1
                    self._last_activity = time.monotonic()
                    self._flush_log()
        except WebSocketException:
            pass
        return getattr(self, "_close_reason", "verbinding gesloten")

    async def _tool_call(self, ws, call: dict) -> None:
        responses = []
        for fc in call.get("functionCalls", []):
            args = fc.get("args") or {}
            uid = self.ids.get(str(args.get("wie", "")).strip())
            fact = " ".join(str(args.get("feit", "")).split())[:200]
            ok = bool(self.memory and uid and fact and not uid.startswith("__"))
            if ok:
                self.bot.db.add_memory(uid, fact, "ai")
                self.bot.db.log("info", "ai", f"onthouden over {args.get('wie')}: {fact}")
            responses.append({"id": fc.get("id"), "name": fc.get("name"),
                              "response": {"result": "opgeslagen" if ok else "niet opgeslagen"}})
        await ws.send(json.dumps({"toolResponse": {"functionResponses": responses}}))

    def _flush_log(self) -> None:
        heard, said = " ".join(self._heard.split()), " ".join(self._said.split())
        if heard or said:
            self.bot.db.log("info", "ai", f"{self.client.nick}: {heard[:200]} → {said[:300]} (gesprek)")
        self._heard = self._said = ""

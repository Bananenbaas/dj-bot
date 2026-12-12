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
from . import gemini
from .listener import is_stop, normalize, to_16k

if TYPE_CHECKING:
    from ..runtime import Bot, Client

log = logging.getLogger("djbot.ai.live")

WS_URL = ("wss://generativelanguage.googleapis.com/ws/"
          "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent?key={key}")
IN_CHUNK_48K = 4800 * 2  # 100 ms op 48 kHz, in bytes
# TeamSpeak stuurt niets als iemand zwijgt, maar Gemini herkent het einde van een beurt aan
# stilte in de audio. Daarom vullen we gaten met stilte, zoals een echte microfoon; Gemini
# beslist zelf na hoeveel stilte de beurt voorbij is (pause_ms).
SILENCE_16K = b"\0" * 3200  # 100 ms op 16 kHz
SILENCE_AFTER_S = 0.2  # zo lang geen spraak, dan stilte aanvullen
AWAIT_MAX_S = 10.0  # zo lang na de spreker wachten op een antwoord van Gemini, daarna telt de stilte toch
BARGE_IN_S = 0.3  # zo lang doorpraten terwijl Johan spreekt, dan stopt hij (geen kuchje)
MAX_SESSION_S = 300
# Na een stopzin in de transcriptie wachten op het einde van de beurt (Gemini begint te antwoorden), met als vangnet
# de pauze + STOP_SETTLE_S: komen er nog woorden ("genoeg ... vertel eens over X"), dan was het geen stop.
STOP_SETTLE_S = 0.6

VOICES = gemini.VOICES

STOP_DECL = {
    "name": "stop",
    "description": "Beëindig het gesprek meteen als de spreker wil dat je stopt, stil bent of je mond houdt, "
                   "of het gesprek niet meer wil (bijv. 'hou je mond', 'laat maar', 'stop maar'). Zeg daarna niets meer. "
                   "Niet gebruiken als iemand iets anders wil stoppen, zoals een timer of peiling.",
}

REMEMBER_DECL = {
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
                 ids: dict[str, str], idle_s: int, memory: bool, on_end: Callable[["LiveSession"], None],
                 pause_ms: int = 800, tools: list[dict] | None = None):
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
        self.pause_ms = pause_ms
        self.tools = tools or []  # functies van scripts (timer, teams, weer, ...)
        self._ws = None
        self._out: asyncio.Queue[str] = asyncio.Queue()
        self._buf = b""
        self._last_activity = time.monotonic()
        self._last_feed = 0.0
        self._burst_start = 0.0  # begin van de huidige spraakstoot van de spreker
        self._playing_until = 0.0  # tot wanneer Johans antwoord nog in de uitvoerbuffer zit
        self._generating = False  # Gemini stuurt audio van een beurt die nog niet klaar is
        self._awaiting = True  # de spreker zei iets en Johan heeft nog niet geantwoord (de eerste vraag ook)
        self._discard = False  # rest van een onderbroken beurt weggooien
        self._tasks: set[asyncio.Task] = set()
        self._started = time.monotonic()
        self._heard = ""
        self._said = ""
        self._turn_heard = ""  # wat de spreker in de lopende beurt zei (voor stopzinnen)
        self._stop_timer: asyncio.Task | None = None
        self._stopping = False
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
        now = time.monotonic()
        if now - self._last_feed > SILENCE_AFTER_S:
            self._burst_start = now
        self._last_activity = self._last_feed = now
        self._awaiting = True
        if now - self._burst_start >= BARGE_IN_S and now < self._playing_until:
            self._barge_in()
        self._buf += pcm48
        while len(self._buf) >= IN_CHUNK_48K:
            chunk, self._buf = self._buf[:IN_CHUNK_48K], self._buf[IN_CHUNK_48K:]
            self._send_audio(to_16k(chunk))

    def end_of_speech(self) -> None:
        """Spreker is gestopt met praten: de rest versturen. Het einde van de beurt bepaalt
        Gemini aan de stilte die de pacer daarna aanvult."""
        if self.active and self._buf:
            self._send_audio(to_16k(self._buf))
            self._buf = b""

    def _barge_in(self) -> None:
        """De spreker praat door Johan heen: meteen stil, ook als Gemini al klaar was met
        genereren en zelf dus geen 'interrupted' meer stuurt."""
        self._playing_until = 0.0
        if self._generating:
            self._discard = True
        task = asyncio.create_task(self.bot.bridge.clear_audio())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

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
        if self._stop_timer is not None:
            self._stop_timer.cancel()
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
            try:
                reason = await self._session(first_pcm16)
            except (OSError, WebSocketException, asyncio.TimeoutError) as exc:
                # Verbinden mislukt soms kortstondig (bijv. een TLS-fout bij Google): nog één keer.
                if self._ws is not None or not self.active:
                    raise
                log.info("live connect failed, retrying: %s", exc)
                await asyncio.sleep(1)
                reason = await self._session(first_pcm16)
        except (OSError, WebSocketException, asyncio.TimeoutError, RuntimeError, json.JSONDecodeError) as exc:
            log.warning("live session failed: %s", exc)
            self.bot.db.log("error", "ai", f"gesprek mislukt: {exc}")
            self.bot.assistant.last_error = (time.time(), f"Live: {exc}")
            reason = "fout"
        finally:
            self._ws = None
            await self.close(reason)

    async def _session(self, first_pcm16: bytes) -> str:
        async with connect(WS_URL.format(key=self.key), max_size=None, open_timeout=10) as ws:
            setup: dict = {
                "model": f"models/{self.model}",
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                    "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": self.voice}}},
                },
                "systemInstruction": {"parts": [{"text": self.system}]},
                "realtimeInputConfig": {"automaticActivityDetection": {
                    "silenceDurationMs": self.pause_ms,
                    "prefixPaddingMs": 100,
                }},
                "inputAudioTranscription": {},
                "outputAudioTranscription": {},
            }
            decls = [STOP_DECL] + ([REMEMBER_DECL] if self.memory else []) + self.tools
            setup["tools"] = [{"functionDeclarations": decls}]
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
            watchdog = asyncio.create_task(self._watchdog())
            sender = asyncio.create_task(self._sender(ws))
            pacer = asyncio.create_task(self._pacer())
            try:
                return await self._receive(ws)
            finally:
                watchdog.cancel()
                sender.cancel()
                pacer.cancel()

    async def _pacer(self) -> None:
        """Stilte in realtime aanvullen zolang de spreker zwijgt."""
        next_tick = time.monotonic()
        while self.active:
            next_tick += 0.1
            await asyncio.sleep(max(0.0, next_tick - time.monotonic()))
            if time.monotonic() - self._last_feed > SILENCE_AFTER_S:
                self.end_of_speech()  # vangnet als er geen talk-event kwam
                self._send_audio(SILENCE_16K)

    async def _watchdog(self) -> None:
        while self.active:
            await asyncio.sleep(0.25)
            now = time.monotonic()
            # De stilte telt alleen als niemand aan de beurt is: niet terwijl de spreker praat, Johan nadenkt
            # (tot AWAIT_MAX_S) of Johan nog praat (Gemini levert sneller dan realtime).
            thinking = self._awaiting and now - max(self._last_activity, self._last_feed) < AWAIT_MAX_S
            if not thinking and now - max(self._last_activity, self._playing_until) > self.idle_s:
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
                    self._playing_until = 0.0
                    await self.bot.bridge.clear_audio()
                for part in (sc.get("modelTurn") or {}).get("parts", []):
                    data = (part.get("inlineData") or {}).get("data")
                    if data:
                        self._generating = True
                        if self._stop_timer is not None:
                            # Gemini antwoordt: de beurt is klaar en het was een stopzin.
                            self._stop_timer.cancel()
                            self._stop_timer = None
                            self._request_stop("stopzin")
                        if self._discard or not self.active or self._stopping:
                            continue
                        now = time.monotonic()
                        self._last_activity = now
                        pcm = audio.apply_volume(to_48k(base64.b64decode(data)), vol)
                        self._playing_until = max(now, self._playing_until) + len(pcm) / 2 / audio.RATE
                        await self.bot.bridge.send_audio(pcm)
                heard = (sc.get("inputTranscription") or {}).get("text", "")
                if heard:
                    self._heard += heard
                    self._turn_heard += heard
                    self._check_stop()
                self._said += (sc.get("outputTranscription") or {}).get("text", "")
                if sc.get("turnComplete") and self._generating and not self._discard:
                    # Johan heeft geantwoord. Niet bij een beurt zonder audio (na een functie) of een afgebroken beurt.
                    self._awaiting = False
                if sc.get("interrupted") or sc.get("turnComplete"):
                    self._generating = self._discard = False
                    self._turn_heard = ""
                if sc.get("turnComplete"):
                    self.turns += 1
                    self._last_activity = time.monotonic()
                    self._flush_log()
        except WebSocketException:
            pass
        return getattr(self, "_close_reason", "verbinding gesloten")

    def _check_stop(self) -> None:
        """Lokaal vangnet naast de functie 'stop': staat er in wat Google hoorde een stopzin, dan stoppen zodra
        Gemini antwoordt, of na de pauze + STOP_SETTLE_S (tenzij er nog meer woorden volgen)."""
        if self._stop_timer is not None:
            self._stop_timer.cancel()
            self._stop_timer = None
        tokens = [normalize(w) for w in self._turn_heard.split()]
        if is_stop(tokens, self.bot.assistant.listener.wake_words):
            self._stop_timer = asyncio.create_task(self._stop_after())

    async def _stop_after(self) -> None:
        await asyncio.sleep(self.pause_ms / 1000 + STOP_SETTLE_S)
        self._stop_timer = None
        self._request_stop("stopzin")

    def _request_stop(self, how: str) -> None:
        # Als losse taak: stop() sluit deze sessie, ook de lus die dit aanroept. Eén keer (stopzin én functie).
        if self.active and not self._stopping:
            self._stopping = True
            task = asyncio.create_task(self.bot.assistant.stop(self.client, how))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _tool_call(self, ws, call: dict) -> None:
        responses = []
        if any(fc.get("name") == "stop" for fc in call.get("functionCalls", [])):
            self._request_stop("gesprek, volgens Gemini")
            return
        for fc in call.get("functionCalls", []):
            args = fc.get("args") or {}
            if fc.get("name") != "onthoud":
                self._last_activity = time.monotonic()
                result = await self.bot.assistant.run_tool(str(fc.get("name")), args, self.client)
                self._last_activity = time.monotonic()  # opzoeken kan langer duren dan de stiltetijd
                responses.append({"id": fc.get("id"), "name": fc.get("name"), "response": {"result": result}})
                continue
            uid = self.ids.get(str(args.get("wie", "")).strip())
            fact = " ".join(str(args.get("feit", "")).split())[:200]
            ok = bool(self.memory and uid and fact and not uid.startswith("__")) and self.bot.db.add_memory(uid, fact, "ai")
            if ok:
                self.bot.db.log("info", "ai", f"onthouden over {args.get('wie')}: {fact}")
            responses.append({"id": fc.get("id"), "name": fc.get("name"),
                              "response": {"result": "opgeslagen" if ok else "niet opgeslagen"}})
        await ws.send(json.dumps({"toolResponse": {"functionResponses": responses}}))

    def _flush_log(self) -> None:
        heard, said = " ".join(self._heard.split()), " ".join(self._said.split())
        if heard or said:
            self.bot.db.log("info", "ai", f"{self.client.nick}: {heard[:200]} → {said[:300]} (gesprek)")
        self._heard = self._said = ""

"""Client voor de TCP-bridge van de connector (zie CLAUDE.md voor het protocol)."""
import asyncio
import json
import logging
import struct
from typing import Awaitable, Callable

F_AUTH, F_EVENT, F_VOICE, F_COMMAND, F_AUDIO_OUT, F_AUDIO_CLEAR = 0x00, 0x01, 0x02, 0x10, 0x11, 0x12

log = logging.getLogger("djbot.bridge")

EventHandler = Callable[[dict], Awaitable[None]]
VoiceHandler = Callable[[int, bytes], Awaitable[None]]


class Bridge:
    def __init__(self, host: str, port: int, token: str, on_event: EventHandler, on_voice: VoiceHandler | None = None):
        self.host = host
        self.port = port
        self.token = token
        self.on_event = on_event
        self.on_voice = on_voice
        self._writer: asyncio.StreamWriter | None = None
        self._write_lock = asyncio.Lock()
        self.connected = asyncio.Event()

    async def run(self) -> None:
        if len(self.token) < 16:
            log.error("DJBOT_BRIDGE_TOKEN missing or too short; bridge disabled")
            return
        backoff = 1.0
        while True:
            try:
                reader, writer = await asyncio.open_connection(self.host, self.port)
                self._writer = writer
                await self._send(F_AUTH, self.token.encode())
                self.connected.set()
                log.info("connected to connector %s:%d", self.host, self.port)
                backoff = 1.0
                await self._read_loop(reader)
            except (OSError, asyncio.IncompleteReadError, ConnectionError) as exc:
                log.warning("bridge connection lost: %s", exc)
            finally:
                self.connected.clear()
                if self._writer:
                    self._writer.close()
                    self._writer = None
                await self.on_event({"ev": "bridge_down"})
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        while True:
            header = await reader.readexactly(5)
            ftype, length = struct.unpack(">BI", header)
            payload = await reader.readexactly(length) if length else b""
            if ftype == F_EVENT:
                try:
                    event = json.loads(payload.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    log.warning("invalid event json from connector")
                    continue
                try:
                    await self.on_event(event)
                except Exception:
                    log.exception("event handler failed for %s", event.get("ev"))
            elif ftype == F_VOICE and self.on_voice and length > 2:
                clid = payload[0] | (payload[1] << 8)
                await self.on_voice(clid, payload[2:])

    async def _send(self, ftype: int, payload: bytes) -> bool:
        writer = self._writer
        if writer is None:
            return False
        async with self._write_lock:
            try:
                writer.write(struct.pack(">BI", ftype, len(payload)) + payload)
                await writer.drain()
                return True
            except (OSError, ConnectionError):
                return False

    async def command(self, *fields: str | int) -> bool:
        # Tab en newline scheiden velden in het protocol; in waarden vervangen door een spatie.
        clean = [str(f).replace("\t", " ").replace("\r", " ").replace("\n", " ") for f in fields]
        return await self._send(F_COMMAND, "\t".join(clean).encode("utf-8"))

    async def send_audio(self, pcm: bytes) -> bool:
        return await self._send(F_AUDIO_OUT, pcm)

    async def clear_audio(self) -> bool:
        return await self._send(F_AUDIO_CLEAR, b"")

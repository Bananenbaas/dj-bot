"""De bot: houdt de TeamSpeak-status bij, voert scripts uit en stuurt audio aan."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field

from . import audio
from .ai.assistant import Assistant
from .bridge import Bridge
from .config import Config
from .db import Database
from .scripts import REGISTRY, Script
from .scripts.builtin import BBCODE_RE
from .tts import TTS
from .tts.piper import DEFAULT_VOICE

log = logging.getLogger("djbot.runtime")

TEXT_PRIVATE = 1  # TextMessageTarget_CLIENT

DEFAULT_SETTINGS = {
    "tts_provider": "piper",
    "tts_voice": DEFAULT_VOICE,
    "tts_lang": "nl",
    "tts_volume": 60,
    "sound_volume": 50,
    "nickname": "",
    "home_channel": None,
    "home_password": "",
    "home_mode": "when_alone",
}

HOME_MODES = [
    ("always", "Altijd direct terug als de bot verplaatst wordt"),
    ("when_alone", "Terug zodra de bot alleen in een ander kanaal zit"),
    ("never", "Niet automatisch terug (alleen bij het verbinden)"),
]


@dataclass
class Client:
    clid: int
    uid: str
    nick: str
    channel: int
    away: bool = False


@dataclass
class State:
    bridge_up: bool = False
    connected: bool = False
    me: int = 0
    channel: int = 0
    clients: dict[int, Client] = field(default_factory=dict)
    channels: dict[int, str] = field(default_factory=dict)


class Bot:
    def __init__(self, cfg: Config, db: Database):
        self.cfg = cfg
        self.db = db
        self.state = State()
        self.bridge = Bridge(cfg.bridge_host, cfg.bridge_port, cfg.bridge_token, self._on_event, self._on_voice)
        self.player = audio.Player(self.bridge)
        self.tts = TTS(cfg.data_dir)
        self.sounds_dir = cfg.data_dir / "sounds"
        self.sounds_dir.mkdir(parents=True, exist_ok=True)
        self.scripts: dict[str, Script] = {}
        self.assistant = Assistant(self)
        self._tasks: list[asyncio.Task] = []
        self._handlers: set[asyncio.Task] = set()
        self._moved_by_me: dict[int, float] = {}  # clid -> tijdstip waarop Johan die client verplaatste

    # --- instellingen ---

    def setting(self, key: str):
        return self.db.get_setting(key, DEFAULT_SETTINGS.get(key))

    # --- levenscyclus ---

    def _migrate(self) -> None:
        """Het oude script 'Vast kanaal' is een kerninstelling geworden (idempotent)."""
        rows = self.db.query("SELECT enabled, settings FROM scripts WHERE id = 'sticky'")
        if not rows:
            return
        old = json.loads(rows[0]["settings"])
        if rows[0]["enabled"] and old.get("channel") and self.db.get_setting("home_channel") is None:
            self.db.set_setting("home_channel", old["channel"])
            self.db.set_setting("home_password", old.get("password") or "")
            self.db.set_setting("home_mode", old.get("mode") or "when_alone")
        self.db.execute("DELETE FROM scripts WHERE id = 'sticky'")

    async def start(self) -> None:
        self._migrate()
        self._tasks = [
            asyncio.create_task(self.bridge.run()),
            asyncio.create_task(self.player.run()),
            asyncio.create_task(self._maintenance()),
            # Kan het spraakmodel downloaden; niet op wachten bij het opstarten.
            asyncio.create_task(self.assistant.start()),
        ]
        for script_id in REGISTRY:
            enabled, _ = self.db.get_script(script_id)
            if enabled:
                await self.start_script(script_id)

    async def stop(self) -> None:
        for script_id in list(self.scripts):
            await self.stop_script(script_id)
        for task in self._tasks:
            task.cancel()

    async def _maintenance(self) -> None:
        while True:
            await asyncio.sleep(3600)
            self.db.cleanup_log()

    async def start_script(self, script_id: str) -> None:
        await self.stop_script(script_id)
        _, settings = self.db.get_script(script_id)
        script = REGISTRY[script_id](self, settings)
        self.scripts[script_id] = script
        try:
            await script.start()
        except Exception as exc:
            log.exception("script %s failed to start", script_id)
            self.db.log("error", script_id, f"starten mislukt: {exc!r}")

    async def stop_script(self, script_id: str) -> None:
        script = self.scripts.pop(script_id, None)
        if script:
            await script.stop()

    async def reload_script(self, script_id: str) -> None:
        enabled, _ = self.db.get_script(script_id)
        if enabled:
            await self.start_script(script_id)
        else:
            await self.stop_script(script_id)

    # --- events van de connector ---

    def _dispatch(self, method: str, *args) -> None:
        """Script-handlers als losse taak: een trage handler (bv. TTS via internet)
        mag de leeslus van de bridge niet blokkeren. De status is dan al bijgewerkt."""
        task = asyncio.create_task(self._run_handlers(method, *args))
        self._handlers.add(task)
        task.add_done_callback(self._handlers.discard)

    async def _run_handlers(self, method: str, *args) -> None:
        for script in list(self.scripts.values()):
            try:
                await getattr(script, method)(*args)
            except Exception as exc:
                log.exception("script %s.%s failed", script.id, method)
                self.db.log("error", script.id, f"{method} mislukt: {exc!r}")

    async def _on_event(self, ev: dict) -> None:
        kind = ev.get("ev")
        if kind == "bridge_down":
            self.state = State()
            return
        self.state.bridge_up = True
        if kind == "ready":
            first = not self.state.connected
            self.state.connected = True
            self.state.me = int(ev.get("clid", 0))
            self.state.channel = int(ev.get("channel", 0))
            await self.bridge.command("channels")
            await self.bridge.command("clients")
            # Zonder abonnement ziet Johan alleen zijn eigen kanaal (AFK, welkom en volgen elders werken dan niet).
            await self.bridge.command("subscribe")
            nick = self.setting("nickname")
            if nick:
                await self.bridge.command("nick", nick)
            await self.go_home()
            if first:
                self.db.log("info", "bot", "verbonden met TeamSpeak")
                self._dispatch("on_ready")
        elif kind == "status" and ev.get("status") == 0:
            self.state.connected = False
            self.state.clients.clear()
            self.db.log("warning", "bot", "verbinding met TeamSpeak verbroken")
        elif kind == "clients":
            self.state.clients = {
                int(c["clid"]): Client(int(c["clid"]), c.get("uid", ""), c.get("nick", ""), int(c.get("channel", 0)),
                                       bool(c.get("away", 0)))
                for c in ev.get("list", [])
            }
            for c in self.state.clients.values():
                if c.clid != self.state.me:
                    self.db.seen_person(c.uid, c.nick)
        elif kind == "channels":
            self.state.channels = {int(c["id"]): c.get("name", "") for c in ev.get("list", [])}
        elif kind == "move":
            await self._on_move(ev)
        elif kind == "visible":
            # In of uit beeld (Johan wisselde van kanaal of abonnement): stil bijwerken, geen join/vertrek.
            info = ev.get("client") or {}
            clid, to_ch = int(info.get("clid", 0)), int(ev.get("to", 0))
            if to_ch == 0:
                self.state.clients.pop(clid, None)
            elif clid:
                self.state.clients[clid] = Client(clid, info.get("uid", ""), info.get("nick", ""), to_ch,
                                                  bool(info.get("away", 0)))
        elif kind == "update":
            info = ev.get("client") or {}
            cached = self.state.clients.get(int(info.get("clid", 0)))
            if cached is None and int(info.get("clid", 0)) != self.state.me:
                # Onbekende client: de lijst liep achter; opnieuw ophalen in plaats van stil negeren.
                await self.bridge.command("clients")
            if cached is not None:
                was_away, cached.away = cached.away, bool(info.get("away", 0))
                cached.nick = info.get("nick") or cached.nick
                if was_away != cached.away and cached.clid != self.state.me:
                    self.db.log("info", "ts", f"{cached.nick} is {'AFK' if cached.away else 'terug'}")
                    self._dispatch("on_away", cached, cached.away)
        elif kind == "server_error":
            msg = f"{ev.get('msg', '')} {ev.get('extra', '')}".strip()
            level = "error"
            if ev.get("action") == "move":
                target = self.state.clients.get(int(ev.get("target", 0)))
                who = target.nick if target else "iemand"
                msg = f"{who} verplaatsen mislukt: {msg} (geef Johans servergroep het recht i_client_move_power)"
            elif ev.get("action") == "channel":
                name = self.state.channels.get(int(ev.get("target", 0)), f"kanaal {ev.get('target')}")
                msg = (f"kanaal '{name}' wijzigen mislukt: {msg} (geef Johans servergroep b_channel_modify_name "
                       "en b_channel_modify_description plus i_channel_modify_power, of maak hem channel admin)")
            elif ev.get("action") == "subscribe":
                # Komt ook bij beschermde kanalen (normaal): de andere kanalen zijn dan wel geabonneerd.
                level = "warning"
                msg = (f"niet alle kanalen zichtbaar ({msg}). Ziet Johan niemand buiten zijn eigen kanaal (AFK, welkom "
                       "en volgen werken dan niet), geef zijn servergroep dan i_client_max_channel_subscriptions -1 en "
                       "i_channel_subscribe_power (bijv. 75)")
            self.db.log(level, "ts", msg)
        elif kind == "talk":
            self.assistant.listener.on_talk(int(ev.get("clid", 0)), int(ev.get("talking", 0)) != 0)
        elif kind == "text":
            self._dispatch("on_text", ev)
            if int(ev.get("mode", 0)) == TEXT_PRIVATE:
                task = asyncio.create_task(self._private_chat(ev))
                self._handlers.add(task)
                task.add_done_callback(self._handlers.discard)
        elif kind == "error":
            log.warning("connector error: %s", ev)

    async def _private_chat(self, ev: dict) -> None:
        """Privébericht zonder '!' aan Johan: gewoon gesprek via de AI (als dat aan staat)."""
        clid = int(ev.get("from", 0))
        msg = BBCODE_RE.sub("", str(ev.get("msg", ""))).strip()
        if not clid or clid == self.state.me or not msg or msg.startswith("!"):
            return
        client = self.state.clients.get(clid) or Client(
            clid, str(ev.get("from_uid", "")), str(ev.get("from_nick", "")), 0, False)
        try:
            reply = await self.assistant.chat(client, msg[:500])
        except Exception:
            log.exception("private chat failed")
            reply = "Sorry, dat lukt nu even niet."
        if reply:
            await self.chat_client(clid, reply)

    async def _on_voice(self, clid: int, pcm: bytes) -> None:
        self.assistant.listener.on_voice(clid, pcm)

    async def _on_move(self, ev: dict) -> None:
        info = ev.get("client") or {}
        clid = int(info.get("clid", 0))
        from_ch, to_ch = int(ev.get("from", 0)), int(ev.get("to", 0))
        cached = self.state.clients.get(clid)
        client = Client(
            clid,
            info.get("uid") or (cached.uid if cached else ""),
            info.get("nick") or (cached.nick if cached else ""),
            to_ch,
            bool(info.get("away", cached.away if cached else 0)),
        )
        if clid != self.state.me and to_ch:
            self.db.seen_person(client.uid, client.nick)
        if to_ch == 0:
            self.state.clients.pop(clid, None)
            self.assistant.listener.forget(clid)
        else:
            self.state.clients[clid] = client
        if clid == self.state.me:
            self.state.channel = to_ch
            if to_ch:
                # Vangnet bij een connector zonder 'visible'-events: wie al in het nieuwe kanaal zat.
                await self.bridge.command("clients")
        if to_ch and to_ch not in self.state.channels:
            await self.bridge.command("channels")

        await self._keep_home(client, from_ch)

        if from_ch == 0:
            self.db.log("info", "ts", f"{client.nick} kwam binnen")
            self._dispatch("on_join", client)
        elif to_ch == 0:
            self.db.log("info", "ts", f"{client.nick} ging weg")
            self._dispatch("on_leave", client)
        self._dispatch("on_move", client, from_ch, to_ch)

    # --- standaardkanaal ---

    async def go_home(self) -> bool:
        home = self.setting("home_channel")
        if not home or not self.state.connected or self.state.channel == home:
            return False
        await self.move(home, self.setting("home_password") or "")
        return True

    async def _keep_home(self, client: Client, from_ch: int) -> None:
        home, mode = self.setting("home_channel"), self.setting("home_mode")
        if not home or mode == "never" or from_ch == 0 or self.state.channel == home:
            return
        if mode == "always":
            if client.clid == self.state.me:
                await self.go_home()
        elif self.channel_client_count(self.state.channel) <= 1:
            await self.go_home()

    # --- hulpfuncties voor scripts ---

    def spoken_name(self, client: Client) -> str:
        """Naam zoals Johan hem uitspreekt: ingestelde uitspraak, anders de TS-naam."""
        person = self.db.get_person(client.uid) if client.uid else None
        return (person["spoken"] if person and person["spoken"] else "") or client.nick

    def channel_client_count(self, channel: int) -> int:
        return sum(1 for c in self.state.clients.values() if c.channel == channel)

    def has_listeners(self) -> bool:
        return self.channel_client_count(self.state.channel) > 1

    def listeners(self) -> list[Client]:
        return [c for c in self.state.clients.values() if c.channel == self.state.channel and c.clid != self.state.me]

    async def say(self, text: str, source: str = "web", volume: int | None = None) -> audio.PlayItem | None:
        provider = self.setting("tts_provider")
        voice = self.setting("tts_voice") if provider == "piper" else self.setting("tts_lang") or "nl"
        try:
            pcm = await self.tts.synth(text, provider, voice)
        except Exception as exc:
            log.exception("tts failed")
            self.db.log("error", source, f"TTS mislukt: {exc!r}")
            return None
        vol = self.setting("tts_volume") if volume is None else volume
        self.db.log("info", source, f"zegt: {text}")
        return self.player.enqueue(audio.apply_volume(pcm, vol), f"tts:{text[:40]}")

    async def play_sound(self, sound_id: str, volume: int | None = None, source: str = "web") -> audio.PlayItem | None:
        row = self.db.get_sound(sound_id)
        if not row:
            return None
        try:
            pcm = await asyncio.to_thread(audio.read_wav, self.sounds_dir / row["filename"])
        except Exception as exc:
            self.db.log("error", source, f"geluid {row['title']} niet leesbaar: {exc!r}")
            return None
        vol = self.setting("sound_volume") if volume is None else volume
        self.db.log("info", source, f"speelt geluid: {row['title']}")
        return self.player.enqueue(audio.apply_volume(pcm, vol), f"sound:{row['title']}")

    async def move(self, channel: int, password: str = "") -> None:
        await self.bridge.command("move", channel, password)

    async def edit_channel(self, channel: int, field: str, value: str) -> None:
        """field: 'name' (max 40 tekens) of 'description' (regeleinden toegestaan)."""
        if field == "name":
            value = " ".join(value.split())[:40]
        else:
            value = value.replace("\r", "").replace("\n", "\\n")[:8000]
        await self.bridge.command("editchannel", channel, field, value)
        if field == "name":
            self.state.channels[channel] = value

    async def move_client(self, clid: int, channel: int, password: str = "") -> None:
        self._moved_by_me[clid] = time.monotonic()
        await self.bridge.command("moveclient", clid, channel, password)

    def moved_by_bot(self, clid: int, within: float = 10.0) -> bool:
        """Of Johan deze client zojuist zelf verplaatste (bijv. de AFK-verhuizer)."""
        return time.monotonic() - self._moved_by_me.get(clid, 0.0) < within

    async def chat_client(self, clid: int, text: str) -> None:
        await self.bridge.command("privmsg", clid, text)

    async def poke(self, clid: int, text: str) -> None:
        await self.bridge.command("poke", clid, text[:100])

    async def set_nickname(self, nick: str) -> None:
        self.db.set_setting("nickname", nick)
        await self.bridge.command("nick", nick or self.cfg.bot_nickname)

"""De bot: houdt de TeamSpeak-status bij, voert scripts uit en stuurt audio aan."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from . import audio, backup
from .ai.assistant import Assistant
from .bridge import Bridge
from .config import Config
from .db import Database
from .scripts import REGISTRY, Script
from .scripts.base import BBCODE_RE, TEXT_PRIVATE, parse_command
from .tts import TTS
from .tts.gemini_voice import DEFAULT_MODEL as DEFAULT_TTS_MODEL, GeminiVoiceError, next_reset
from .tts.piper import DEFAULT_VOICE

log = logging.getLogger("djbot.runtime")


TTS_USAGE_KEEP_DAYS = 366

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
    "backup_enabled": True,
    "backup_keep": 7,
    "tts_gemini_model": DEFAULT_TTS_MODEL,
    "tts_gemini_style": "",
    "tts_gemini_fallback": True,
    "quiet_gap_minutes": 10,
    "quiet_wait_silence": True,
}

# Opvulling voor stille momenten: wacht op een rustig moment, deelt één rusttijd en wijkt voor een gesprek met Johan.
AMBIENT_SOURCES = {"random_tts", "random_sounds", "facts"}
UNIQUE_SOURCES = {"ai", "facts"}  # Gemini-stem niet bewaren: komt (bijna) nooit terug
FACTS_KEEP_DAYS = 365
# Johan zelf en de beheerder (testknoppen) wachten nooit; al het andere (welkom, timers, ...) wacht op het einde van een
# gesprek en speelt daarna alsnog (niet overslaan: een timer mag niet verloren gaan).
NO_WAIT_SOURCES = {"ai", "web"}
QUIET_SILENCE_S = 5
QUIET_MAX_WAIT_S = 600
QUIET_POLL_S = 5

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
        self.privacy: set[str] = {r["uid"] for r in db.privacy_rows()}  # UID's waar Johan niet naar luistert
        self._privacy_last: dict[str, float] = {}
        self.bridge = Bridge(cfg.bridge_host, cfg.bridge_port, cfg.bridge_token, self._on_event, self._on_voice)
        self.player = audio.Player(self.bridge)
        self.tts = TTS(cfg.data_dir)
        self.tts.gemini.log = lambda message: self.db.log("warning", "tts", message)
        self.tts.gemini.tz = ZoneInfo(cfg.timezone)
        self.sounds_dir = cfg.data_dir / "sounds"
        self.sounds_dir.mkdir(parents=True, exist_ok=True)
        self.scripts: dict[str, Script] = {}
        self.assistant = Assistant(self)
        self._tasks: list[asyncio.Task] = []
        self._handlers: set[asyncio.Task] = set()
        self._command_last: dict[str, float] = {}  # uid -> laatste !-commando (scripts buiten Chatcommando's)
        self._talking: set[int] = set()
        self._last_talk: dict[int, float] = {}  # clid -> laatste begin/einde van spraak
        self._last_ambient = 0.0  # monotonic: laatste willekeurige bericht of geluid
        self._ambient_prev = 0.0
        self._moved_by_me: dict[int, float] = {}  # clid -> tijdstip waarop Johan die client verplaatste

    # --- instellingen ---

    def setting(self, key: str):
        return self.db.get_setting(key, DEFAULT_SETTINGS.get(key))

    # --- levenscyclus ---

    def _migrate(self) -> None:
        """Oude vormen omzetten (idempotent)."""
        # Telling Gemini-stem stond eerst alleen voor vandaag in een instelling.
        old = self.db.get_setting("tts_gemini_usage")
        if isinstance(old, dict):
            day = old.get("date")
            for kind, n in old.items():
                if day and kind != "date" and isinstance(n, int):
                    self.db.execute("INSERT OR IGNORE INTO tts_usage (day, kind, count) VALUES (?, ?, ?)",
                                    (day, kind, n))
            self.db.execute("DELETE FROM settings WHERE key = 'tts_gemini_usage'")
        # Het oude script 'Vast kanaal' is een kerninstelling geworden.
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
        last_cleanup = time.monotonic()
        await asyncio.sleep(60)
        while True:
            try:
                if time.monotonic() - last_cleanup >= 3600:
                    last_cleanup = time.monotonic()
                    self.db.cleanup_log()
                    self.db.execute("DELETE FROM tts_usage WHERE day < ?", (self._day(-TTS_USAGE_KEEP_DAYS),))
                    self.db.execute("DELETE FROM facts WHERE said_at < ?",
                                    (int(time.time() * 1000) - FACTS_KEEP_DAYS * 86400 * 1000,))
                if self.setting("backup_enabled") and await asyncio.to_thread(backup.due, self.cfg.data_dir):
                    await self.make_backup()
            except Exception as exc:  # één fout mag het onderhoud niet voorgoed stoppen
                log.exception("maintenance failed")
                self.db.log("error", "bot", f"onderhoud mislukt: {exc!r}")
            await asyncio.sleep(600)

    def _prune_backups(self) -> None:
        backup.prune(self.cfg.data_dir, int(self.setting("backup_keep") or 7))

    async def make_backup(self, label: str = "", prune: bool = True) -> str | None:
        """Geeft de bestandsnaam, of None bij een fout (staat dan in het logboek)."""
        try:
            path = await asyncio.to_thread(backup.make, self.db, self.cfg.data_dir, self.cfg.timezone, label)
            if prune:
                await asyncio.to_thread(self._prune_backups)
        except Exception as exc:
            log.exception("backup failed")
            self.db.log("error", "backup", f"back-up mislukt: {exc!r}")
            return None
        self.db.log("info", "backup", f"back-up gemaakt: {path.name}")
        return path.name

    async def restore_backup(self, name: str) -> str | None:
        """Zet een back-up terug (eerst een veiligheidskopie van nu). Geeft een foutmelding of None."""
        path = backup.resolve(self.cfg.data_dir, name)
        if path is None:
            return "back-up niet gevonden"
        # Niet opruimen vóór het terugzetten: dat kon juist de gekozen back-up weggooien.
        if await self.make_backup("voor-terugzetten", prune=False) is None:
            return "veiligheidskopie mislukt, niets teruggezet"
        # Privacykeuzes zijn toestemming van de leden zelf: een oude back-up mag die niet terugdraaien.
        privacy = [dict(r) for r in self.db.privacy_rows()]
        try:
            await asyncio.to_thread(self.db.restore_from, path)
        except Exception as exc:
            log.exception("restore failed")
            self.db.log("error", "backup", f"terugzetten mislukt: {exc!r}")
            return f"terugzetten mislukt: {exc}"
        self.db.execute("DELETE FROM privacy")
        for row in privacy:
            self.db.set_privacy(row["uid"], True, bool(row["by_admin"]), row["since"])
        self.privacy = {r["uid"] for r in privacy}
        self.db.log("warning", "backup", f"back-up teruggezet: {name}")
        await asyncio.to_thread(self._prune_backups)
        for script_id in REGISTRY:
            await self.reload_script(script_id)
        await self.assistant.apply_settings()
        nick = self.setting("nickname")
        await self.bridge.command("nick", nick or self.cfg.bot_nickname)
        await self.go_home()
        return None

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
                    if cached.away:
                        self.stat(cached.uid, "afk")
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
            clid, talking = int(ev.get("clid", 0)), int(ev.get("talking", 0)) != 0
            self._note_talk(clid, talking)
            self.assistant.listener.on_talk(clid, talking)
        elif kind == "text":
            cmd = parse_command(ev, self.state.me)
            if cmd is not None and cmd.name == "privacy":
                # Als losse taak: een lopend gesprek sluiten kan even duren en mag de leeslus niet ophouden.
                task = asyncio.create_task(self._privacy_command(cmd))
                self._handlers.add(task)
                task.add_done_callback(self._handlers.discard)
                return
            self._dispatch("on_text", ev)
            if int(ev.get("mode", 0)) == TEXT_PRIVATE:
                task = asyncio.create_task(self._private_chat(ev))
                self._handlers.add(task)
                task.add_done_callback(self._handlers.discard)
        elif kind == "error":
            log.warning("connector error: %s", ev)

    # --- privacy ---

    async def set_privacy(self, uid: str, on: bool, by_admin: bool = False) -> None:
        """Opt-out per UID: Johan doet niets met hun stem, vergeet wat hij over hen wist en onthoudt niets nieuws."""
        self.db.set_privacy(uid, on, by_admin)
        nick = next((c.nick for c in self.state.clients.values() if c.uid == uid), "") or \
            ((self.db.get_person(uid) or {"nick": ""})["nick"]) or uid
        if on:
            self.privacy.add(uid)
            self.assistant.forget_person(uid)
            for c in list(self.state.clients.values()):
                if c.uid == uid:
                    self.assistant.listener.forget(c.clid)
            live = self.assistant.live
            if live is not None and live.active and live.client.uid == uid:
                await self.assistant.stop_live()
        else:
            self.privacy.discard(uid)
        who = "de beheerder" if by_admin else "zichzelf"
        self.db.log("info", "privacy", f"privacy {'aan' if on else 'uit'} voor {nick} (door {who})")

    def _privacy_text(self, uid: str) -> str:
        since = self.db.privacy_since(uid)
        if since is None:
            return ("Privacy staat uit: Johan luistert als je 'Hé Johan' zegt. Met !privacy aan doet hij niets meer met "
                    "je stem en vergeet hij wat hij over je weet.")
        day = datetime.fromtimestamp(since / 1000, ZoneInfo(self.cfg.timezone)).strftime("%d-%m-%Y")
        return (f"Privacy staat aan (sinds {day}): Johan doet niets met je stem en onthoudt niets over je. "
                "Met !privacy uit zet je het terug.")

    async def _privacy_command(self, cmd) -> None:
        """!privacy [aan|uit]: werkt altijd (ook zonder Chatcommando's en los van de UID-lijst); antwoord privé."""
        if not cmd.uid:
            return
        now = time.monotonic()
        if now - self._privacy_last.get(cmd.uid, 0) < 2:
            return
        self._privacy_last[cmd.uid] = now
        arg = cmd.arg.lower()
        if arg in ("aan", "on"):
            await self.set_privacy(cmd.uid, True)
            reply = ("Privacy staat aan: Johan doet niets meer met je stem en is vergeten wat hij over je wist. "
                     "Met !privacy uit zet je het terug.")
        elif arg in ("uit", "off"):
            await self.set_privacy(cmd.uid, False)
            reply = "Privacy staat uit: Johan luistert weer als je 'Hé Johan' zegt."
        else:
            reply = self._privacy_text(cmd.uid)
        await self.chat_client(cmd.clid, reply)

    async def _private_chat(self, ev: dict) -> None:
        """Privébericht zonder '!' aan Johan: gewoon gesprek via de AI (als dat aan staat)."""
        clid = int(ev.get("from", 0))
        msg = BBCODE_RE.sub("", str(ev.get("msg", ""))).strip()
        if not clid or clid == self.state.me or not msg or msg.startswith("!"):
            return
        if any(script.claims_text(msg) for script in self.scripts.values()):
            return  # bijv. een stem in een peiling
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
        # Bij een kanaalwissel komt er geen 'talk 0' meer; anders blijft "er wordt gepraat" hangen.
        if clid == self.state.me:
            self._talking.clear()
        else:
            self._talking.discard(clid)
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
            self.stat(client.uid, "join")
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

    def command_allowed(self, uid: str) -> bool:
        """Voor !-commando's van andere scripts: dezelfde UID-lijst en wachttijd als Chatcommando's (als dat
        script aan staat; anders 3 s), zodat niemand Johan kan laten spammen of zo de lijst omzeilt."""
        chat = self.scripts.get("chat")
        uids = chat.s["uids"] if chat is not None else []
        if uids and uid not in uids:
            return False
        cooldown = int(chat.s["cooldown"] or 0) if chat is not None else 3
        now = time.monotonic()
        if now - self._command_last.get(uid, 0.0) < cooldown:
            return False
        self._command_last[uid] = now
        return True

    def stat(self, uid: str, kind: str) -> None:
        """Telt een gebeurtenis voor de statistieken (alleen als dat script aan staat)."""
        stats = self.scripts.get("stats")
        if stats is not None and uid and not uid.startswith("__"):
            stats.count(uid, kind)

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
        started = time.monotonic()
        provider = self.setting("tts_provider")
        pcm = None
        if provider == "gemini":
            pcm = await self._gemini_voice(text, source)
            provider = "piper"  # reserve als Gemini niet lukte
        if pcm is None:
            voice = self.setting("tts_voice") if provider == "piper" else self.setting("tts_lang") or "nl"
            try:
                pcm = await self.tts.synth(text, provider, voice)
            except Exception as exc:
                log.exception("tts failed")
                self.db.log("error", source, f"TTS mislukt: {exc!r}")
                return None
        vol = self.setting("tts_volume") if volume is None else volume
        if source in AMBIENT_SOURCES and self.assistant.engaged():
            self.db.log("info", source, "overgeslagen: gesprek met Johan begon")
            return None
        await self._wait_for_conversation(source)
        if source == "ai" and self.assistant.stopped_at > started:
            return None  # iemand zei "stop" terwijl de spraak nog werd gemaakt
        self.db.log("info", source, f"zegt: {text}")
        return self.player.enqueue(audio.apply_volume(pcm, vol), f"tts:{text[:40]}", source)

    async def _gemini_voice(self, text: str, source: str, prefill: bool = False) -> bytes | None:
        """Gemini-stem (zelfde als de gespreksmodus), of None → Piper als reserve. prefill: alleen maken en
        bewaren (voorraad), niets afspelen en dus ook geen reserve tellen."""
        text = " ".join(text.split())
        if not text:
            return None
        if self._names_privacy_person(text):
            self._tts_usage("local")  # naam van iemand met privacy aan gaat niet naar Google
            return None
        try:
            pcm, cached, model = await self.tts.gemini.speak(
                text, self.assistant.setting("ai_live_voice"), self.setting("tts_gemini_model") or DEFAULT_TTS_MODEL,
                self.setting("tts_gemini_style") or "", persist=prefill or source not in UNIQUE_SOURCES,
                fallback=bool(self.setting("tts_gemini_fallback")))
        except Exception as exc:
            reason = exc.reason if isinstance(exc, GeminiVoiceError) else "error"
            if prefill:
                if not (isinstance(exc, GeminiVoiceError) and exc.logged):
                    self.db.log("warning", source, f"vooraf maken mislukt: {exc}")
                return None
            self._tts_usage("fallback", reason)
            if not (isinstance(exc, GeminiVoiceError) and exc.logged):  # pauzes meldt de stem zelf, één keer
                self.db.log("warning", "tts", f"Gemini-stem mislukt, Piper gebruikt: {exc}")
            return None
        if cached:
            self._tts_usage("cached")
        else:
            self._tts_usage("gemini", model=model)
        return pcm

    def voice_chain(self) -> list[str]:
        return self.tts.gemini.chain(self.setting("tts_gemini_model") or DEFAULT_TTS_MODEL,
                                     bool(self.setting("tts_gemini_fallback")))

    def voice_status(self) -> dict:
        return self.tts.gemini.status(self.voice_chain())

    def fill_window(self, now: datetime | None = None) -> bool:
        """Nacht: van 00:00 tot de daglimieten van Google opnieuw beginnen (09:00 in Nederland). Wat er dan nog van
        de limiet over is, vervalt anders."""
        tz = ZoneInfo(self.cfg.timezone)
        now = (now or datetime.now(tz)).astimezone(tz)
        return next_reset(now).astimezone(tz).date() == now.date()

    def voice_fillable(self) -> bool:
        """Kan de Gemini-stem nu iets nieuws maken (motor Gemini, sleutel, niet alle modellen op hun limiet)?"""
        return (self.setting("tts_provider") == "gemini" and bool(os.environ.get("GEMINI_API_KEY", "").strip())
                and self.tts.gemini.available(self.voice_chain()))

    def fill_candidates(self, texts: list[str]) -> list[str]:
        """Teksten die de Gemini-stem nog niet bewaard heeft en nu wel kan maken (vullen zonder publiek)."""
        if not self.voice_fillable():
            return []
        voice, style, chain = self._voice_key()
        return [t for t in texts if " ".join(t.split()) and not self._names_privacy_person(t)
                and not self.tts.gemini.cached(" ".join(t.split()), voice, style, chain)]

    def _voice_key(self) -> tuple[str, str, list[str]]:
        return self.assistant.setting("ai_live_voice"), self.setting("tts_gemini_style") or "", self.voice_chain()

    def voice_cached(self, text: str) -> bool:
        voice, style, chain = self._voice_key()
        return self.tts.gemini.cached(" ".join(text.split()), voice, style, chain) is not None

    async def prefill_voice(self, text: str, source: str) -> bool:
        """Alvast met de Gemini-stem maken en bewaren, zonder af te spelen (voorraad voor overdag)."""
        if not self.fill_candidates([text]):
            return False
        return await self._gemini_voice(text, source, prefill=True) is not None

    def forget_voice(self, text: str) -> None:
        """Bewaarde versie weggooien (verteld en komt niet snel terug)."""
        voice, style, chain = self._voice_key()
        self.tts.gemini.forget(" ".join(text.split()), voice, style, chain)

    def _names_privacy_person(self, text: str) -> bool:
        low = text.lower()
        for uid in self.privacy:
            person = self.db.get_person(uid)
            for name in {person["nick"], person["spoken"]} if person else ():
                if name and len(name) >= 2 and re.search(rf"(?<!\w){re.escape(name.lower())}(?!\w)", low):
                    return True
        return False

    def _day(self, offset: int = 0) -> str:
        return (datetime.now(ZoneInfo(self.cfg.timezone)).date() + timedelta(days=offset)).isoformat()

    def _tts_usage(self, kind: str, reason: str = "", model: str = "") -> None:
        """Telt per dag: gemini (+ model:<id>), cached, local, fallback (+ fallback_<reden>). Altijd, los van het
        script Statistieken."""
        kinds = (kind,) + ((f"{kind}_{reason}",) if reason else ()) + ((f"model:{model}",) if model else ())
        self.db.add_tts_usage(self._day(), kinds)

    def tts_usage_today(self) -> dict:
        return {r["kind"]: r["count"] for r in self.db.tts_usage(self._day())}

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
        if source in AMBIENT_SOURCES and self.assistant.engaged():
            self.db.log("info", source, "overgeslagen: gesprek met Johan begon")
            return None
        await self._wait_for_conversation(source)
        self.db.log("info", source, f"speelt geluid: {row['title']}")
        return self.player.enqueue(audio.apply_volume(pcm, vol), f"sound:{row['title']}", source)

    # --- stille momenten ---

    async def drop_ambient(self) -> None:
        """Iemand begint tegen Johan te praten: lopende of wachtende opvulling weg."""
        if await self.player.drop(AMBIENT_SOURCES):
            self.db.log("info", "ai", "willekeurig bericht/geluid afgebroken voor het gesprek")

    def _note_talk(self, clid: int, talking: bool) -> None:
        if clid == self.state.me:
            return
        now = time.monotonic()
        if talking:
            self._talking.add(clid)
        else:
            self._talking.discard(clid)
        self._last_talk[clid] = now
        if len(self._last_talk) > 200:
            self._last_talk = {c: t for c, t in self._last_talk.items() if now - t < 60}

    def _channel_talk(self) -> tuple[bool, float]:
        """(praat er nu iemand in Johans kanaal, seconden sinds de laatste spraak daar)."""
        here = {c.clid for c in self.listeners()}
        talking = bool(self._talking & here)
        last = max((t for c, t in self._last_talk.items() if c in here), default=0.0)
        return talking, time.monotonic() - last

    def quiet_reason(self, ambient: bool = True) -> str | None:
        """Waarom het nu geen goed moment is, of None."""
        if self.assistant.engaged():
            return "gesprek met Johan"
        if not ambient:
            return None
        gap = int(self.setting("quiet_gap_minutes") or 0) * 60
        if gap and self._last_ambient and time.monotonic() - self._last_ambient < gap:
            return "rusttijd na het vorige bericht of geluid"
        if self.setting("quiet_wait_silence"):
            talking, since = self._channel_talk()
            if talking or since < QUIET_SILENCE_S:
                return "er wordt gepraat"
        return None

    def release_ambient(self) -> None:
        """Er speelde toch niets (geen geluid, TTS mislukt, gesprek begon): rusttijd niet verbruiken."""
        self._last_ambient = self._ambient_prev

    async def _wait_for_conversation(self, source: str) -> None:
        """Vlak vóór de wachtrij (zonder await daarna): niet door een gesprek met Johan heen praten."""
        if source in NO_WAIT_SOURCES or source in AMBIENT_SOURCES or not self.assistant.engaged():
            return
        if not await self.wait_quiet(source, ambient=False, skip=False):
            self.db.log("info", source, "gesprek duurt lang: speelt toch")

    async def wait_quiet(self, source: str, ambient: bool = True, skip: bool = True) -> bool:
        """Wacht op een geschikt moment. Opvulling (ambient) reserveert meteen de gedeelde rusttijd, zodat
        willekeurige berichten en geluiden niet vlak na elkaar komen."""
        gap = int(self.setting("quiet_gap_minutes") or 0) * 60 if ambient else 0
        deadline = time.monotonic() + QUIET_MAX_WAIT_S + gap  # rusttijd uitzitten, daarna max. 10 min op een stil moment
        told: set[str] = set()
        while True:
            reason = self.quiet_reason(ambient)
            if reason is None:
                if ambient:
                    self._ambient_prev, self._last_ambient = self._last_ambient, time.monotonic()
                return True
            if time.monotonic() > deadline:
                if skip:
                    self.db.log("info", source, f"overgeslagen: {reason}")
                return False
            if ambient and reason not in told:  # elke reden één keer per wachtmoment: zichtbaar, geen spam
                told.add(reason)
                self.db.log("info", source, self._waiting(reason, gap))
            await asyncio.sleep(QUIET_POLL_S)

    def _waiting(self, reason: str, gap: int) -> str:
        if reason.startswith("rusttijd"):
            left = gap - (time.monotonic() - self._last_ambient)
            at = (datetime.now(ZoneInfo(self.cfg.timezone)) + timedelta(seconds=left)).strftime("%H:%M")
            return f"wacht op de rusttijd (tot {at}, zie Instellingen → Stille momenten)"
        return f"wacht: {reason}"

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

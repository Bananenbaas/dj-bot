"""Ingebouwde scripts, overgezet van de SinusBot-scripts die in gebruik waren."""
from __future__ import annotations

import asyncio
import random
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from .base import Field, Script


def _interval_minutes(lo: int | None, hi: int | None, dlo: int, dhi: int) -> tuple[int, int]:
    lo = lo or dlo
    hi = hi or dhi
    if lo > hi:
        lo, hi = hi, lo
    return max(1, lo), max(1, hi)


class WelcomeTTS(Script):
    id = "welcome"
    name = "Welkom"
    description = "Begroet iedereen die de server binnenkomt, met een eigen tekst per gebruiker (UID)."
    fields = [
        Field(
            "messages", "Begroetingen", "table",
            help="UID 'default' geldt voor iedereen zonder eigen tekst. %n wordt de naam van de gebruiker "
                 "(of de uitspraak die je bij Mensen hebt ingesteld). Lege tekst bij een UID = niets zeggen.",
            columns=[
                Field("uid", "UID", placeholder="default"),
                Field("message", "Tekst", placeholder="Welkom %n"),
            ],
        ),
        Field("type", "Hoe begroeten", "select", default="tts",
              options=[("tts", "Uitspreken (TTS)"), ("chat", "Privébericht"), ("poke", "Poke")]),
        Field("trigger", "Ook begroeten als iemand naar het kanaal van de bot gaat", "bool", default=True),
        Field("join_sound", "Binnenkomgeluid afspelen (per persoon in te stellen bij Mensen)", "bool", default=True),
    ]

    def message_for(self, uid: str) -> str:
        message = "%n"
        for row in self.s["messages"]:
            if row.get("uid") == "default":
                message = row.get("message") or message
            elif row.get("uid") == uid:
                message = row.get("message") or ""
                break
        return message

    async def on_move(self, client, from_channel, to_channel):
        if client.clid == self.bot.state.me or to_channel == 0:
            return
        joined = from_channel == 0
        into_bot_channel = self.s["trigger"] and to_channel == self.bot.state.channel
        if not (joined or into_bot_channel):
            return
        if self.s["join_sound"] and self.s["type"] == "tts":
            person = self.bot.db.get_person(client.uid)
            if person and person["sound"]:
                await self.bot.play_sound(person["sound"], source=self.id)
        template = self.message_for(client.uid)
        if not template.strip():
            return
        if self.s["type"] == "chat":
            await self.bot.chat_client(client.clid, template.replace("%n", client.nick))
        elif self.s["type"] == "poke":
            await self.bot.poke(client.clid, template.replace("%n", client.nick))
        else:
            await self.bot.say(template.replace("%n", self.bot.spoken_name(client)), source=self.id)


class Goodbye(Script):
    id = "goodbye"
    name = "Doei"
    description = "Zegt iets als iemand de server verlaat, met een eigen tekst per gebruiker (UID)."
    fields = [
        Field(
            "messages", "Afscheidsteksten", "table",
            help="UID 'default' geldt voor iedereen zonder eigen tekst. %n wordt de (uitspraak)naam. "
                 "Lege tekst bij een UID = niets zeggen. Meerdere regels voor dezelfde UID = willekeurige keuze.",
            columns=[
                Field("uid", "UID", placeholder="default"),
                Field("message", "Tekst", placeholder="Doei %n!"),
            ],
        ),
        Field("only_bot_channel", "Alleen als iemand vanuit het kanaal van de bot vertrekt", "bool", default=True),
    ]

    def message_for(self, uid: str) -> str:
        own = [r.get("message") or "" for r in self.s["messages"] if r.get("uid") == uid]
        if own:
            return random.choice(own)
        default = [r.get("message") or "" for r in self.s["messages"] if r.get("uid") == "default"]
        return random.choice(default) if default else "Doei %n!"

    async def on_move(self, client, from_channel, to_channel):
        if to_channel != 0 or client.clid == self.bot.state.me:
            return
        if self.s["only_bot_channel"] and from_channel != self.bot.state.channel:
            return
        template = self.message_for(client.uid)
        if template.strip():
            await self.bot.say(template.replace("%n", self.bot.spoken_name(client)), source=self.id)


class RandomTTS(Script):
    id = "random_tts"
    name = "Willekeurige berichten"
    description = "Spreekt op willekeurige momenten een willekeurig bericht uit."
    fields = [
        Field("messages", "Berichten (één per regel)", "lines"),
        Field("min_minutes", "Minimaal aantal minuten ertussen", "number", default=30, min=1, max=1440),
        Field("max_minutes", "Maximaal aantal minuten ertussen", "number", default=45, min=1, max=1440),
        Field("only_with_listeners", "Alleen als er iemand in het kanaal van de bot is", "bool", default=True),
    ]

    async def start(self):
        self.spawn(self._loop())

    async def _loop(self):
        lo, hi = _interval_minutes(self.s["min_minutes"], self.s["max_minutes"], 30, 45)
        while True:
            minutes = random.randint(lo, hi)
            self.info(f"volgend bericht over {minutes} minuten")
            await asyncio.sleep(minutes * 60)
            if not self.s["messages"]:
                continue
            if self.s["only_with_listeners"] and not self.bot.has_listeners():
                continue
            await self.bot.say(random.choice(self.s["messages"]), source=self.id)


class RandomSounds(Script):
    id = "random_sounds"
    name = "Willekeurige geluiden"
    description = "Speelt op willekeurige momenten een geluid uit de bibliotheek."
    fields = [
        Field("sounds", "Geluiden", "sounds"),
        Field("min_minutes", "Minimaal aantal minuten ertussen", "number", default=30, min=1, max=1440),
        Field("max_minutes", "Maximaal aantal minuten ertussen", "number", default=45, min=1, max=1440),
        Field("volume", "Volume (0-100, leeg = standaard geluidsvolume)", "number", min=0, max=100),
        Field("only_with_listeners", "Alleen als er iemand in het kanaal van de bot is", "bool", default=True),
    ]

    async def start(self):
        self._last: str | None = None
        self.spawn(self._loop())

    def pick(self) -> str | None:
        sounds = [s for s in self.s["sounds"] if self.bot.db.get_sound(s)]
        if not sounds:
            return None
        choices = [s for s in sounds if s != self._last] or sounds
        self._last = random.choice(choices)
        return self._last

    async def _loop(self):
        lo, hi = _interval_minutes(self.s["min_minutes"], self.s["max_minutes"], 30, 45)
        while True:
            minutes = random.randint(lo, hi)
            self.info(f"volgend geluid over {minutes} minuten")
            await asyncio.sleep(minutes * 60)
            if self.s["only_with_listeners"] and not self.bot.has_listeners():
                continue
            sound = self.pick()
            if sound:
                await self.bot.play_sound(sound, volume=self.s["volume"], source=self.id)


DAYS = [("monday", "Maandag"), ("tuesday", "Dinsdag"), ("wednesday", "Woensdag"), ("thursday", "Donderdag"),
        ("friday", "Vrijdag"), ("saturday", "Zaterdag"), ("sunday", "Zondag")]


class ShutdownAnnouncement(Script):
    id = "shutdown"
    name = "Afsluitbericht"
    description = "Spreekt op een vaste tijd per dag een afsluitbericht uit."
    fields = [
        Field("messages", "Berichten (één per regel, willekeurig gekozen)", "lines",
              default=["Vaarwel vrienden, ik ga naar een betere wereld..."]),
        *[Field(key, f"{label} (UU:MM, leeg = geen bericht)", "time") for key, label in DAYS],
    ]

    async def start(self):
        self.spawn(self._loop())

    async def _loop(self):
        tz = ZoneInfo(self.bot.cfg.timezone)
        last_key = ""
        while True:
            now = datetime.now(tz)
            key = DAYS[now.weekday()][0]
            target = self.s.get(key) or ""
            stamp = f"{now.date()}_{target}"
            if target and now.strftime("%H:%M") == target and stamp != last_key:
                last_key = stamp
                messages = self.s["messages"] or ["Vaarwel vrienden, ik ga naar een betere wereld..."]
                await self.bot.say(random.choice(messages), source=self.id)
            await asyncio.sleep(20)


class FollowMe(Script):
    id = "follow"
    name = "Volg mij"
    description = "De bot volgt bepaalde gebruikers naar hun kanaal."
    fields = [Field("uids", "UID's om te volgen (één per regel)", "lines")]

    async def on_move(self, client, from_channel, to_channel):
        if to_channel and client.uid in self.s["uids"] and client.clid != self.bot.state.me:
            await self.bot.move(to_channel, "")


class AfkMover(Script):
    id = "afk"
    name = "AFK-verhuizer"
    description = ("Wie zichzelf op AFK (away) zet, gaat naar het AFK-kanaal; bij terugkomst weer naar het "
                   "vorige kanaal. Johans servergroep heeft daarvoor het recht i_client_move_power nodig.")
    fields = [
        Field("channel", "AFK-kanaal", "channel"),
        Field("password", "Wachtwoord van het AFK-kanaal (optioneel)", "password"),
        Field("delay", "Wachttijd voordat iemand verplaatst wordt (seconden, 0 = direct)", "number",
              default=0, min=0, max=3600),
        Field("return", "Bij terugkomst terug naar het vorige kanaal", "bool", default=True),
        Field("exclude", "Nooit verplaatsen: UID's (één per regel)", "lines"),
    ]
    STORE = "afk_previous"  # uid -> vorig kanaal; overleeft een herstart

    async def start(self):
        self._pending: dict[int, asyncio.Task] = {}
        if self.bot.state.me:
            await self.on_ready()

    def _prev(self) -> dict:
        return self.bot.db.get_setting(self.STORE, {})

    def _set_prev(self, uid: str, channel: int | None) -> None:
        prev = self._prev()
        if channel is None:
            prev.pop(uid, None)
        else:
            prev[uid] = channel
        self.bot.db.set_setting(self.STORE, prev)

    def _eligible(self, client) -> bool:
        target = self.s["channel"]
        return bool(target) and client.clid != self.bot.state.me and client.uid not in self.s["exclude"] \
            and client.channel != target

    async def _move_to_afk(self, client) -> None:
        current = self.bot.state.clients.get(client.clid)
        if current is None or not current.away or not self._eligible(current):
            return
        self._set_prev(current.uid, current.channel)
        self.info(f"{current.nick} is AFK en wordt naar het AFK-kanaal verplaatst")
        await self.bot.move_client(current.clid, self.s["channel"], self.s["password"] or "")

    async def _delayed(self, client) -> None:
        await asyncio.sleep(int(self.s["delay"] or 0))
        self._pending.pop(client.clid, None)
        await self._move_to_afk(client)

    async def on_ready(self):
        # Wie al AFK was toen Johan verbond, ook verplaatsen.
        for client in list(self.bot.state.clients.values()):
            if client.away:
                await self.on_away(client, True)

    async def on_away(self, client, away):
        task = self._pending.pop(client.clid, None)
        if task:
            task.cancel()
        if away:
            if not self._eligible(client):
                return
            if int(self.s["delay"] or 0) > 0:
                self._pending[client.clid] = self.spawn(self._delayed(client))
            else:
                await self._move_to_afk(client)
            return
        previous = self._prev().get(client.uid)
        self._set_prev(client.uid, None)
        if self.s["return"] and previous and client.channel == self.s["channel"]:
            self.info(f"{client.nick} is terug en wordt naar het vorige kanaal verplaatst")
            await self.bot.move_client(client.clid, previous, "")

    async def on_move(self, client, from_channel, to_channel):
        # Zelf weggegaan uit het AFK-kanaal, of van de server: niets meer terugzetten.
        if to_channel == 0 or (from_channel == self.s["channel"] and to_channel != self.s["channel"]):
            if client.uid in self._prev():
                self._set_prev(client.uid, None)


BBCODE_RE = re.compile(r"\[/?[a-zA-Z]+(=[^\]]*)?\]")


class ChatCommands(Script):
    id = "chat"
    name = "Chatcommando's"
    description = "Commando's in de kanaalchat of als privébericht aan Johan: !zeg, !geluid, !johan, !stop, !help."
    fields = [
        Field("allow_say", "!zeg <tekst>: Johan spreekt de tekst uit", "bool", default=True),
        Field("allow_sound", "!geluid <naam> en !geluiden: geluid uit de bibliotheek", "bool", default=True),
        Field("allow_ai", "!johan <vraag>: vraag aan de AI (telt mee voor de daglimiet)", "bool", default=True),
        Field("allow_stop", "!stop: stopt wat Johan zegt of speelt", "bool", default=True),
        Field("cooldown", "Wachttijd per persoon tussen commando's (seconden)", "number", default=3, min=0, max=600),
        Field("uids", "Alleen deze UID's (één per regel, leeg = iedereen)", "lines"),
    ]

    async def start(self):
        self._last: dict[str, float] = {}

    async def _reply(self, clid: int, text: str) -> None:
        await self.bot.chat_client(clid, text)

    async def on_text(self, event: dict) -> None:
        clid = int(event.get("from", 0))
        if not clid or clid == self.bot.state.me:
            return
        msg = BBCODE_RE.sub("", str(event.get("msg", ""))).strip()
        if not msg.startswith("!"):
            return
        cmd, _, arg = msg[1:].partition(" ")
        cmd, arg = cmd.lower(), " ".join(arg.split())[:300]
        uid = str(event.get("from_uid", ""))
        if self.s["uids"] and uid not in self.s["uids"]:
            return
        if cmd not in ("help", "geluiden"):
            now = time.monotonic()
            if now - self._last.get(uid, 0) < int(self.s["cooldown"] or 0):
                return
            self._last[uid] = now

        if cmd == "help":
            parts = []
            if self.s["allow_say"]:
                parts.append("!zeg <tekst>")
            if self.s["allow_sound"]:
                parts += ["!geluid <naam>", "!geluiden"]
            if self.s["allow_ai"]:
                parts.append("!johan <vraag>")
            if self.s["allow_stop"]:
                parts.append("!stop")
            await self._reply(clid, "Commando's: " + ", ".join(parts))
        elif cmd == "zeg" and self.s["allow_say"]:
            if arg:
                self.info(f"{event.get('from_nick', '?')}: !zeg {arg[:80]}")
                await self.bot.say(arg[:200], source=self.id)
        elif cmd == "geluiden" and self.s["allow_sound"]:
            titles = [r["title"] for r in self.bot.db.list_sounds()]
            await self._reply(clid, "Geluiden: " + (", ".join(titles) if titles else "(geen)"))
        elif cmd == "geluid" and self.s["allow_sound"]:
            needle = arg.lower()
            rows = self.bot.db.list_sounds()
            match = next((r for r in rows if r["title"].lower() == needle), None) or \
                next((r for r in rows if needle and needle in r["title"].lower()), None)
            if match:
                await self.bot.play_sound(match["id"], source=self.id)
            else:
                await self._reply(clid, f"Geen geluid gevonden voor '{arg}'. Typ !geluiden voor de lijst.")
        elif cmd == "johan" and self.s["allow_ai"] and arg:
            client = self.bot.state.clients.get(clid)
            if client is None:
                return
            reason = self.bot.assistant.text_allowed(client.uid)
            if reason:
                await self._reply(clid, f"Johan kan nu niet antwoorden ({reason}).")
                return
            await self.bot.assistant.answer(client, text=arg)
        elif cmd == "stop" and self.s["allow_stop"]:
            await self.bot.player.stop()
            await self.bot.bridge.clear_audio()


BUILTIN = [WelcomeTTS, Goodbye, RandomTTS, RandomSounds, ShutdownAnnouncement, FollowMe, ChatCommands, AfkMover]

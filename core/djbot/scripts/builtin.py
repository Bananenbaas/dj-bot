"""Ingebouwde scripts, overgezet van de SinusBot-scripts die in gebruik waren."""
from __future__ import annotations

import asyncio
import random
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
            help="UID 'default' geldt voor iedereen zonder eigen tekst. %n wordt de naam van de gebruiker.",
            columns=[
                Field("uid", "UID", placeholder="default"),
                Field("message", "Tekst", placeholder="Welkom %n"),
            ],
        ),
        Field("type", "Hoe begroeten", "select", default="tts",
              options=[("tts", "Uitspreken (TTS)"), ("chat", "Privébericht"), ("poke", "Poke")]),
        Field("trigger", "Ook begroeten als iemand naar het kanaal van de bot gaat", "bool", default=True),
    ]

    def message_for(self, uid: str) -> str:
        message = "%n"
        for row in self.s["messages"]:
            if row.get("uid") == "default":
                message = row.get("message") or message
            elif row.get("uid") == uid:
                message = row.get("message") or message
                break
        return message

    async def on_move(self, client, from_channel, to_channel):
        if client.clid == self.bot.state.me or to_channel == 0:
            return
        joined = from_channel == 0
        into_bot_channel = self.s["trigger"] and to_channel == self.bot.state.channel
        if not (joined or into_bot_channel):
            return
        text = self.message_for(client.uid).replace("%n", client.nick)
        if self.s["type"] == "chat":
            await self.bot.chat_client(client.clid, text)
        elif self.s["type"] == "poke":
            await self.bot.poke(client.clid, text)
        else:
            await self.bot.say(text, source=self.id)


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


BUILTIN = [WelcomeTTS, RandomTTS, RandomSounds, ShutdownAnnouncement, FollowMe]

"""Extra scripts: timers, teams en willekeur, weer/Wikipedia, Wist je dat, geplande berichten, peilingen, statistieken."""
from __future__ import annotations

import asyncio
import random
import re
import time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .. import info
from ..db import now_ms
from .base import BBCODE_RE, TEXT_PRIVATE, Command, Field, Script, parse_command
from .builtin import _interval_minutes


def join_names(names: list[str]) -> str:
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " en " + names[-1]


def split_options(value) -> list[str]:
    """'pizza, shoarma of sushi' of een lijst → ['pizza', 'shoarma', 'sushi']."""
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    return [p.strip() for p in re.split(r",|\||\s+of\s+|\s+or\s+", str(value or "")) if p.strip()]


def _num(value, default: float | None = None) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


# --- timers ---

DURATION_RE = re.compile(r"(?:(\d{1,3})[uh])?(?:(\d{1,4})m?)?")
SECONDS_RE = re.compile(r"(\d{1,5})s(?:ec)?")
CLOCK_RE = re.compile(r"([01]?\d|2[0-3])[:.]([0-5]\d)")


def parse_when(token: str, now: datetime) -> datetime | None:
    """'20' / '20m' / '1u30' / '90s' → over zoveel tijd; '21:30' → eerstvolgende keer dat tijdstip.
    now: lokale tijd met tijdzone. Rekenen gebeurt in UTC (anders klopt een duur niet rond de klokwissel)."""
    token = token.lower()
    m = CLOCK_RE.fullmatch(token)
    if m:
        at = now.replace(hour=int(m[1]), minute=int(m[2]), second=0, microsecond=0)
        if at <= now:
            at = (at + timedelta(days=1)).replace(tzinfo=now.tzinfo)
        return at.astimezone(timezone.utc)
    m = SECONDS_RE.fullmatch(token)
    if m:
        secs = int(m[1])
    else:
        m = DURATION_RE.fullmatch(token)
        if not m or not any(m.groups()):
            return None
        secs = int(m[1] or 0) * 3600 + int(m[2] or 0) * 60
    return now.astimezone(timezone.utc) + timedelta(seconds=secs) if secs > 0 else None


def spoken_delay(seconds: float) -> str:
    minutes = round(seconds / 60)
    if seconds < 60:
        return f"{round(seconds)} seconden"
    if minutes < 60:
        return "1 minuut" if minutes == 1 else f"{minutes} minuten"
    h, m = divmod(minutes, 60)
    hours = "1 uur" if h == 1 else f"{h} uur"
    return hours if not m else f"{hours} en {m} minuten"


class Timers(Script):
    id = "timers"
    name = "Timers en herinneringen"
    description = ("Herinneringen op tijd: '!timer 20 pizza', '!timer 21:30 raid', of 'Hé Johan, herinner me over "
                   "tien minuten aan de pizza'. Johan zegt het hardop (als je in zijn kanaal zit) en port je. "
                   "Blijft bewaard bij een herstart; wie offline is, hoort het bij binnenkomst.")
    fields = [
        Field("message", "Wat Johan zegt", default="%n, %t",
              help="%n = naam, %t = de tekst van de timer (zonder tekst: 'je timer is afgelopen')."),
        Field("say", "Hardop zeggen als de persoon in Johans kanaal zit", "bool", default=True),
        Field("poke", "Ook een poke sturen", "bool", default=True),
        Field("max_per_person", "Maximaal aantal timers per persoon", "number", default=5, min=1, max=50),
        Field("max_hours", "Maximale duur (uren)", "number", default=24, min=1, max=168),
    ]
    tools = [
        {"name": "timer",
         "description": "Zet een timer of herinnering voor P1: na een aantal minuten of op een tijdstip zegt Johan het.",
         "parameters": {"type": "OBJECT", "properties": {
             "minuten": {"type": "NUMBER", "description": "Over hoeveel minuten (mag een kommagetal zijn)."},
             "tijdstip": {"type": "STRING", "description": "Of een tijdstip als UU:MM (24-uurs)."},
             "tekst": {"type": "STRING", "description": "Waaraan herinneren, kort (bijv. 'de raid', 'pizza uit de "
                                                     "oven'); leeg bij een gewone timer."},
         }}},
        {"name": "timer_weg", "description": "Zet alle timers en herinneringen van P1 uit."},
    ]
    LATE_MS = 12 * 3600 * 1000  # wie zo lang offline bleef, krijgt de herinnering niet meer

    async def start(self):
        self._firing = asyncio.Lock()
        self.spawn(self._loop())

    def commands(self):
        return ["!timer <minuten of UU:MM> [tekst]", "!timers", "!timer weg"]

    def _tz(self):
        return ZoneInfo(self.bot.cfg.timezone)

    def _mine(self, uid: str) -> list:
        return self.bot.db.query("SELECT * FROM timers WHERE uid = ? ORDER BY due", (uid,))

    def add(self, client, due: datetime, text: str) -> str:
        """Geeft de bevestiging (of waarom het niet kan)."""
        if not client.uid or client.uid.startswith("__"):
            return "Dat lukt niet: ik weet niet wie je bent."
        now = datetime.now(timezone.utc)
        due = due.astimezone(timezone.utc)
        delay = (due - now).total_seconds()
        if delay < 5:
            return "Dat is wel erg snel; kies minstens een paar seconden."
        if delay > int(self.s["max_hours"] or 24) * 3600:
            return f"Zo lang kan niet; maximaal {self.s['max_hours']} uur."
        if len(self._mine(client.uid)) >= int(self.s["max_per_person"] or 5):
            return f"Je hebt al {self.s['max_per_person']} timers lopen. Zet er eerst een uit met !timer weg."
        text = " ".join(text.split())[:150]
        self.bot.db.execute("INSERT INTO timers (uid, nick, due, text, created_at) VALUES (?, ?, ?, ?, ?)",
                            (client.uid, client.nick, int(due.timestamp() * 1000), text, now_ms()))
        local = due.astimezone(self._tz())
        self.info(f"timer voor {client.nick} om {local:%H:%M:%S}: {text or '(geen tekst)'}")
        when = f"om {local.hour}:{local.minute:02d}" if delay >= 3600 else f"over {spoken_delay(delay)}"
        return f"Komt goed, {when} {'herinner ik je eraan: ' + text if text else 'hoor je het van me'}."

    def clear(self, uid: str, which: str = "alles") -> str:
        rows = self._mine(uid)
        if not rows:
            return "Je hebt geen timers lopen."
        if which.isdigit():
            n = int(which)
            if not 1 <= n <= len(rows):
                return f"Timer {n} bestaat niet. Typ !timers voor de lijst."
            self.bot.db.execute("DELETE FROM timers WHERE id = ?", (rows[n - 1]["id"],))
            return f"Timer {n} staat uit."
        self.bot.db.execute("DELETE FROM timers WHERE uid = ?", (uid,))
        return "Al je timers staan uit." if len(rows) > 1 else "Je timer staat uit."

    def listing(self, uid: str) -> str:
        rows = self._mine(uid)
        if not rows:
            return "Je hebt geen timers lopen."
        tz = self._tz()
        return "Je timers: " + "; ".join(
            f"{i}) {datetime.fromtimestamp(r['due'] / 1000, tz):%H:%M} {r['text'] or '(timer)'}"
            for i, r in enumerate(rows, 1))

    async def _deliver(self, row, client) -> None:
        text = row["text"] or "je timer is afgelopen"
        msg = (self.s["message"] or "%n, %t").replace("%t", text)
        self.info(f"timer voor {client.nick}: {text}")
        said = False
        if self.s["say"] and client.channel == self.bot.state.channel:
            said = await self.bot.say(msg.replace("%n", self.bot.spoken_name(client)), source=self.id) is not None
        if self.s["poke"] or not said:
            await self.bot.poke(client.clid, msg.replace("%n", client.nick))

    async def _fire_due(self, uid: str | None = None) -> None:
        async with self._firing:  # de lus en een binnenkomst mogen niet tegelijk dezelfde rijen bezorgen
            await self._fire_due_locked(uid)

    async def _fire_due_locked(self, uid: str | None) -> None:
        now = now_ms()
        rows = self.bot.db.query("SELECT * FROM timers WHERE due <= ? ORDER BY due", (now,))
        online = {c.uid: c for c in self.bot.state.clients.values() if c.uid and c.clid != self.bot.state.me}
        for row in rows:
            if uid is not None and row["uid"] != uid:
                continue
            client = online.get(row["uid"])
            if client is not None and self.bot.state.connected:
                if self.bot.db.execute("DELETE FROM timers WHERE id = ?", (row["id"],)).rowcount == 1:
                    await self._deliver(row, client)
            elif now - row["due"] > self.LATE_MS:
                self.bot.db.execute("DELETE FROM timers WHERE id = ?", (row["id"],))
                self.info(f"timer van {row['nick']} vervallen (niet online): {row['text']}")

    async def _loop(self):
        while True:
            await asyncio.sleep(2)
            await self._fire_due()

    async def on_move(self, client, from_channel, to_channel):
        if from_channel == 0 and to_channel and client.uid:
            await self._fire_due(client.uid)  # gemiste herinneringen bij binnenkomst

    async def on_text(self, event):
        cmd = parse_command(event, self.bot.state.me)
        if cmd is None or cmd.name not in ("timer", "timers") or not self.bot.command_allowed(cmd.uid):
            return
        client = self.bot.state.clients.get(cmd.clid)
        if client is None:
            return
        if cmd.name == "timers":
            await self.bot.chat_client(cmd.clid, self.listing(client.uid))
            return
        first, _, rest = cmd.arg.partition(" ")
        if first.lower() in ("weg", "uit", "stop", "wis"):
            await self.bot.chat_client(cmd.clid, self.clear(client.uid, rest.strip().lower() or "alles"))
            return
        due = parse_when(first, datetime.now(self._tz())) if first else None
        if due is None:
            await self.bot.chat_client(cmd.clid, "Gebruik: !timer 20 pizza, !timer 1u30, !timer 21:30 raid, "
                                                 "!timers of !timer weg")
            return
        await self.bot.chat_client(cmd.clid, self.add(client, due, rest))

    async def run_tool(self, name, args, client):
        if name == "timer_weg":
            return self.clear(client.uid)
        now = datetime.now(self._tz())
        due = None
        clock = str(args.get("tijdstip") or "").strip()
        if clock:
            due = parse_when(clock, now)
        minutes = _num(args.get("minuten"))
        if due is None and minutes and minutes > 0:
            due = datetime.now(timezone.utc) + timedelta(seconds=minutes * 60)
        if due is None:
            return "Hoe lang moet de timer duren?"
        return self.add(client, due, str(args.get("tekst") or ""))


# --- teams en willekeur ---

class TeamsRandom(Script):
    id = "random"
    name = "Teams en willekeur"
    description = ("Teams maken, dobbelen, een muntje opgooien of iets kiezen: !teams 2, !teams 2 verplaats, !samen, "
                   "!dobbel, !dobbel 2d6, !muntje, !kies pizza, shoarma (of zonder opties: een willekeurig persoon). "
                   "Ook via 'Hé Johan, verdeel ons in twee teams'. Verplaatsen vraagt i_client_move_power.")
    fields = [
        Field("channels", "Kanalen voor de teams", "table",
              help="Team 1 gaat naar de eerste rij, team 2 naar de tweede, enz. Leeg = teams alleen noemen.",
              columns=[Field("channel", "Kanaal", "channel"), Field("password", "Wachtwoord (optioneel)")]),
        Field("move_uids", "Wie mag teams verplaatsen en terughalen (UID's, één per regel, leeg = iedereen)", "lines"),
        Field("skip_afk", "Wie AFK is, doet niet mee", "bool", default=True),
        Field("say", "Johan zegt de uitslag hardop (als je in zijn kanaal zit)", "bool", default=True),
    ]
    tools = [
        {"name": "teams",
         "description": "Verdeel de mensen in het kanaal van P1 willekeurig in teams.",
         "parameters": {"type": "OBJECT", "properties": {
             "aantal": {"type": "NUMBER", "description": "Aantal teams (standaard 2)."},
             "verplaatsen": {"type": "BOOLEAN", "description": "Alleen true als gevraagd wordt de teams ook naar "
                                                               "hun kanalen te verplaatsen."},
         }}},
        {"name": "samen", "description": "Haal de teams terug naar het kanaal waar ze gemaakt zijn."},
        {"name": "dobbel", "description": "Gooi met dobbelstenen.",
         "parameters": {"type": "OBJECT", "properties": {
             "dobbelstenen": {"type": "NUMBER", "description": "Hoeveel dobbelstenen (standaard 1)."},
             "zijden": {"type": "NUMBER", "description": "Aantal zijden (standaard 6)."},
         }}},
        {"name": "muntje", "description": "Gooi een muntje op: kop of munt."},
        {"name": "kies", "description": "Kies willekeurig uit opties; zonder opties een willekeurig persoon uit het "
                                        "kanaal.",
         "parameters": {"type": "OBJECT", "properties": {
             "opties": {"type": "STRING", "description": "De keuzes, gescheiden door komma's: 'pizza, shoarma'."},
         }}},
    ]

    async def start(self):
        self._last: dict | None = None  # {"origin": kanaal, "members": [(clid, teamkanaal)]}

    def commands(self):
        return ["!teams <aantal> [verplaats]", "!samen", "!dobbel [2d6]", "!muntje", "!kies a, b, c"]

    def _may_move(self, uid: str) -> bool:
        return not self.s["move_uids"] or uid in self.s["move_uids"]

    def _people(self, channel: int) -> list:
        return [c for c in self.bot.state.clients.values()
                if c.channel == channel and c.clid != self.bot.state.me and not (self.s["skip_afk"] and c.away)]

    async def teams(self, client, count: int, move: bool) -> str:
        channel = client.channel or self.bot.state.channel
        people = self._people(channel)
        count = max(2, min(8, count or 2))
        if len(people) < count:
            return f"Voor {count} teams zijn er te weinig mensen in het kanaal."
        random.shuffle(people)
        teams = [people[i::count] for i in range(count)]
        text = " ".join(f"Team {i}: {join_names([self.bot.spoken_name(c) for c in t])}."
                        for i, t in enumerate(teams, 1))
        self.info(f"teams voor {client.nick}: " + " | ".join(", ".join(c.nick for c in t) for t in teams))
        if not move:
            return text
        targets = [r for r in self.s["channels"] if r.get("channel")]
        if not self._may_move(client.uid):
            return text + " Verplaatsen mag jij niet."
        if len(targets) < count:
            return text + f" Verplaatsen kan niet: er zijn maar {len(targets)} teamkanalen ingesteld."
        members = []
        for team, target in zip(teams, targets):
            for c in team:
                if c.channel != target["channel"]:
                    await self.bot.move_client(c.clid, target["channel"], target.get("password") or "")
                members.append((c.clid, target["channel"]))
        self._last = {"origin": channel, "members": members}
        return text + " Iedereen gaat naar zijn teamkanaal."

    async def together(self, client) -> str:
        if not self._may_move(client.uid):
            return "Terughalen mag jij niet."
        if not self._last:
            return "Er zijn geen teams om terug te halen."
        origin = self._last["origin"]
        password = self.bot.setting("home_password") if origin == self.bot.setting("home_channel") else ""
        moved = 0
        for clid, team_channel in self._last["members"]:
            c = self.bot.state.clients.get(clid)
            if c is not None and c.channel == team_channel:
                await self.bot.move_client(clid, origin, password or "")
                moved += 1
        self._last = None
        return "Iedereen is weer bij elkaar." if moved else "Er zat niemand meer in de teamkanalen."

    @staticmethod
    def dice(count: int = 1, sides: int = 6) -> str:
        count, sides = max(1, min(10, count)), max(2, min(1000, sides))
        rolls = [random.randint(1, sides) for _ in range(count)]
        if count == 1:
            return f"Je gooit {rolls[0]}."
        return f"Je gooit {join_names([str(r) for r in rolls])}, samen {sum(rolls)}."

    @staticmethod
    def coin() -> str:
        return random.choice(["Kop!", "Munt!"])

    def choose(self, client, options: list[str]) -> str:
        options = [o.strip() for o in options if o and o.strip()][:50]
        if not options:
            people = [c for c in self._people(client.channel or self.bot.state.channel)]
            if not people:
                return "Er is niemand om uit te kiezen."
            return f"Ik kies {self.bot.spoken_name(random.choice(people))}."
        return f"Ik kies {random.choice(options)}."

    async def on_text(self, event):
        cmd = parse_command(event, self.bot.state.me)
        if cmd is None or cmd.name not in ("teams", "samen", "dobbel", "muntje", "kies") \
                or not self.bot.command_allowed(cmd.uid):
            return
        client = self.bot.state.clients.get(cmd.clid)
        if client is None:
            return
        words = cmd.arg.lower().split()
        if cmd.name == "teams":
            count = next((int(w) for w in words if w.isdigit()), 2)
            text = await self.teams(client, count, any(w.startswith("verplaats") for w in words))
        elif cmd.name == "samen":
            text = await self.together(client)
        elif cmd.name == "dobbel":
            m = re.fullmatch(r"(\d{1,2})?d(\d{1,4})?", words[0]) if words else None
            if m:
                text = self.dice(int(m[1] or 1), int(m[2] or 6))
            elif words and words[0].isdigit():
                text = self.dice(1, int(words[0][:4]))
            else:
                text = self.dice()
        elif cmd.name == "muntje":
            text = self.coin()
        else:
            text = self.choose(client, split_options(cmd.arg))
        await self.reply(cmd, f"{cmd.nick}: {text}" if not cmd.private else text)
        if self.s["say"] and client.channel == self.bot.state.channel:
            await self.bot.say(text, source=self.id)

    async def run_tool(self, name, args, client):
        if name == "teams":
            return await self.teams(client, int(_num(args.get("aantal"), 2) or 2), bool(args.get("verplaatsen")))
        if name == "samen":
            return await self.together(client)
        if name == "dobbel":
            return self.dice(int(_num(args.get("dobbelstenen"), 1) or 1), int(_num(args.get("zijden"), 6) or 6))
        if name == "muntje":
            return self.coin()
        if name == "kies":
            return self.choose(client, split_options(args.get("opties")))
        raise KeyError(name)


# --- weer en Wikipedia ---

class InfoLookup(Script):
    id = "info"
    name = "Weer en Wikipedia"
    description = ("Actuele info zonder sleutel: het weer via Open-Meteo en korte uitleg via Wikipedia. '!weer', "
                   "'!weer Utrecht morgen', '!wiki Eiffeltoren', of 'Hé Johan, wat voor weer wordt het morgen?'. "
                   "Alleen de plaats of het onderwerp gaat naar die diensten.")
    fields = [
        Field("place", "Standaardplaats voor het weer", placeholder="Utrecht",
              help="Als iemand geen plaats noemt. Leeg = Johan vraagt welke plaats."),
        Field("weather", "Weer", "bool", default=True),
        Field("wiki", "Wikipedia", "bool", default=True),
        Field("wiki_lang", "Taal van Wikipedia", "select", default="nl",
              options=[("nl", "Nederlands"), ("en", "Engels"), ("de", "Duits")]),
    ]
    WEATHER_TOOL = {
        "name": "weer", "info": True,
        "description": "Weerbericht: nu of de verwachting voor een dag (tot een week vooruit).",
        "parameters": {"type": "OBJECT", "properties": {
            "plaats": {"type": "STRING", "description": "Plaats; leeg = de standaardplaats."},
            "dag": {"type": "STRING", "description": "nu, vandaag, morgen, overmorgen of een weekdag."},
        }},
    }
    WIKI_TOOL = {
        "name": "wiki", "info": True,
        "description": "Zoek feiten op in Wikipedia (personen, plaatsen, begrippen, geschiedenis).",
        "parameters": {"type": "OBJECT", "properties": {
            "onderwerp": {"type": "STRING", "description": "Waarover, zo kort mogelijk."},
        }},
    }
    DAYS = {"nu", "vandaag", "morgen", "overmorgen", *info.WEEKDAYS}

    def ai_tools(self):
        return ([self.WEATHER_TOOL] if self.s["weather"] else []) + ([self.WIKI_TOOL] if self.s["wiki"] else [])

    def commands(self):
        return (["!weer [plaats] [morgen]"] if self.s["weather"] else []) + (["!wiki <onderwerp>"] if self.s["wiki"] else [])

    async def weather(self, place: str, day: str) -> str:
        place = place.strip() or (self.s["place"] or "").strip()
        if not place:
            return "Voor welke plaats?"
        try:
            return await asyncio.to_thread(info.weather, place[:80], day[:20], self.bot.cfg.timezone)
        except info.InfoError as exc:
            self.bot.db.log("warning", self.id, f"weer {place}: {exc}")
            return f"Het weer opvragen lukt niet: {exc}."

    async def wiki(self, topic: str) -> str:
        if not topic.strip():
            return "Waarover?"
        try:
            return await asyncio.to_thread(info.wiki, topic[:100], self.s["wiki_lang"] or "nl")
        except info.InfoError as exc:
            self.bot.db.log("warning", self.id, f"wiki {topic[:60]}: {exc}")
            return f"Op Wikipedia vond ik niets: {exc}."

    async def on_text(self, event):
        cmd = parse_command(event, self.bot.state.me)
        if cmd is None or cmd.name not in ("weer", "wiki") or not self.bot.command_allowed(cmd.uid):
            return
        if cmd.name == "weer" and self.s["weather"]:
            words = cmd.arg.split()
            day = words.pop().lower() if words and words[-1].lower() in self.DAYS else ""
            await self.reply(cmd, await self.weather(" ".join(words), day))
        elif cmd.name == "wiki" and self.s["wiki"]:
            await self.reply(cmd, await self.wiki(cmd.arg))

    async def run_tool(self, name, args, client):
        if name == "weer" and self.s["weather"]:
            return await self.weather(str(args.get("plaats") or ""), str(args.get("dag") or ""))
        if name == "wiki" and self.s["wiki"]:
            return await self.wiki(str(args.get("onderwerp") or ""))
        raise KeyError(name)


# --- geplande berichten ---

SCHEDULE_DAYS = [("daily", "Elke dag"), ("weekdays", "Werkdagen"), ("weekend", "Weekend"),
                 ("0", "Maandag"), ("1", "Dinsdag"), ("2", "Woensdag"), ("3", "Donderdag"), ("4", "Vrijdag"),
                 ("5", "Zaterdag"), ("6", "Zondag")]


_SCHEDULE_DONE: set[str] = set()


def day_matches(rule: str, weekday: int) -> bool:
    return rule == "daily" or (rule == "weekdays" and weekday < 5) or (rule == "weekend" and weekday >= 5) \
        or rule == str(weekday)


FACTS_STOCK = 40  # zoveel weetjes hooguit alvast gemaakt (± 0,7 MB per stuk)
FACTS_DAY_TRIES = 4


class Facts(Script):
    id = "facts"
    name = "Wist je dat"
    description = ("Vertelt op willekeurige momenten een weetje uit \"Wist je dat...\" van de Nederlandse Wikipedia "
                   "(5 per dag van het jaar, samen ± 1.800). Een weetje komt pas na een jaar terug.")
    fields = [
        Field("days", "Welke weetjes", "select", default="random",
              options=[("random", "Van een willekeurige dag van het jaar"), ("today", "Alleen die van vandaag")],
              help="Willekeurig geeft de meeste afwisseling. Van vandaag zijn er 5; daarna zegt Johan die dag niets meer."),
        Field("min_minutes", "Minimaal aantal minuten ertussen", "number", default=30, min=1, max=1440),
        Field("max_minutes", "Maximaal aantal minuten ertussen", "number", default=45, min=1, max=1440),
        Field("only_with_listeners", "Alleen als er iemand in het kanaal van de bot is", "bool", default=True),
        Field("night_fill", "'s Nachts alvast weetjes maken met de Gemini-stem", "bool", default=False,
              help=f"Van 00:00 tot de daglimiet van Google opnieuw begint (meestal 09:00) maakt Johan zonder publiek alvast "
                   f"weetjes met wat er van de limiet over is, zonder iets te zeggen. Overdag vertelt hij die eerst, en "
                   f"dan kosten ze niets. Na het vertellen gooit hij ze weg. Hooguit {FACTS_STOCK} op voorraad. "
                   f"Alleen bij spraakmotor Gemini."),
    ]

    async def start(self):
        self._empty_day: date | None = None
        self.spawn(self._loop())

    def _today(self) -> date:
        return datetime.now(ZoneInfo(self.bot.cfg.timezone)).date()

    async def _of_day(self, day: date) -> list[str]:
        texts = await asyncio.to_thread(info.facts, day.day, day.month)
        self.bot.db.add_facts(texts)
        return self.bot.db.unsaid_facts(texts)

    async def _fresh(self, ready: bool | None = None) -> str | None:
        """Een nog niet verteld weetje. ready=True/False: alleen wat wel/niet al met de Gemini-stem bewaard is."""
        days = [self._today()] if self.s["days"] == "today" else \
            [date(2024, 1, 1) + timedelta(days=random.randrange(366)) for _ in range(FACTS_DAY_TRIES)]  # 2024: ook 29 feb
        for day in days:
            texts = await self._of_day(day)
            if ready is not None:
                texts = [t for t in texts if self.bot.voice_cached(t) == ready]
            if texts:
                return random.choice(texts)
        return None

    def _stock(self) -> list[str]:
        return [t for t in self.bot.db.unsaid_facts() if self.bot.voice_cached(t)]

    async def _pick(self) -> str | None:
        if self.s["days"] == "today":
            return await self._fresh(True) or await self._fresh()
        stock = self._stock()
        return random.choice(stock) if stock else await self._fresh()

    async def _tell(self) -> None:
        text = await self._pick()
        if not text:
            if self._empty_day != self._today():
                self._empty_day = self._today()
                self.info("geen nieuw weetje gevonden" if self.s["days"] == "random"
                          else "alle weetjes van vandaag zijn al verteld")
            return
        if not await self.bot.wait_quiet(self.id):
            return
        if (self.s["only_with_listeners"] and not self.bot.has_listeners()) or \
                not await self.bot.say(text, source=self.id):
            self.bot.release_ambient()
            return
        self.bot.db.fact_said(text)
        self.bot.forget_voice(text)

    async def _prefill(self) -> None:
        if len(self._stock()) >= FACTS_STOCK or not self.bot.voice_fillable():
            return  # voorraad vol, of de Gemini-stem kan nu niet (geen Gemini, limiet op)
        text = await self._fresh(False)
        if text and await self.bot.prefill_voice(text, self.id):
            self.info(f"weetje alvast gemaakt (voorraad: {len(self._stock())})")

    async def _loop(self):
        lo, hi = _interval_minutes(self.s["min_minutes"], self.s["max_minutes"], 30, 45)
        while True:
            minutes = random.randint(lo, hi)
            self.info(f"volgend weetje over {minutes} minuten")
            await asyncio.sleep(minutes * 60)
            try:
                if not self.s["only_with_listeners"] or self.bot.has_listeners():
                    await self._tell()
                elif self.s["night_fill"] and self.bot.fill_window():
                    await self._prefill()
            except info.InfoError as exc:
                self.bot.db.log("warning", self.id, f"Wikipedia niet bereikbaar: {exc}")


class Scheduled(Script):
    id = "schedule"
    name = "Geplande berichten"
    description = "Vaste momenten met een tekst en/of geluid, bijvoorbeeld elke vrijdag om 20:00 'Het is weekend!'."
    fields = [
        Field("items", "Berichten", "table",
              help="Geluid: de naam zoals bij Geluiden (optioneel). Eerst het geluid, dan de tekst.",
              columns=[
                  Field("days", "Wanneer", "select", default="daily", options=SCHEDULE_DAYS),
                  Field("time", "Tijd", "time"),
                  Field("text", "Tekst", placeholder="Het is weekend!"),
                  Field("sound", "Geluid", placeholder="naam van een geluid"),
              ]),
        Field("only_with_listeners", "Alleen als er iemand in het kanaal van de bot is", "bool", default=True),
    ]

    async def start(self):
        self._order = asyncio.Lock()  # twee regels op dezelfde tijd: na elkaar, niet door elkaar
        self.spawn(self._loop())

    def _sound(self, title: str) -> str | None:
        title = title.strip().lower()
        row = next((r for r in self.bot.db.list_sounds() if r["title"].lower() == title), None)
        return row["id"] if row else None

    async def _run(self, row: dict) -> None:
        if self.s["only_with_listeners"] and not self.bot.has_listeners():
            return
        async with self._order:
            sound = (row.get("sound") or "").strip()
            if sound:
                sid = self._sound(sound)
                if sid:
                    await self.bot.play_sound(sid, source=self.id)
                else:
                    self.bot.db.log("warning", self.id, f"geluid '{sound}' niet gevonden")
            if (row.get("text") or "").strip():
                await self.bot.say(row["text"], source=self.id)

    @classmethod
    def validate(cls, settings: dict) -> dict[str, str]:
        if any(not r.get("time") for r in settings.get("items") or []):
            return {"items": "elke regel heeft een tijd nodig"}
        return {}

    async def _loop(self):
        tz = ZoneInfo(self.bot.cfg.timezone)
        done = _SCHEDULE_DONE  # buiten de instantie: opslaan binnen dezelfde minuut mag niet opnieuw afgaan
        while True:
            now = datetime.now(tz)
            hm = now.strftime("%H:%M")
            for i, row in enumerate(self.s["items"]):
                stamp = f"{now.date()}_{i}_{hm}"
                if row.get("time") == hm and day_matches(row.get("days") or "daily", now.weekday()) \
                        and stamp not in done:
                    done.add(stamp)
                    self.spawn(self._run(row))
            for stamp in [s for s in done if not s.startswith(str(now.date()))]:
                done.discard(stamp)
            await asyncio.sleep(20)


# --- peilingen ---

class Poll(Script):
    id = "poll"
    name = "Peilingen"
    description = ("Snelle peiling in de kanaalchat: '!poll Wat spelen we? | CS | Rust | Tarkov' (zonder opties: ja/nee). "
                   "Stemmen met '!stem 2' of alleen het nummer, ook via een privébericht. Johan zegt de uitslag.")
    fields = [
        Field("duration", "Duur (seconden)", "number", default=60, min=10, max=3600),
        Field("say", "Johan leest de vraag en de uitslag voor", "bool", default=True),
        Field("uids", "Wie mag een peiling starten (UID's, één per regel, leeg = iedereen)", "lines"),
    ]
    tools = [{
        "name": "peiling", "description": "Start een peiling in de kanaalchat met een vraag en de keuzes die "
                                          "genoemd worden; mensen stemmen door te typen.",
        "parameters": {"type": "OBJECT", "properties": {
            "keuzes": {"type": "STRING", "description": "De genoemde keuzes van de peiling, gescheiden door komma's: "
                                                        "'pizza, shoarma'. Alleen leeg bij een ja/nee-vraag."},
            "vraag": {"type": "STRING", "description": "De vraag."},
        }},
    }]
    NUMBERS = ["één", "twee", "drie", "vier", "vijf", "zes", "zeven", "acht"]

    async def start(self):
        self._poll: dict | None = None

    async def stop(self):
        if self._poll:  # bij opslaan of uitzetten niet stil laten verdwijnen
            self._poll["task"].cancel()
            await self.finish()
        await super().stop()

    def commands(self):
        return ["!poll vraag | optie | optie", "!stem <nummer>"]

    def claims_text(self, msg):
        return self._valid_vote(msg.strip()) is not None

    def _valid_vote(self, raw: str) -> int | None:
        if self._poll and raw.isdigit() and 1 <= int(raw) <= len(self._poll["options"]):
            return int(raw) - 1
        return None

    def begin(self, client, question: str, options: list[str], announce: bool = True) -> str:
        if self._poll:
            return "Er loopt al een peiling."
        if self.s["uids"] and client.uid not in self.s["uids"]:
            return "Jij mag geen peiling starten."
        question = " ".join(question.split())[:200]
        options = [" ".join(o.split())[:60] for o in options if o and o.strip()][:8] or ["Ja", "Nee"]
        if not question or len(options) < 2:
            return "Een peiling heeft een vraag en minstens twee keuzes nodig."
        secs = int(self.s["duration"] or 60)
        self._poll = {"question": question, "options": options, "votes": {}, "starter": client.uid}
        self._poll["task"] = self.spawn(self._close_after(secs))
        listing = "  ".join(f"[b]{i}[/b]) {o}" for i, o in enumerate(options, 1))
        self.spawn(self.bot.bridge.command(
            "chanmsg", f"[b]Peiling:[/b] {question}  {listing}  — stem met het nummer ({secs} s)"))
        self.info(f"peiling van {client.nick}: {question} ({', '.join(options)})")
        ask = question if question[-1] in "?!." else question + "?"
        spoken = f"Peiling: {ask} " + " ".join(f"{self.NUMBERS[i].capitalize()}: {o}." for i, o in enumerate(options)) + \
            " Stem in de chat met het nummer."
        if announce and self.s["say"]:
            self.spawn(self.bot.say(spoken, source=self.id))
        return spoken

    async def _close_after(self, secs: int) -> None:
        await asyncio.sleep(secs)
        await self.finish()

    async def finish(self) -> None:
        poll, self._poll = self._poll, None
        if not poll:
            return
        counts = [0] * len(poll["options"])
        for idx in poll["votes"].values():
            counts[idx] += 1
        parts = [f"{o}: {n} {'stem' if n == 1 else 'stemmen'}" for o, n in zip(poll["options"], counts)]
        top = max(counts)
        winners = [o for o, n in zip(poll["options"], counts) if n == top]
        if top == 0:
            verdict = "Niemand heeft gestemd."
        elif len(winners) > 1:
            verdict = f"Gelijkspel tussen {join_names(winners)}."
        else:
            verdict = f"{winners[0]} wint."
        await self.bot.bridge.command("chanmsg", f"[b]Uitslag:[/b] {poll['question']}  " + ", ".join(parts) +
                                      f". {verdict}")
        self.info(f"uitslag: {', '.join(parts)}. {verdict}")
        if self.s["say"]:
            await self.bot.say(f"Uitslag van de peiling. {'. '.join(parts)}. {verdict}", source=self.id)

    async def on_text(self, event):
        cmd = parse_command(event, self.bot.state.me)
        if cmd is None:
            raw = BBCODE_RE.sub("", str(event.get("msg", ""))).strip()
            idx = self._valid_vote(raw)
            clid = int(event.get("from", 0))
            if idx is not None and clid and clid != self.bot.state.me:
                self._vote(Command(clid, str(event.get("from_uid", "")), str(event.get("from_nick", "")), "stem",
                                   raw, int(event.get("mode", 0)) == TEXT_PRIVATE), idx)
            return
        if cmd.name == "poll":
            client = self.bot.state.clients.get(cmd.clid)
            if client is None or not self.bot.command_allowed(cmd.uid):
                return
            if cmd.arg.lower() in ("stop", "einde", "klaar"):
                if self._poll and (cmd.uid == self._poll["starter"] or not self.s["uids"] or cmd.uid in self.s["uids"]):
                    self._poll["task"].cancel()
                    await self.finish()
                return
            parts = [p.strip() for p in cmd.arg.split("|")]
            msg = self.begin(client, parts[0], parts[1:])
            if not msg.startswith("Peiling:"):
                await self.reply(cmd, msg)
        elif cmd.name == "stem":
            idx = self._valid_vote(cmd.arg.strip())
            if idx is None:
                await self.bot.chat_client(cmd.clid, "Er loopt geen peiling, of dat nummer bestaat niet.")
            else:
                self._vote(cmd, idx)

    def _vote(self, cmd: Command, idx: int) -> None:
        if self._poll and cmd.uid:
            self._poll["votes"][cmd.uid] = idx
            if cmd.private:
                self.spawn(self.bot.chat_client(cmd.clid, f"Gestemd op {self._poll['options'][idx]}."))

    async def run_tool(self, name, args, client):
        return self.begin(client, str(args.get("vraag") or ""), split_options(args.get("keuzes") or args.get("opties")),
                          announce=False)


# --- statistieken ---

STAT_KINDS = ("join", "afk", "wake", "ai")


class Stats(Script):
    id = "stats"
    name = "Statistieken"
    description = ("Houdt per persoon bij hoe lang iemand online is (en hoeveel daarvan AFK), hoe vaak iemand "
                   "binnenkomt, AFK gaat, 'Hé Johan' zegt en de AI gebruikt. Te zien onder Statistieken.")
    fields = [
        Field("keep_days", "Bewaren (dagen)", "number", default=180, min=7, max=730,
              help="Oudere gegevens worden elke dag opgeruimd."),
        Field("exclude", "Niet meetellen: UID's (één per regel, bijv. andere bots)", "lines"),
    ]
    SAMPLE_S = 60

    async def start(self):
        self.spawn(self._loop())

    def _day(self) -> str:
        return datetime.now(ZoneInfo(self.bot.cfg.timezone)).date().isoformat()

    def _counted(self, uid: str) -> bool:
        return bool(uid) and uid not in self.s["exclude"]

    def count(self, uid: str, kind: str) -> None:
        if kind in STAT_KINDS and self._counted(uid):
            self.bot.db.execute(
                "INSERT INTO stats_events (day, uid, kind, count) VALUES (?, ?, ?, 1) "
                "ON CONFLICT(day, uid, kind) DO UPDATE SET count = count + 1", (self._day(), uid, kind))

    def sample(self, seconds: int) -> None:
        if not self.bot.state.connected:
            return
        day = self._day()
        for c in list(self.bot.state.clients.values()):
            if c.clid != self.bot.state.me and self._counted(c.uid):
                self.bot.db.execute(
                    "INSERT INTO stats_presence (day, uid, seconds, afk_seconds) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(day, uid) DO UPDATE SET seconds = seconds + excluded.seconds, "
                    "afk_seconds = afk_seconds + excluded.afk_seconds",
                    (day, c.uid, seconds, seconds if c.away else 0))

    def cleanup(self) -> None:
        cutoff = (datetime.now(ZoneInfo(self.bot.cfg.timezone)).date()
                  - timedelta(days=int(self.s["keep_days"] or 180))).isoformat()
        self.bot.db.execute("DELETE FROM stats_presence WHERE day < ?", (cutoff,))
        self.bot.db.execute("DELETE FROM stats_events WHERE day < ?", (cutoff,))

    async def _loop(self):
        last_cleanup = ""
        nxt = time.monotonic()
        while True:
            nxt += self.SAMPLE_S
            await asyncio.sleep(max(0.0, nxt - time.monotonic()))
            self.sample(self.SAMPLE_S)
            if self._day() != last_cleanup:
                last_cleanup = self._day()
                self.cleanup()


EXTRA = [Timers, TeamsRandom, InfoLookup, Facts, Scheduled, Poll, Stats]

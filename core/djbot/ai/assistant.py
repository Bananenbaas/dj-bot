"""De AI-assistent: "Hé Johan" → (audio) → taalmodel → gesproken antwoord."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections import deque
from datetime import datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from . import gemini
from .live import LiveSession
from .listener import Detection, Listener, to_16k, wav_bytes
from .stt import LocalSTT

if TYPE_CHECKING:
    from ..runtime import Bot

log = logging.getLogger("djbot.ai")

DEFAULT_PERSONA = (
    "Je bent Johan, de huis-DJ en vaste bot op deze TeamSpeak-server. Je bent gezellig, "
    "een beetje droog-grappig en behulpzaam. Mensen spreken je aan met 'Hé Johan'."
)

AI_DEFAULTS = {
    "ai_enabled": False,
    "ai_model": "gemini-flash-lite-latest",
    "ai_fallback_model": "gemini-3.1-flash-lite",
    "ai_text_model": "gemma-4-26b-a4b-it",
    "ai_persona": DEFAULT_PERSONA,
    "ai_wake_words": ["johan"],
    "ai_ack": "Ja?",
    "ai_max_sentences": 3,
    "ai_chat_reply": False,
    "ai_private_chat": False,
    "ai_user_cooldown": 5,
    "ai_daily_limit": 200,
    "ai_allowed_uids": [],
    "ai_diag_uids": [],
    "ai_mode": "qa",
    "ai_live_model": "gemini-3.8-live",
    "ai_live_voice": "Orus",
    "ai_live_idle": 15,
    "ai_live_pause": 800,
    "ai_share_names": True,
    "ai_memory": True,
    "ai_stop_mute": 0,  # minuten na "stop" geen reactie op vragen
}

HISTORY_TURNS = 6
ENGAGED_GUARD_S = 120  # max. zolang een vraag in behandeling is
ENGAGED_AFTER_S = 20  # na het antwoord nog even geen opvulling (vervolgvraag)
HISTORY_TTL_S = 300
DAYS = ["maandag", "dinsdag", "woensdag", "donderdag", "vrijdag", "zaterdag", "zondag"]
MONTHS = ["januari", "februari", "maart", "april", "mei", "juni", "juli", "augustus", "september",
          "oktober", "november", "december"]


def api_key() -> str:
    return os.environ.get("GEMINI_API_KEY", "").strip()


class Assistant:
    def __init__(self, bot: "Bot"):
        self.bot = bot
        self.stt = LocalSTT(bot.cfg.data_dir / "models")
        self.listener = Listener(self.stt, self._on_detection, self._may_listen, self._diagnose)
        # (tijd, vraag, antwoord, uid van wie het vroeg): de uid om iemand met privacy eruit te kunnen halen.
        self.history: deque[tuple[float, dict, dict, str]] = deque(maxlen=HISTORY_TURNS)
        self.chat_history: dict[str, deque[tuple[float, dict, dict, str]]] = {}  # per UID, voor privéchat
        self.last_use: dict[str, float] = {}
        self._busy = asyncio.Lock()
        self.last_error: tuple[float, str] | None = None
        self.live: LiveSession | None = None
        self._engaged_until = 0.0  # monotonic: tot dan geldt Johan als in gesprek (vraag in behandeling)
        self.stopped_at = float("-inf")  # monotonic: laatste "stop"; AI-spraak die daarvóór begon, vervalt
        self._muted_until = 0.0
        self.listener.route_voice = self._route_voice
        self.listener.route_end = self._route_end

    def setting(self, key: str):
        return self.bot.db.get_setting(key, AI_DEFAULTS[key])

    # --- functies (uit scripts die aan staan) ---

    def tools(self) -> list[tuple]:
        """(script, spec) voor elke functie van een script dat aan staat."""
        return [(script, spec) for script in list(self.bot.scripts.values()) for spec in script.ai_tools()]

    def _tool_specs(self) -> list[dict]:
        return [spec for _, spec in self.tools()]

    def _tool_rules(self, specs: list[dict], live: bool = False) -> str:
        if not specs:
            return ""
        lines = []
        for spec in specs:
            params = ", ".join(((spec.get("parameters") or {}).get("properties") or {}).keys())
            lines.append(f"  - {spec['name']}({params}): {spec['description']}")
        how = ("Gebruik een functie als iemand vraagt om iets wat een functie doet; verzin zelf geen uitkomst "
               "(dobbelen, teams, weer: dat doet de functie).") if live else (
            "'tool': vul 'name' alleen met een functie als iemand vraagt om iets wat die functie doet, met "
            "alleen de velden van die functie; anders 'geen'. Bij een functie mag 'answer' leeg blijven: Johan "
            "zegt dan zelf het resultaat. Verzin geen uitkomst (dobbelen, teams, weer) in 'answer'.")
        return f"- {how} Functies:\n" + "\n".join(lines) + "\n"

    def _internet_rule(self, specs: list[dict]) -> str:
        if any(spec.get("info") for spec in specs):
            return ("- Actuele gegevens (weer, feiten) heb je alleen via de functies; zonder functie heb je geen "
                    "internet. Zeg dat eerlijk als het nodig is.\n")
        return "- Je hebt geen toegang tot internet of actuele gegevens; zeg dat eerlijk als het nodig is.\n"

    async def run_tool(self, name: str, args: dict, client) -> str:
        """Voert een functie uit en geeft het resultaat als tekst (ook bij een fout)."""
        args = args if isinstance(args, dict) else {}
        for script, spec in self.tools():
            if spec["name"] != name:
                continue
            try:
                out = await script.run_tool(name, args, client)
            except Exception as exc:
                log.exception("tool %s failed", name)
                self.bot.db.log("error", "ai", f"functie {name} mislukt: {exc!r}")
                return "Dat lukte niet."
            self.bot.db.log("info", "ai", f"functie {name} voor {client.nick} "
                                          f"{json.dumps(args, ensure_ascii=False)[:150]} → {out[:200]}")
            return out
        return "Die functie staat uit."

    async def _tool_result(self, key: str, client, result: dict, sentences: int) -> str:
        """Het antwoord na een functie: bij info-functies maakt het taalmodel er zelf een zin van."""
        tool = result["tool"]
        spec = next((sp for sp in self._tool_specs() if sp["name"] == tool["name"]), None)
        out = await self.run_tool(tool["name"], tool["args"], client)
        if spec is None or not spec.get("info"):
            return out
        # Een eigen, korte opdracht: met de gewone prompt (en 'geen internet') negeerde het Lite-model de gegevens.
        system = (f"{self.setting('ai_persona')}\n\nRegels:\n"
                  "- Je krijgt een vraag en actuele gegevens die zojuist voor je zijn opgezocht. Beantwoord de vraag "
                  "met die gegevens; die zijn juist en actueel.\n"
                  f"- 'heard' is de vraag, 'addressed' is true, 'answer' is je antwoord: spreektaal, maximaal "
                  f"{sentences} korte zinnen, geen markdown, getallen zo dat ze goed uitgesproken worden.\n")
        self._count()  # tweede aanroep telt ook mee voor de daglimiet
        prompt = (f"Vraag van {self.bot.spoken_name(client)}: {result['heard']}\n"
                  f"Opgezochte gegevens ({tool['name']}): {out}")
        try:
            follow = await self._call_chain(
                self._models(True), lambda model: gemini.ask(key, model, system, [], prompt, None, timeout=25))
        except gemini.LLMError as exc:
            self.bot.db.log("warning", "ai", f"antwoord na {tool['name']} mislukt: {exc}")
            return out
        return follow["answer"] or out

    def _known_tool(self, result: dict) -> bool:
        tool = result.get("tool")
        return bool(tool) and any(sp["name"] == tool["name"] for sp in self._tool_specs())

    async def start(self) -> None:
        self.listener.start()
        await self.apply_settings()

    async def apply_settings(self) -> None:
        enabled = bool(self.setting("ai_enabled")) and bool(api_key())
        # configure() leegt de sprekers, zodat een gewijzigde UID-lijst direct geldt.
        self.listener.configure(False, [])
        self.listener.configure(enabled, self.setting("ai_wake_words"))
        if not enabled or self.setting("ai_mode") != "live":
            await self.stop_live()
        # Kortere (of geen) rustpauze ingesteld: een lopende pauze niet langer laten duren dan de nieuwe.
        self._muted_until = min(self._muted_until, self.stopped_at + int(self.setting("ai_stop_mute") or 0) * 60)
        if enabled and not self.stt.ready:
            await asyncio.to_thread(self.stt.load)

    def _diagnose(self, clid: int, duration: float, heard: str, outcome: str) -> None:
        """Alleen voor UID's met diagnose aan: wat het lokale model verstond (voor tests)."""
        client = self.bot.state.clients.get(clid)
        if client is None or client.uid not in self.setting("ai_diag_uids") or client.uid in self.bot.privacy:
            return
        self.bot.db.log("info", "diagnose", f"{client.nick} ({duration:.1f} s): \"{heard or '(niets)'}\" → {outcome}")

    def text_allowed(self, uid: str) -> str | None:
        """Voor getypte vragen (!johan): AI aan, sleutel aanwezig en binnen de limieten."""
        if not self.setting("ai_enabled"):
            return "AI staat uit"
        if not api_key():
            return "geen sleutel"
        return self._allowed(uid)

    def _may_listen(self, clid: int) -> bool:
        client = self.bot.state.clients.get(clid)
        allowed = self.setting("ai_allowed_uids")
        return client is not None and client.uid not in self.bot.privacy and (not allowed or client.uid in allowed)

    # --- limieten ---

    def _usage(self) -> dict:
        today = datetime.now(ZoneInfo(self.bot.cfg.timezone)).date().isoformat()
        usage = self.bot.db.get_setting("ai_usage", {})
        return usage if usage.get("date") == today else {"date": today, "count": 0}

    def usage_today(self) -> int:
        return self._usage()["count"]

    def _count(self) -> None:
        usage = self._usage()
        usage["count"] += 1
        self.bot.db.set_setting("ai_usage", usage)

    def _allowed(self, uid: str) -> str | None:
        allowed = self.setting("ai_allowed_uids")
        if allowed and uid not in allowed:
            return "niet op de lijst"
        limit = int(self.setting("ai_daily_limit") or 0)
        if limit and self.usage_today() >= limit:
            return "daglimiet bereikt"
        if time.monotonic() - self.last_use.get(uid, 0) < int(self.setting("ai_user_cooldown") or 0):
            return "te snel na vorige vraag"
        return None

    # --- prompt ---

    def _people(self, speaker) -> tuple[str, dict[str, str]]:
        """Personen-context met korte id's; UID's zelf gaan niet naar het taalmodel."""
        people = [speaker]
        if self.setting("ai_share_names"):
            # Wie privacy aan heeft, wordt niet aan de AI genoemd.
            people += [c for c in self.bot.listeners() if c.clid != speaker.clid and c.uid not in self.bot.privacy]
        ids: dict[str, str] = {}
        lines = []
        for i, client in enumerate(people, 1):
            pid = f"P{i}"
            ids[pid] = client.uid
            line = f"- {pid}: {self.bot.spoken_name(client)}"
            if self.setting("ai_memory") and client.uid:
                facts = [m["fact"] for m in self.bot.db.memories(client.uid)]
                if facts:
                    line += " — je weet: " + "; ".join(facts)
            lines.append(line)
        return "\n".join(lines), ids

    def _system(self, speaker, people_text: str = "") -> str:
        nick = self.bot.spoken_name(speaker)
        specs = self._tool_specs()
        now = datetime.now(ZoneInfo(self.bot.cfg.timezone))
        stamp = f"{DAYS[now.weekday()]} {now.day} {MONTHS[now.month - 1]} {now.year}, {now:%H:%M}"
        n = int(self.setting("ai_max_sentences") or 3)
        return (
            f"{self.setting('ai_persona')}\n\n"
            "Regels:\n"
            f"- Je krijgt een audiofragment van {nick} uit een TeamSpeak-kanaal. Het begint meestal met het "
            "wekwoord ('Hé Johan'); dat hoort niet bij de vraag.\n"
            "- 'heard': letterlijke transcriptie van wat er gevraagd of gezegd wordt, zonder wekwoord.\n"
            "- 'addressed': alleen true als de spreker Johan bij naam aanspreekt, of als het bericht als "
            "vervolgvraag is gemarkeerd. False als het wekwoord ontbreekt, als het over iemand anders gaat of als "
            "er geen verstaanbare vraag is; laat 'answer' dan leeg.\n"
            f"- 'answer': wat Johan hardop zegt. Spreektaal, maximaal {n} korte zinnen, in het Nederlands "
            "tenzij in een andere taal gevraagd. Geen markdown, emoji, opsommingen of links; schrijf getallen "
            "en afkortingen zo dat ze goed uitgesproken worden, en noem tijden zoals in gewone spreektaal "
            "(bijvoorbeeld 'tien over acht').\n"
            + self._internet_rule(specs)
            + "- Je kunt geen muziek of liedjes afspelen; beloof dat dus ook niet.\n"
            + self._tool_rules(specs)
            + "- Spreek mensen aan met de naam uit de lijst hieronder; die is zo geschreven dat hij goed "
            "uitgesproken wordt.\n"
            + ("- 'remember': vul dit alleen als iemand je expliciet vraagt iets te onthouden ('onthoud dat ...'), "
               "met het id van de persoon over wie het gaat en een kort feit. Bevestig dan in 'answer'.\n"
               if self.setting("ai_memory") else "- Je onthoudt niets over mensen; laat 'remember' leeg.\n")
            + f"- Het is nu {stamp} (Nederlandse tijd).\n\n"
            f"Mensen in het kanaal (P1 stelt de vraag):\n{people_text}"
        )

    def _history(self, turns=None) -> list[dict]:
        cutoff = time.monotonic() - HISTORY_TTL_S
        out = []
        for ts, user, model, _uid in (self.history if turns is None else turns):
            if ts >= cutoff:
                out += [user, model]
        return out

    # --- privéchat ---

    def _chat_system(self, speaker, people_text: str) -> str:
        specs = self._tool_specs()
        now = datetime.now(ZoneInfo(self.bot.cfg.timezone))
        stamp = f"{DAYS[now.weekday()]} {now.day} {MONTHS[now.month - 1]} {now.year}, {now:%H:%M}"
        return (
            f"{self.setting('ai_persona')}\n\n"
            "Regels:\n"
            f"- Je chat via privéberichten in TeamSpeak met P1 ({self.bot.spoken_name(speaker)}). Elk bericht is "
            "voor jou bedoeld: 'heard' is het bericht, 'addressed' is altijd true.\n"
            "- 'answer': je getypte antwoord. Kort en in spreektaal (hooguit vier zinnen), Nederlands tenzij in een "
            "andere taal geschreven. Geen markdown of opsommingen.\n"
            + self._internet_rule(specs)
            + "- Je kunt geen muziek of liedjes afspelen; beloof dat dus ook niet.\n"
            + self._tool_rules(specs)
            + ("- 'remember': vul dit alleen als iemand je expliciet vraagt iets te onthouden ('onthoud dat ...'), "
               "met het id van de persoon over wie het gaat en een kort feit. Bevestig dat in 'answer'.\n"
               if self.setting("ai_memory") else "- Je onthoudt niets over mensen; laat 'remember' leeg.\n")
            + f"- Het is nu {stamp} (Nederlandse tijd).\n\n"
            f"Mensen (P1 is je chatpartner):\n{people_text}"
        )

    def _chat_allowed(self, uid: str) -> str | None:
        """Als text_allowed, maar zonder wachttijd: in een chat volgen berichten elkaar snel op."""
        if not self.setting("ai_enabled"):
            return "AI staat uit"
        if not api_key():
            return "geen sleutel"
        allowed = self.setting("ai_allowed_uids")
        if allowed and uid not in allowed:
            return "niet op de lijst"
        limit = int(self.setting("ai_daily_limit") or 0)
        if limit and self.usage_today() >= limit:
            return "daglimiet bereikt"
        return None

    async def chat(self, client, text: str) -> str | None:
        """Privébericht beantwoorden. Geeft het antwoord, of None als er niets terug moet."""
        if not self.setting("ai_private_chat") or not client.uid:
            return None
        reason = self._chat_allowed(client.uid)
        if reason:
            return f"Ik kan nu niet antwoorden ({reason})."
        key = api_key()
        self._count()
        turns = self.chat_history.setdefault(client.uid, deque(maxlen=HISTORY_TURNS))
        people_text, ids = self._people(client)
        prompt = f"Privébericht van P1 ({self.bot.spoken_name(client)}): {text}"
        history = self._history(turns)
        system = self._chat_system(client, people_text)
        schema = gemini.response_schema(self._tool_specs())
        started = time.monotonic()
        try:
            result = await self._call_chain(
                self._models(True),
                lambda model: gemini.ask(key, model, system, history, prompt, None, timeout=25, schema=schema),
            )
        except gemini.LLMError as exc:
            log.warning("chat failed: %s", exc)
            self.bot.db.log("error", "ai", f"chat: {exc}")
            self.last_error = (time.time(), str(exc))
            return "Sorry, ik heb even te veel vragen gehad." if exc.status == 429 else "Sorry, dat lukt nu even niet."
        self.bot.stat(client.uid, "ai")
        if self._known_tool(result):
            result["answer"] = await self._tool_result(key, client, result, 4)
        answer = " ".join(str(result.get("answer") or "").split())[:900]
        if not answer:
            return None
        self.bot.db.log("info", "ai", f"chat {client.nick}: {text[:200]} → {answer[:300]} "
                                      f"({time.monotonic() - started:.1f} s)")
        if self.setting("ai_memory"):
            for item in result.get("remember") or []:
                uid = ids.get(item["who"])
                if uid and not uid.startswith("__") and self.bot.db.add_memory(uid, item["fact"], "ai"):
                    self.bot.db.log("info", "ai", f"onthouden over {item['who']}: {item['fact'][:150]}")
        turns.append((
            time.monotonic(),
            {"role": "user", "parts": [{"text": prompt}]},
            {"role": "model", "parts": [{"text": json.dumps(
                {"heard": text, "addressed": True, "answer": answer}, ensure_ascii=False)}]},
            client.uid,
        ))
        return answer

    # --- verwerking ---

    # --- gespreksmodus (Live) ---

    def _route_voice(self, clid: int, pcm48: bytes) -> bool:
        live = self.live
        if live is not None and live.active and live.clid == clid:
            live.feed(pcm48)
            return True
        return False

    def _route_end(self, clid: int) -> bool:
        live = self.live
        if live is not None and live.active and live.clid == clid:
            live.end_of_speech()
            return True
        return False

    def _live_system(self, speaker, people_text: str) -> str:
        specs = self._tool_specs()
        now = datetime.now(ZoneInfo(self.bot.cfg.timezone))
        stamp = f"{DAYS[now.weekday()]} {now.day} {MONTHS[now.month - 1]} {now.year}, {now:%H:%M}"
        n = int(self.setting("ai_max_sentences") or 3)
        return (
            f"{self.setting('ai_persona')}\n\n"
            "Regels:\n"
            f"- Je voert een gesproken gesprek in een TeamSpeak-kanaal met P1 ({self.bot.spoken_name(speaker)}). "
            "Het begint met 'Hé Johan'. Zegt iemand alleen 'Hé Johan', vraag dan kort wat er is.\n"
            f"- Praat Nederlands tenzij in een andere taal gevraagd; spreektaal, maximaal {n} korte zinnen per beurt.\n"
            "- Je kunt geen muziek of liedjes afspelen; beloof dat ook niet.\n"
            + self._internet_rule(specs)
            + self._tool_rules(specs, live=True)
            + "- Spreek mensen aan met de naam uit de lijst hieronder.\n"
            + "- Wil P1 dat je stopt, stil bent of je mond houdt, gebruik dan meteen de functie 'stop' en zeg niets meer.\n"
            + ("- Vraagt iemand je iets te onthouden ('onthoud dat ...'), gebruik dan de functie 'onthoud' met het "
               "id van de persoon over wie het gaat.\n" if self.setting("ai_memory") else "")
            + f"- Het is nu {stamp} (Nederlandse tijd).\n\n"
            f"Mensen in het kanaal:\n{people_text}"
        )

    async def _start_live(self, client, det: Detection) -> None:
        if client.uid in self.bot.privacy:
            return
        if self.live is not None and self.live.active:
            if self.live.clid != client.clid:
                self.bot.db.log("info", "ai", f"{client.nick} genegeerd: gesprek met {self.live.client.nick} loopt")
            return
        key = api_key()
        if not key:
            self.bot.db.log("error", "ai", "GEMINI_API_KEY ontbreekt")
            return
        self.last_use[client.uid] = time.monotonic()
        self._count()
        self.bot.stat(client.uid, "ai")
        self._engaged_until = time.monotonic() + ENGAGED_GUARD_S  # vóór de await: anders glipt er opvulling tussen
        await self.bot.drop_ambient()
        people_text, ids = self._people(client)
        session = LiveSession(
            self.bot, client, key, self.setting("ai_live_model"), self.setting("ai_live_voice"),
            self._live_system(client, people_text), ids, int(self.setting("ai_live_idle") or 15),
            bool(self.setting("ai_memory")), self._live_ended,
            pause_ms=int(self.setting("ai_live_pause") or 800),
            tools=[{k: v for k, v in spec.items() if k in ("name", "description", "parameters")}
                   for spec in self._tool_specs()],
        )
        self.live = session
        first = det.pcm16k
        extra = self.listener.take_buffered(client.clid)
        if extra:
            first += to_16k(extra)
        session.start(first)

    def forget_person(self, uid: str) -> None:
        """Privacy aan: wat deze persoon tegen Johan zei, gaat niet meer mee naar de AI."""
        self.history = deque((t for t in self.history if t[3] != uid), maxlen=HISTORY_TURNS)
        self.chat_history.pop(uid, None)

    def _live_ended(self, session: LiveSession) -> None:
        if self.live is session:
            self.live = None
            self._engaged_until = time.monotonic() + ENGAGED_AFTER_S

    def engaged(self) -> bool:
        """Is er een gesprek met Johan bezig (of net afgelopen)? Dan wacht opvulling (willekeurige berichten e.d.)."""
        now = time.monotonic()
        if (self.live is not None and self.live.active) or now < self._engaged_until or self.listener.armed():
            return True
        player = self.bot.player
        return player.has_source("ai") or now - player.finished.get("ai", float("-inf")) < ENGAGED_AFTER_S

    async def stop_live(self, reason: str = "gestopt") -> None:
        if self.live is not None:
            await self.live.close(reason)

    async def stop(self, client, how: str) -> None:
        """Iemand zei "stop": zin afbreken, wachtrij leeg, gesprek dicht, niet meer op een vervolgvraag wachten.
        Antwoorden die nog onderweg zijn, worden niet meer uitgesproken (stopped_at)."""
        self.stopped_at = time.monotonic()
        self.listener.disarm()
        mute = int(self.setting("ai_stop_mute") or 0)
        if mute:
            self._muted_until = self.stopped_at + mute * 60
        await self.stop_live("stop")
        await self.bot.player.stop()
        self.bot.db.log("info", "ai", f"{client.nick} zei stop ({how})"
                        + (f"; Johan reageert {mute} min niet op vragen" if mute else ""))

    async def _on_detection(self, det: Detection) -> None:
        client = self.bot.state.clients.get(det.clid)
        if client is None or det.clid == self.bot.state.me or client.uid in self.bot.privacy:
            return
        received = time.monotonic()
        if det.kind in ("question", "wake_only"):
            self.bot.stat(client.uid, "wake")
        if det.kind == "stop":
            await self.stop(client, "gezegd")
            return
        left = self._muted_until - time.monotonic()
        if left > 0:
            self.bot.db.log("info", "ai", f"{client.nick} genegeerd: Johan is nog {max(1, round(left / 60))} min stil na stop")
            return
        if self.setting("ai_mode") == "live":
            reason = self._allowed(client.uid)
            if reason:
                self.bot.db.log("info", "ai", f"gesprek met {client.nick} niet gestart: {reason}")
                return
            await self._start_live(client, det)
            return
        reason = self._allowed(client.uid)
        if reason:
            self.bot.db.log("info", "ai", f"vraag van {client.nick} genegeerd: {reason}")
            return
        self._engaged_until = time.monotonic() + ENGAGED_GUARD_S
        await self.bot.drop_ambient()
        if det.kind == "wake_only":
            if self.stopped_at > received:
                return
            self.listener.arm(det.clid)
            self._engaged_until = time.monotonic() + ENGAGED_AFTER_S
            ack = self.setting("ai_ack")
            if ack:
                await self.bot.say(ack, source="ai")
            return
        try:
            result = await self.answer(client, wav=wav_bytes(det.pcm16k), followup=det.kind == "followup")
        finally:
            self._engaged_until = time.monotonic() + ENGAGED_AFTER_S
        if det.kind == "followup" and result is not None and not result["heard"] and self.stopped_at <= received:
            # Alleen geluid na "Hé Johan": blijf luisteren naar de echte vraag.
            self.listener.arm(det.clid)

    def _models(self, text_mode: bool) -> list[str]:
        chain = [self.setting("ai_text_model")] if text_mode else []
        chain += [self.setting("ai_model"), self.setting("ai_fallback_model")]
        out: list[str] = []
        for m in chain:
            if m and m not in out:
                out.append(m)
        return out

    async def _call_chain(self, models: list[str], call):
        """Probeert modellen op volgorde: bij een netwerkhapering eerst nog eens hetzelfde model,
        bij overbelasting/quotum/time-out het volgende."""
        i, retried = 0, False
        while True:
            model = models[i]
            try:
                return await asyncio.to_thread(call, model)
            except gemini.LLMError as exc:
                if exc.status is None and not retried:
                    retried, nxt = True, i
                elif i + 1 < len(models) and gemini.retryable(exc):
                    retried, nxt = False, i + 1
                else:
                    raise
                log.info("model %s failed (%s), trying %s", model, exc, models[nxt])
                self.bot.db.log("warning", "ai", f"{model} faalde ({exc}), probeer {models[nxt]}")
                i = nxt

    async def _ask(self, key: str, system: str, prompt: str, wav: bytes | None, text_mode: bool = False) -> dict:
        timeout = 25 if text_mode else 12
        history = self._history()
        schema = gemini.response_schema(self._tool_specs())
        return await self._call_chain(
            self._models(text_mode),
            lambda model: gemini.ask(key, model, system, history, prompt, wav, timeout=timeout, schema=schema),
        )

    async def generate_line(self, instruction: str) -> str | None:
        """Laat Johan een korte zin verzinnen (bijv. een Twitch-aankondiging). None bij een fout."""
        key = api_key()
        if not key:
            return None
        system = (f"{self.setting('ai_persona')}\n\nSchrijf precies één korte zin die Johan hardop zegt. "
                  "Nederlands, spreektaal, geen emoji, geen aanhalingstekens, geen links.")
        try:
            text = await self._call_chain(
                self._models(True), lambda model: gemini.generate_text(key, model, system, instruction)
            )
        except gemini.LLMError as exc:
            self.bot.db.log("warning", "ai", f"zin verzinnen mislukt: {exc}")
            return None
        return text[:300] or None

    async def answer(self, client, wav: bytes | None = None, text: str | None = None,
                     followup: bool = False) -> dict | None:
        """client: runtime.Client (ook een nep-client voor de testvraag in de GUI)."""
        key = api_key()
        if not key:
            self.bot.db.log("error", "ai", "GEMINI_API_KEY ontbreekt")
            return None
        name = self.bot.spoken_name(client)
        asked = time.monotonic()
        async with self._busy:
            if wav is not None and client.uid in self.bot.privacy:
                return None  # privacy aangezet terwijl deze vraag op zijn beurt wachtte
            self.last_use[client.uid] = time.monotonic()
            self._count()
            if wav is None:
                prompt = f"P1 ({name}) typt (geldt als aangesproken): {text}"
            elif followup:
                prompt = f"Vervolgvraag van P1 ({name}), zonder wekwoord; geldt als aangesproken."
            else:
                prompt = f"Vraag van P1 ({name})."
            people_text, ids = self._people(client)
            system = self._system(client, people_text)
            started = time.monotonic()
            try:
                result = await self._ask(key, system, prompt, wav, text_mode=wav is None)
            except gemini.LLMError as exc:
                log.warning("llm failed: %s", exc)
                self.bot.db.log("error", "ai", str(exc))
                self.last_error = (time.time(), str(exc))
                msg = "Sorry, ik heb even te veel vragen gehad." if exc.status == 429 else "Sorry, dat lukt nu even niet."
                if self.stopped_at <= asked:
                    await self.bot.say(msg, source="ai")
                return None
            took = time.monotonic() - started
            self.last_error = None
            if not result["heard"] and wav is not None:
                self.bot.db.log("info", "ai", f"niets verstaan van {client.nick}")
                return result
            use_tool = self._known_tool(result)
            if not result["addressed"] or not (result["answer"] or use_tool):
                self.bot.db.log("info", "ai", f"niet voor Johan ({client.nick}: {result['heard'][:120]})")
                return result
            self.bot.stat(client.uid, "ai")
            if self.stopped_at > asked:
                self.bot.db.log("info", "ai", f"antwoord aan {client.nick} vervalt: iemand zei stop")
                return None
            if use_tool:
                result["answer"] = await self._tool_result(key, client, result,
                                                           int(self.setting("ai_max_sentences") or 3))
                took = time.monotonic() - started
            self.bot.db.log("info", "ai", f"{client.nick}: {result['heard'][:200]} → {result['answer'][:300]} ({took:.1f} s)")
            if self.setting("ai_memory"):
                for item in result["remember"]:
                    uid = ids.get(item["who"])
                    if uid and not uid.startswith("__") and self.bot.db.add_memory(uid, item["fact"], "ai"):
                        self.bot.db.log("info", "ai", f"onthouden over {item['who']}: {item['fact'][:150]}")
            self.history.append((
                time.monotonic(),
                {"role": "user", "parts": [{"text": f"{name}: {result['heard']}"}]},
                {"role": "model", "parts": [{"text": json.dumps(
                    {k: result[k] for k in ("heard", "addressed", "answer")}, ensure_ascii=False)}]},
                client.uid,
            ))
        if self.stopped_at > asked:
            self.bot.db.log("info", "ai", f"antwoord aan {client.nick} vervalt: iemand zei stop")
            return None
        await self.bot.say(result["answer"], source="ai")
        if self.setting("ai_chat_reply") and self.stopped_at <= asked:
            await self.bot.bridge.command("chanmsg", f"[b]Johan:[/b] {result['answer']}")
        return result

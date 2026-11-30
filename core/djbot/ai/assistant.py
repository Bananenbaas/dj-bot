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
from .listener import Detection, Listener, wav_bytes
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
    "ai_fallback_model": "gemini-3.5-flash-lite",
    "ai_persona": DEFAULT_PERSONA,
    "ai_wake_words": ["johan"],
    "ai_ack": "Ja?",
    "ai_max_sentences": 3,
    "ai_chat_reply": False,
    "ai_user_cooldown": 5,
    "ai_daily_limit": 200,
    "ai_allowed_uids": [],
}

HISTORY_TURNS = 6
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
        self.listener = Listener(self.stt, self._on_detection, self._may_listen)
        self.history: deque[tuple[float, dict, dict]] = deque(maxlen=HISTORY_TURNS)
        self.last_use: dict[str, float] = {}
        self._busy = asyncio.Lock()
        self.last_error: tuple[float, str] | None = None

    def setting(self, key: str):
        return self.bot.db.get_setting(key, AI_DEFAULTS[key])

    async def start(self) -> None:
        self.listener.start()
        await self.apply_settings()

    async def apply_settings(self) -> None:
        enabled = bool(self.setting("ai_enabled")) and bool(api_key())
        # configure() leegt de sprekers, zodat een gewijzigde UID-lijst direct geldt.
        self.listener.configure(False, [])
        self.listener.configure(enabled, self.setting("ai_wake_words"))
        if enabled and not self.stt.ready:
            await asyncio.to_thread(self.stt.load)

    def _may_listen(self, clid: int) -> bool:
        client = self.bot.state.clients.get(clid)
        allowed = self.setting("ai_allowed_uids")
        return client is not None and (not allowed or client.uid in allowed)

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
        if self.usage_today() >= int(self.setting("ai_daily_limit") or 0):
            return "daglimiet bereikt"
        if time.monotonic() - self.last_use.get(uid, 0) < int(self.setting("ai_user_cooldown") or 0):
            return "te snel na vorige vraag"
        return None

    # --- prompt ---

    def _system(self, nick: str) -> str:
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
            "- Je hebt geen toegang tot internet of actuele gegevens; zeg dat eerlijk als het nodig is.\n"
            f"- Het is nu {stamp} (Nederlandse tijd)."
        )

    def _history(self) -> list[dict]:
        cutoff = time.monotonic() - HISTORY_TTL_S
        out = []
        for ts, user, model in self.history:
            if ts >= cutoff:
                out += [user, model]
        return out

    # --- verwerking ---

    async def _on_detection(self, det: Detection) -> None:
        client = self.bot.state.clients.get(det.clid)
        if client is None or det.clid == self.bot.state.me:
            return
        if det.kind == "stop":
            await self.bot.player.stop()
            self.bot.db.log("info", "ai", f"{client.nick} zei stop")
            return
        reason = self._allowed(client.uid)
        if reason:
            self.bot.db.log("info", "ai", f"vraag van {client.nick} genegeerd: {reason}")
            return
        if det.kind == "wake_only":
            self.listener.arm(det.clid)
            ack = self.setting("ai_ack")
            if ack:
                await self.bot.say(ack, source="ai")
            return
        await self.answer(client.nick, client.uid, wav=wav_bytes(det.pcm16k), followup=det.kind == "followup")

    async def _ask(self, key: str, system: str, prompt: str, wav: bytes | None) -> dict:
        models = [self.setting("ai_model")]
        fallback = self.setting("ai_fallback_model")
        if fallback and fallback not in models:
            models.append(fallback)
        for i, model in enumerate(models):
            try:
                return await asyncio.to_thread(gemini.ask, key, model, system, self._history(), prompt, wav)
            except gemini.LLMError as exc:
                if i + 1 < len(models) and gemini.retryable(exc):
                    log.info("model %s failed (%s), trying %s", model, exc, models[i + 1])
                    self.bot.db.log("warning", "ai", f"{model} faalde ({exc}), probeer {models[i + 1]}")
                    continue
                raise
        raise gemini.LLMError("geen model geconfigureerd")

    async def answer(self, nick: str, uid: str, wav: bytes | None = None, text: str | None = None,
                     followup: bool = False) -> dict | None:
        key = api_key()
        if not key:
            self.bot.db.log("error", "ai", "GEMINI_API_KEY ontbreekt")
            return None
        async with self._busy:
            self.last_use[uid] = time.monotonic()
            self._count()
            if wav is None:
                prompt = f"{nick} typt (geldt als aangesproken): {text}"
            elif followup:
                prompt = f"Vervolgvraag van {nick} (zonder wekwoord; geldt als aangesproken)."
            else:
                prompt = f"Vraag van {nick}."
            started = time.monotonic()
            try:
                result = await self._ask(key, self._system(nick), prompt, wav)
            except gemini.LLMError as exc:
                log.warning("llm failed: %s", exc)
                self.bot.db.log("error", "ai", str(exc))
                self.last_error = (time.time(), str(exc))
                msg = "Sorry, ik heb even te veel vragen gehad." if exc.status == 429 else "Sorry, dat lukt nu even niet."
                await self.bot.say(msg, source="ai")
                return None
            took = time.monotonic() - started
            self.last_error = None
            if not result["addressed"] or not result["answer"]:
                self.bot.db.log("info", "ai", f"niet voor Johan ({nick}: {result['heard'][:120]})")
                return result
            self.bot.db.log("info", "ai", f"{nick}: {result['heard'][:200]} → {result['answer'][:300]} ({took:.1f} s)")
            self.history.append((
                time.monotonic(),
                {"role": "user", "parts": [{"text": f"{nick}: {result['heard']}"}]},
                {"role": "model", "parts": [{"text": json.dumps(result, ensure_ascii=False)}]},
            ))
        await self.bot.say(result["answer"], source="ai")
        if self.setting("ai_chat_reply"):
            await self.bot.bridge.command("chanmsg", f"[b]Johan:[/b] {result['answer']}")
        return result

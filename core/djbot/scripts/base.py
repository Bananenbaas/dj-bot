"""Basis voor scripts/addons. Een script beschrijft zijn instellingen met Fields; de
web-GUI maakt daar automatisch een formulier van en valideert de invoer."""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..runtime import Bot, Client

FIELD_TYPES = {"text", "textarea", "number", "bool", "select", "channel", "lines", "table", "sounds", "time", "password"}
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
BBCODE_RE = re.compile(r"\[/?[a-zA-Z]+(=[^\]]*)?\]")
TEXT_PRIVATE = 1  # TextMessageTarget_CLIENT
MAX_TEXT = 500
MAX_ITEMS = 200


@dataclass
class Field:
    key: str
    label: str
    type: str = "text"
    default: Any = None
    help: str = ""
    options: list[tuple[str, str]] = field(default_factory=list)
    columns: list["Field"] = field(default_factory=list)
    min: int | None = None
    max: int | None = None
    placeholder: str = ""

    def __post_init__(self) -> None:
        assert self.type in FIELD_TYPES, self.type


class ValidationError(Exception):
    def __init__(self, errors: dict[str, str]):
        super().__init__("; ".join(f"{k}: {v}" for k, v in errors.items()))
        self.errors = errors


def defaults(fields: list[Field]) -> dict:
    out = {}
    for f in fields:
        if f.default is not None:
            out[f.key] = f.default
        elif f.type in ("lines", "table", "sounds"):
            out[f.key] = []
        elif f.type == "bool":
            out[f.key] = False
        else:
            out[f.key] = ""
    return out


def _scalar(f: Field, raw: str | None, errors: dict, name: str) -> Any:
    raw = (raw or "").strip()
    if f.type == "bool":
        return raw in ("on", "true", "1")
    if f.type == "number":
        if raw == "":
            return None
        try:
            val = int(raw)
        except ValueError:
            errors[name] = "moet een geheel getal zijn"
            return None
        if (f.min is not None and val < f.min) or (f.max is not None and val > f.max):
            errors[name] = f"moet tussen {f.min} en {f.max} liggen"
        return val
    if f.type == "select":
        if raw not in {o[0] for o in f.options}:
            errors[name] = "ongeldige keuze"
        return raw
    if f.type == "channel":
        if raw == "":
            return None
        if not raw.isdigit():
            errors[name] = "ongeldig kanaal"
            return None
        return int(raw)
    if f.type == "time":
        if raw and not TIME_RE.match(raw):
            errors[name] = "gebruik UU:MM, bijv. 21:59"
        return raw
    if len(raw) > (MAX_TEXT * 4 if f.type == "textarea" else MAX_TEXT):
        errors[name] = "te lang"
    return raw


def parse_form(fields: list[Field], form: Any, valid_sounds: set[str]) -> dict:
    """form: een multi-dict (Starlette FormData). Tabelvelden heten `<key>.<rij>.<kolom>`."""
    errors: dict[str, str] = {}
    out: dict[str, Any] = {}
    for f in fields:
        if f.type == "lines":
            lines = [ln.strip() for ln in (form.get(f.key) or "").splitlines() if ln.strip()]
            if len(lines) > MAX_ITEMS:
                errors[f.key] = f"maximaal {MAX_ITEMS} regels"
            if any(len(ln) > MAX_TEXT for ln in lines):
                errors[f.key] = f"regels mogen maximaal {MAX_TEXT} tekens zijn"
            out[f.key] = lines
        elif f.type == "sounds":
            chosen = [s for s in form.getlist(f.key) if s in valid_sounds]
            out[f.key] = chosen
        elif f.type == "table":
            rows: dict[int, dict] = {}
            prefix = f.key + "."
            for name in form.keys():
                if not name.startswith(prefix):
                    continue
                parts = name[len(prefix):].split(".", 1)
                if len(parts) != 2 or not parts[0].isdigit():
                    continue
                col = next((c for c in f.columns if c.key == parts[1]), None)
                if col is None:
                    continue
                rows.setdefault(int(parts[0]), {})[col.key] = _scalar(col, form.get(name), errors, name)
            # Lege rijen (alle tekstvelden leeg) weglaten; een keuzelijst heeft altijd een waarde en telt niet mee.
            typed = {c.key for c in f.columns if c.type != "select"}
            cleaned = [r for _, r in sorted(rows.items())
                       if any(str(v).strip() for k, v in r.items() if v is not None and k in typed)]
            if len(cleaned) > MAX_ITEMS:
                errors[f.key] = f"maximaal {MAX_ITEMS} rijen"
            out[f.key] = cleaned
        else:
            out[f.key] = _scalar(f, form.get(f.key), errors, f.key)
    if errors:
        raise ValidationError(errors)
    return out


@dataclass
class Command:
    """Een chatcommando: wie het stuurde en wat erachter staat."""
    clid: int
    uid: str
    nick: str
    name: str
    arg: str
    private: bool


def parse_command(event: dict, me: int) -> Command | None:
    clid = int(event.get("from", 0))
    if not clid or clid == me:
        return None
    msg = BBCODE_RE.sub("", str(event.get("msg", ""))).strip()
    if not msg.startswith("!"):
        return None
    name, _, arg = msg[1:].partition(" ")
    return Command(clid, str(event.get("from_uid", "")), str(event.get("from_nick", "")), name.lower(),
                   " ".join(arg.split())[:300], int(event.get("mode", 0)) == TEXT_PRIVATE)


class Script:
    id = ""
    name = ""
    description = ""
    fields: list[Field] = []
    # AI-functies die Johan mag gebruiken zolang het script aan staat (Gemini-schema). 'info': het resultaat
    # gaat terug naar het taalmodel, dat er zelf een antwoord van maakt; anders zegt Johan het resultaat.
    tools: list[dict] = []

    def __init__(self, bot: "Bot", settings: dict):
        self.bot = bot
        self.s = {**defaults(self.fields), **settings}
        self.log = logging.getLogger(f"djbot.script.{self.id}")
        self._tasks: set[asyncio.Task] = set()

    def spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception():
            self.log.error("task failed", exc_info=task.exception())
            self.bot.db.log("error", self.id, f"taak gecrasht: {task.exception()!r}")

    async def reply(self, cmd: Command, text: str) -> None:
        """Antwoord op een commando: privé als het privé kwam, anders in de kanaalchat."""
        if cmd.private:
            await self.bot.chat_client(cmd.clid, text)
        else:
            await self.bot.bridge.command("chanmsg", text)

    @classmethod
    def validate(cls, settings: dict) -> dict[str, str]:
        """Extra controles over velden heen; geeft {veld: fout}."""
        return {}

    def ai_tools(self) -> list[dict]:
        return self.tools

    async def run_tool(self, name: str, args: dict, client: "Client") -> str:
        raise KeyError(name)

    def commands(self) -> list[str]:
        """Voor !help."""
        return []

    def claims_text(self, msg: str) -> bool:
        """True als dit script een privébericht zonder '!' afhandelt (dan geen AI-chat)."""
        return False

    def info(self, message: str) -> None:
        self.log.info(message)
        self.bot.db.log("info", self.id, message)

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()

    # --- events (overschrijven waar nodig) ---

    async def on_ready(self) -> None:
        pass

    async def on_join(self, client: "Client") -> None:
        pass

    async def on_leave(self, client: "Client") -> None:
        pass

    async def on_move(self, client: "Client", from_channel: int, to_channel: int) -> None:
        pass

    async def on_text(self, event: dict) -> None:
        pass

    async def on_away(self, client: "Client", away: bool) -> None:
        pass

"""Importeert instellingen en geluiden uit een SinusBot-datamap.

Gebruik (in de core-container):
    python -m djbot.importer /import            # /import = SinusBot 'data'-map (read-only mount)

Idempotent: opnieuw draaien overschrijft de geïmporteerde scriptinstellingen en geluiden.
"""
import argparse
import asyncio
import json
import re
import sqlite3
import sys
from pathlib import Path

from . import config
from .db import Database
from .scripts import REGISTRY
from .scripts.base import TIME_RE
from .sounds import SoundError, add_sound

TRACK_RE = re.compile(r"track://([0-9a-f-]{36})")


def find_instance(data_dir: Path) -> tuple[Path, dict, Path]:
    for db_path in sorted((data_dir / "db").glob("*.sqlite")):
        if db_path.name == "global.sqlite":
            continue
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        row = conn.execute("SELECT config FROM instances LIMIT 1").fetchone()
        if row:
            store = data_dir / "store" / db_path.stem
            return db_path, json.loads(row[0]), store
    sys.exit(f"no SinusBot instance database found in {data_dir / 'db'}")


def as_lines(items, key="message") -> list[str]:
    return [str(i.get(key, "")).strip() for i in items or [] if str(i.get(key, "")).strip()]


def convert(sb: dict, warn) -> dict[str, tuple[bool, dict]]:
    out: dict[str, tuple[bool, dict]] = {}

    def setting(name):
        entry = sb.get(name) or {}
        return bool(entry.get("enabled")), entry.get("settings") or {}

    on, s = setting("WelcomeTTS")
    if s:
        out["welcome"] = (on, {
            "messages": [{"uid": str(m.get("uid", "")).strip(), "message": str(m.get("message", "")).strip()}
                         for m in s.get("messages") or [] if m.get("uid") or m.get("message")],
            "type": {"0": "chat", "1": "poke"}.get(str(s.get("type")), "tts"),
            "trigger": bool(s.get("trigger")),
        })

    on, s = setting("RandomTTS")
    if s:
        # SinusBot speelde ook als er niemand luisterde; dat gedrag blijft bij import gelijk.
        out["random_tts"] = (on, {"messages": as_lines(s.get("messages")), "min_minutes": 30, "max_minutes": 45,
                                  "only_with_listeners": False})

    on, s = setting("random-sounds")
    if s:
        ids = []
        for item in s.get("sounds") or []:
            m = TRACK_RE.match(str((item.get("track") or {}).get("url", "")))
            # Dubbele items gaven in SinusBot extra kans; de GUI kent alleen aan/uit per geluid.
            if m and m.group(1) not in ids:
                ids.append(m.group(1))
        out["random_sounds"] = (on, {
            "sounds": ids,
            "min_minutes": int(s.get("minInterval") or 30),
            "max_minutes": int(s.get("maxInterval") or 45),
            "volume": None,
            "only_with_listeners": False,
        })

    on, s = setting("Claude_Goodbye_Message")
    if s:
        conv = {"messages": as_lines(s.get("messages"))}
        for day in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"):
            val = str(s.get(day) or "").strip()
            if val and not TIME_RE.match(val):
                warn(f"afsluitbericht: tijd voor {day} '{val}' is ongeldig en is leeg gelaten")
                val = ""
            conv[day] = val
        out["shutdown"] = (on, conv)

    on, s = setting("Sticky_Channel")
    cid = str(s.get("channelId") or "")
    if on and cid.isdigit():
        out["__home__"] = (True, {
            "home_channel": int(cid),
            "home_password": str(s.get("channelPw") or "").strip(),
            "home_mode": "when_alone" if str(s.get("stickyMode")) == "1" else "always",
        })

    on, s = setting("followme")
    if s:
        uids = [u.strip() for u in str(s.get("clientUids") or "").split(",") if u.strip()]
        out["follow"] = (on, {"uids": uids})
    return out


async def import_sounds(db: Database, sounds_dir: Path, db_path: Path, store: Path, warn) -> int:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    count = 0
    for uuid_, title, info in conn.execute("SELECT uuid, title, trackinfo FROM storage_files WHERE type = 'file'"):
        try:
            meta = json.loads(info.decode() if isinstance(info, bytes) else info or "{}")
        except json.JSONDecodeError:
            continue
        path = store / str(meta.get("path", ""))
        if not meta.get("path") or not path.is_file():
            warn(f"geluid '{title}': bestand ontbreekt, overgeslagen")
            continue
        if path.stat().st_size > 25 * 1024 * 1024:
            warn(f"geluid '{title}': groter dan 25 MB, overgeslagen")
            continue
        try:
            await add_sound(db, sounds_dir, path.read_bytes(), title or path.name, sound_id=uuid_)
            count += 1
        except SoundError as exc:
            warn(f"geluid '{title}': {exc}")
    return count


async def run(data_dir: Path) -> None:
    cfg = config.load()
    db = Database(cfg.data_dir / "djbot.sqlite")
    sounds_dir = cfg.data_dir / "sounds"
    sounds_dir.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = []
    db_path, instance, store = find_instance(data_dir)

    n_sounds = await import_sounds(db, sounds_dir, db_path, store, warnings.append)
    scripts = convert(instance.get("scriptSettings") or {}, warnings.append)
    home = scripts.pop("__home__", None)
    if home:
        for key, value in home[1].items():
            db.set_setting(key, value)
        print(f"standaardkanaal: {home[1]['home_channel']} ({home[1]['home_mode']})")
    for script_id, (enabled, settings) in scripts.items():
        assert script_id in REGISTRY
        if script_id == "random_sounds":
            settings["sounds"] = [s for s in settings["sounds"] if db.get_sound(s)]
        db.save_script(script_id, enabled=enabled, settings=settings)
        print(f"script {script_id}: {'aan' if enabled else 'uit'}")
    print(f"{n_sounds} geluiden geïmporteerd")
    for w in warnings:
        print(f"LET OP: {w}")
    db.log("info", "import", f"SinusBot-import: {len(scripts)} scripts, {n_sounds} geluiden")


def main() -> None:
    ap = argparse.ArgumentParser(description="Importeer SinusBot-instellingen en -geluiden")
    ap.add_argument("sinusbot_data", type=Path)
    args = ap.parse_args()
    asyncio.run(run(args.sinusbot_data))


if __name__ == "__main__":
    main()

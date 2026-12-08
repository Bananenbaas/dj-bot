import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS scripts (
    id         TEXT PRIMARY KEY,
    enabled    INTEGER NOT NULL DEFAULT 0,
    settings   TEXT NOT NULL DEFAULT '{}',
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sounds (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    filename    TEXT NOT NULL,
    size        INTEGER NOT NULL,
    duration_ms INTEGER NOT NULL,
    created_at  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS log (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      INTEGER NOT NULL,
    level   TEXT NOT NULL,
    source  TEXT NOT NULL,
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS log_ts ON log (ts);
CREATE TABLE IF NOT EXISTS people (
    uid        TEXT PRIMARY KEY,
    nick       TEXT NOT NULL DEFAULT '',
    spoken     TEXT NOT NULL DEFAULT '',
    sound      TEXT,
    first_seen INTEGER NOT NULL,
    last_seen  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS memories (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    uid        TEXT NOT NULL,
    fact       TEXT NOT NULL,
    source     TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS memories_uid ON memories (uid);
CREATE TABLE IF NOT EXISTS timers (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    uid        TEXT NOT NULL,
    nick       TEXT NOT NULL,
    due        INTEGER NOT NULL,
    text       TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS timers_due ON timers (due);
CREATE TABLE IF NOT EXISTS stats_presence (
    day         TEXT NOT NULL,
    uid         TEXT NOT NULL,
    seconds     INTEGER NOT NULL DEFAULT 0,
    afk_seconds INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, uid)
);
CREATE TABLE IF NOT EXISTS privacy (
    uid      TEXT PRIMARY KEY,
    since    INTEGER NOT NULL,
    by_admin INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS stats_events (
    day   TEXT NOT NULL,
    uid   TEXT NOT NULL,
    kind  TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, uid, kind)
);
CREATE TABLE IF NOT EXISTS tts_usage (
    day   TEXT NOT NULL,
    kind  TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, kind)
);
CREATE TABLE IF NOT EXISTS facts (
    text    TEXT PRIMARY KEY,
    said_at INTEGER
);
"""

MAX_MEMORIES_PER_PERSON = 20

LOG_RETENTION_MS = 14 * 24 * 3600 * 1000
LOG_MAX_ROWS = 5000


def now_ms() -> int:
    return int(time.time() * 1000)


class Database:
    def __init__(self, path: Path):
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA)

    def execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    def query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    # --- back-up ---

    def backup_to(self, path: Path) -> None:
        """Consistente kopie via de SQLite-backup-API (ook met WAL en tijdens schrijven)."""
        target = sqlite3.connect(path)
        try:
            with self._lock:
                self._conn.backup(target)
            # De kopie erft WAL-modus; zonder dit laat elke lezer -wal/-shm-bestanden achter.
            target.execute("PRAGMA journal_mode=DELETE")
        finally:
            target.close()

    def restore_from(self, path: Path) -> None:
        """Zet de inhoud van een back-up terug in de lopende database."""
        source = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
        try:
            if source.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("back-up is beschadigd")
            with self._lock:
                source.backup(self._conn)
                self._conn.executescript(SCHEMA)  # een oudere back-up mist misschien nieuwe tabellen
        finally:
            source.close()

    # --- settings ---

    def get_setting(self, key: str, default: Any = None) -> Any:
        rows = self.query("SELECT value FROM settings WHERE key = ?", (key,))
        return json.loads(rows[0]["value"]) if rows else default

    def set_setting(self, key: str, value: Any) -> None:
        self.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value)),
        )

    # --- scripts ---

    def get_script(self, script_id: str) -> tuple[bool, dict]:
        rows = self.query("SELECT enabled, settings FROM scripts WHERE id = ?", (script_id,))
        if not rows:
            return False, {}
        return bool(rows[0]["enabled"]), json.loads(rows[0]["settings"])

    def save_script(self, script_id: str, enabled: bool | None = None, settings: dict | None = None) -> None:
        cur_enabled, cur_settings = self.get_script(script_id)
        self.execute(
            "INSERT INTO scripts (id, enabled, settings, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET enabled = excluded.enabled, settings = excluded.settings, "
            "updated_at = excluded.updated_at",
            (
                script_id,
                int(cur_enabled if enabled is None else enabled),
                json.dumps(cur_settings if settings is None else settings),
                now_ms(),
            ),
        )

    # --- sounds ---

    def list_sounds(self) -> list[sqlite3.Row]:
        return self.query("SELECT * FROM sounds ORDER BY title COLLATE NOCASE")

    def get_sound(self, sound_id: str) -> sqlite3.Row | None:
        rows = self.query("SELECT * FROM sounds WHERE id = ?", (sound_id,))
        return rows[0] if rows else None

    def add_sound(self, sound_id: str, title: str, filename: str, size: int, duration_ms: int) -> None:
        self.execute(
            "INSERT OR REPLACE INTO sounds (id, title, filename, size, duration_ms, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (sound_id, title, filename, size, duration_ms, now_ms()),
        )

    def delete_sound(self, sound_id: str) -> None:
        self.execute("DELETE FROM sounds WHERE id = ?", (sound_id,))

    def rename_sound(self, sound_id: str, title: str) -> None:
        self.execute("UPDATE sounds SET title = ? WHERE id = ?", (title, sound_id))

    # --- mensen ---

    def seen_person(self, uid: str, nick: str) -> None:
        if not uid:
            return
        now = now_ms()
        self.execute(
            "INSERT INTO people (uid, nick, first_seen, last_seen) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(uid) DO UPDATE SET nick = excluded.nick, last_seen = excluded.last_seen",
            (uid, nick, now, now),
        )

    def get_person(self, uid: str) -> sqlite3.Row | None:
        rows = self.query("SELECT * FROM people WHERE uid = ?", (uid,))
        return rows[0] if rows else None

    def list_people(self) -> list[sqlite3.Row]:
        return self.query(
            "SELECT p.*, (SELECT COUNT(*) FROM memories m WHERE m.uid = p.uid) AS memory_count, "
            "(SELECT since FROM privacy pr WHERE pr.uid = p.uid) AS privacy_since "
            "FROM people p ORDER BY p.last_seen DESC"
        )

    def update_person(self, uid: str, spoken: str, sound: str | None) -> None:
        self.execute("UPDATE people SET spoken = ?, sound = ? WHERE uid = ?", (spoken, sound, uid))

    def delete_person(self, uid: str) -> None:
        # De privacykeuze blijft staan: die is van de persoon zelf, niet van de beheerder.
        self.execute("DELETE FROM memories WHERE uid = ?", (uid,))
        self.execute("DELETE FROM people WHERE uid = ?", (uid,))

    # --- privacy (opt-out: Johan luistert niet en onthoudt niets) ---

    def privacy_rows(self) -> list[sqlite3.Row]:
        return self.query("SELECT uid, since, by_admin FROM privacy")

    def privacy_since(self, uid: str) -> int | None:
        rows = self.query("SELECT since FROM privacy WHERE uid = ?", (uid,))
        return rows[0]["since"] if rows else None

    def set_privacy(self, uid: str, on: bool, by_admin: bool = False, since: int | None = None) -> None:
        if on:
            self.execute("INSERT OR IGNORE INTO privacy (uid, since, by_admin) VALUES (?, ?, ?)",
                         (uid, since or now_ms(), int(by_admin)))
            self.execute("DELETE FROM memories WHERE uid = ?", (uid,))
        else:
            self.execute("DELETE FROM privacy WHERE uid = ?", (uid,))

    def add_memory(self, uid: str, fact: str, source: str) -> bool:
        """Geeft False als de persoon privacy aan heeft (dan wordt er niets onthouden)."""
        cur = self.execute(
            "INSERT INTO memories (uid, fact, source, created_at) SELECT ?, ?, ?, ? "
            "WHERE NOT EXISTS (SELECT 1 FROM privacy WHERE uid = ?)",
            (uid, fact[:200], source, now_ms(), uid),
        )
        if cur.rowcount != 1:
            return False
        # Oudste feiten vervallen boven het maximum.
        self.execute(
            "DELETE FROM memories WHERE uid = ? AND id NOT IN "
            "(SELECT id FROM memories WHERE uid = ? ORDER BY id DESC LIMIT ?)",
            (uid, uid, MAX_MEMORIES_PER_PERSON),
        )
        return True

    def memories(self, uid: str) -> list[sqlite3.Row]:
        return self.query("SELECT * FROM memories WHERE uid = ? ORDER BY id", (uid,))

    def delete_memory(self, memory_id: int, uid: str) -> None:
        self.execute("DELETE FROM memories WHERE id = ? AND uid = ?", (memory_id, uid))

    # --- gebruik Gemini-stem ---

    def add_tts_usage(self, day: str, kinds: tuple[str, ...]) -> None:
        for kind in kinds:
            self.execute("INSERT INTO tts_usage (day, kind, count) VALUES (?, ?, 1) "
                         "ON CONFLICT(day, kind) DO UPDATE SET count = count + 1", (day, kind))

    def tts_usage(self, since: str) -> list[sqlite3.Row]:
        return self.query("SELECT day, kind, count FROM tts_usage WHERE day >= ? ORDER BY day", (since,))

    # --- weetjes ---

    def add_facts(self, texts: list[str]) -> None:
        for text in texts:
            self.execute("INSERT OR IGNORE INTO facts (text) VALUES (?)", (text,))

    def unsaid_facts(self, texts: list[str] | None = None) -> list[str]:
        """Nog niet verteld: uit de hele lijst, of alleen uit deze teksten."""
        known = [r["text"] for r in self.query("SELECT text FROM facts WHERE said_at IS NULL")]
        if texts is None:
            return known
        unsaid = set(known)
        return [t for t in texts if t in unsaid]

    def fact_said(self, text: str) -> None:
        self.execute("INSERT INTO facts (text, said_at) VALUES (?, ?) ON CONFLICT(text) DO UPDATE SET said_at = ?",
                     (text, now_ms(), now_ms()))

    # --- log ---

    def log(self, level: str, source: str, message: str) -> None:
        self.execute(
            "INSERT INTO log (ts, level, source, message) VALUES (?, ?, ?, ?)",
            (now_ms(), level, source, message[:1000]),
        )

    def recent_log(self, limit: int = 50) -> list[sqlite3.Row]:
        return self.query("SELECT * FROM log ORDER BY id DESC LIMIT ?", (limit,))

    def cleanup_log(self) -> None:
        self.execute("DELETE FROM log WHERE ts < ?", (now_ms() - LOG_RETENTION_MS,))
        self.execute(
            "DELETE FROM log WHERE id <= (SELECT id FROM log ORDER BY id DESC LIMIT 1 OFFSET ?)",
            (LOG_MAX_ROWS,),
        )

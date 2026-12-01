"""Automatische back-ups van de database (instellingen, scripts, mensen, herinneringen, timers, statistieken).
Geluidsbestanden zitten er niet in; die staan los in /data/sounds."""
from __future__ import annotations

import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .db import Database

NAME_RE = re.compile(r"^djbot-\d{8}-\d{6}(-[a-z-]{1,30})?\.sqlite$")
AUTO_INTERVAL_S = 24 * 3600 - 600
KEEP_LABELED = 3


def folder(data_dir: Path) -> Path:
    path = data_dir / "backups"
    path.mkdir(parents=True, exist_ok=True)
    return path


def make(db: Database, data_dir: Path, tz: str, label: str = "") -> Path:
    """Schrijft eerst naar een tijdelijk bestand en hernoemt pas na een geslaagde controle (atomisch)."""
    stamp = datetime.now(ZoneInfo(tz)).strftime("%Y%m%d-%H%M%S")
    final = folder(data_dir) / f"djbot-{stamp}{'-' + label if label else ''}.sqlite"
    tmp = final.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    db.backup_to(tmp)
    check = sqlite3.connect(f"file:{tmp}?mode=ro&immutable=1", uri=True)
    try:
        ok = check.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        check.close()
    if not ok:
        tmp.unlink(missing_ok=True)
        raise RuntimeError("back-up is niet in orde")
    tmp.replace(final)
    return final


def listing(data_dir: Path) -> list[dict]:
    out = []
    for p in folder(data_dir).iterdir():
        if NAME_RE.match(p.name):
            st = p.stat()
            out.append({"name": p.name, "size": st.st_size, "mtime": int(st.st_mtime * 1000),
                        "auto": p.name.count("-") == 2})
    return sorted(out, key=lambda b: b["name"], reverse=True)


def resolve(data_dir: Path, name: str) -> Path | None:
    if not NAME_RE.match(name or ""):
        return None
    path = folder(data_dir) / name
    return path if path.is_file() else None


def prune(data_dir: Path, keep: int) -> None:
    """Houdt de nieuwste `keep` automatische en de nieuwste paar met een label."""
    auto = [b for b in listing(data_dir) if b["auto"]]
    labeled = [b for b in listing(data_dir) if not b["auto"]]
    for b in auto[max(1, keep):] + labeled[KEEP_LABELED:]:
        (folder(data_dir) / b["name"]).unlink(missing_ok=True)


def due(data_dir: Path) -> bool:
    auto = [b for b in listing(data_dir) if b["auto"]]
    return not auto or time.time() - auto[0]["mtime"] / 1000 > AUTO_INTERVAL_S

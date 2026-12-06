"""Web-GUI (FastAPI + Jinja2 + HTMX)."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
import os
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import re

from . import backup
from . import sounds as sound_store
from .ai import gemini
from .ai.assistant import AI_DEFAULTS, DEFAULT_PERSONA, api_key
from .ai.live import VOICES as LIVE_VOICES
from .tts.gemini_voice import MODELS as TTS_MODELS, REASONS as GEMINI_REASONS
from .runtime import AMBIENT_SOURCES, HOME_MODES, Bot, Client
from .scripts import REGISTRY, ValidationError, parse_form
from .scripts.base import Field

HERE = Path(__file__).parent
SESSION_COOKIE = "djbot_session"
SESSION_TTL = 7 * 24 * 3600
LOGIN_WINDOW = 15 * 60
LOGIN_MAX_ATTEMPTS = 10
PUBLIC_PATHS = ("/login", "/healthz", "/static/")

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'"
)


def _secret(data_dir: Path) -> bytes:
    path = data_dir / "session.key"
    if not path.exists():
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(secrets.token_bytes(32))
        tmp.chmod(0o600)
        tmp.replace(path)
    return path.read_bytes()


def _sign(secret: bytes, exp: int) -> str:
    return hmac.new(secret, f"admin.{exp}".encode(), hashlib.sha256).hexdigest()


def _same_password(given: str, expected: str) -> bool:
    if not expected:
        return False
    a = hashlib.sha256(given.encode()).digest()
    b = hashlib.sha256(expected.encode()).digest()
    return hmac.compare_digest(a, b)


def create_app(bot: Bot, lifespan) -> FastAPI:
    cfg, db = bot.cfg, bot.db
    secret = _secret(cfg.data_dir)
    tz = ZoneInfo(cfg.timezone)
    attempts: dict[str, deque] = defaultdict(deque)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")

    def fmt_time(ms: int) -> str:
        return datetime.fromtimestamp(ms / 1000, tz).strftime("%d-%m %H:%M:%S")

    def fmt_duration(ms: int) -> str:
        s = round(ms / 1000)
        return f"{s // 60}:{s % 60:02d}"

    def fmt_hours(seconds: int) -> str:
        h, m = divmod(round((seconds or 0) / 60), 60)
        return f"{h} u {m:02d} m" if h else f"{m} m"

    templates.env.filters["time"] = fmt_time
    templates.env.filters["duration"] = fmt_duration
    templates.env.filters["hours"] = fmt_hours

    def authed(request: Request) -> bool:
        raw = request.cookies.get(SESSION_COOKIE, "")
        exp_s, _, sig = raw.partition(".")
        if not exp_s.isdigit() or int(exp_s) < time.time():
            return False
        return hmac.compare_digest(sig, _sign(secret, int(exp_s)))

    @app.middleware("http")
    async def guard(request: Request, call_next):
        path = request.url.path
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            # CSRF: schrijfacties alleen vanaf dezelfde origin (naast SameSite=Strict).
            origin = request.headers.get("origin") or request.headers.get("referer") or ""
            host = request.headers.get("host", "")
            if not origin or urlsplit(origin).netloc != host:
                return Response("Forbidden", status_code=403)
        if not path.startswith(PUBLIC_PATHS) and not authed(request):
            if request.headers.get("hx-request"):
                return Response(status_code=401, headers={"HX-Redirect": "/login"})
            return RedirectResponse("/login", status_code=303)
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        if cfg.secure_cookie:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response

    def render(request: Request, name: str, status: int = 200, **ctx) -> HTMLResponse:
        ctx.setdefault("state", bot.state)
        ctx.setdefault("nav", name.split(".")[0])
        return templates.TemplateResponse(request, name, ctx, status_code=status)

    def flash(request: Request, message: str, error: bool = False, status: int = 200) -> HTMLResponse:
        return render(request, "partials/flash.html", status=status, message=message, error=error)

    # --- login ---

    @app.get("/login")
    async def login_page(request: Request):
        return render(request, "login.html", disabled=not cfg.admin_password)

    @app.post("/login")
    async def login(request: Request):
        ip = request.client.host if request.client else "?"
        now = time.time()
        q = attempts[ip]
        while q and q[0] < now - LOGIN_WINDOW:
            q.popleft()
        if len(q) >= LOGIN_MAX_ATTEMPTS:
            return render(request, "login.html", status=429, error="Te veel pogingen, probeer het later opnieuw.",
                          disabled=not cfg.admin_password)
        form = await request.form()
        if not _same_password(str(form.get("password", "")), cfg.admin_password):
            q.append(now)
            db.log("warning", "web", "mislukte login")
            return render(request, "login.html", status=401, error="Onjuist wachtwoord.", disabled=not cfg.admin_password)
        q.clear()
        exp = int(now) + SESSION_TTL
        resp = RedirectResponse("/", status_code=303)
        resp.set_cookie(SESSION_COOKIE, f"{exp}.{_sign(secret, exp)}", max_age=SESSION_TTL, httponly=True,
                        samesite="strict", secure=cfg.secure_cookie)
        return resp

    @app.post("/logout")
    async def logout():
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(SESSION_COOKIE)
        return resp

    @app.get("/healthz")
    async def healthz():
        return JSONResponse({"ok": True, "bridge": bot.state.bridge_up, "teamspeak": bot.state.connected})

    # --- dashboard ---

    @app.get("/")
    async def dashboard(request: Request):
        return render(request, "dashboard.html", log=db.recent_log(40))

    @app.get("/partials/status")
    async def status_partial(request: Request):
        return render(request, "partials/status.html", player=bot.player)

    @app.get("/partials/log")
    async def log_partial(request: Request):
        return render(request, "partials/log.html", log=db.recent_log(40))

    @app.post("/say")
    async def say(request: Request):
        form = await request.form()
        text = " ".join(str(form.get("text", "")).split())
        if not text or len(text) > 500:
            return flash(request, "Tekst is leeg of langer dan 500 tekens.", error=True, status=400)
        item = await bot.say(text, source="web")
        if item is None:
            return flash(request, "TTS mislukt, zie het logboek.", error=True, status=502)
        return flash(request, "Wordt uitgesproken.")

    @app.post("/stop")
    async def stop(request: Request):
        await bot.player.stop()
        return flash(request, "Afspelen gestopt.")

    # --- scripts ---

    def script_order() -> list[str]:
        """Eigen volgorde uit de GUI; nieuwe scripts (na een update) komen achteraan."""
        saved = [i for i in db.get_setting("script_order", []) or [] if i in REGISTRY]
        return saved + [i for i in REGISTRY if i not in saved]

    def script_groups() -> dict:
        items = [(REGISTRY[i], db.get_script(i)[0]) for i in script_order()]
        return {"on": [cls for cls, enabled in items if enabled], "off": [cls for cls, enabled in items if not enabled]}

    @app.get("/scripts")
    async def scripts_page(request: Request):
        return render(request, "scripts.html", **script_groups())

    @app.post("/scripts/order")
    async def order_scripts(request: Request):
        ids = (await request.form()).getlist("order")
        if not ids or len(ids) > len(REGISTRY) or len(set(ids)) != len(ids) or any(i not in REGISTRY for i in ids):
            return flash(request, "Ongeldige volgorde.", error=True, status=400)
        db.set_setting("script_order", ids + [i for i in script_order() if i not in ids])
        return Response(status_code=204)

    @app.post("/scripts/{script_id}/toggle")
    async def toggle_script(request: Request, script_id: str):
        if script_id not in REGISTRY:
            return Response(status_code=404)
        enabled = not db.get_script(script_id)[0]
        db.save_script(script_id, enabled=enabled)
        await bot.reload_script(script_id)
        db.log("info", "web", f"script {script_id} {'aangezet' if enabled else 'uitgezet'}")
        return render(request, "partials/script_groups.html", **script_groups())

    def script_ctx(cls, settings: dict) -> dict:
        from .scripts.base import defaults

        return {
            "cls": cls,
            "values": {**defaults(cls.fields), **settings},
            "sounds": db.list_sounds(),
            "channels": sorted(bot.state.channels.items(), key=lambda kv: kv[1].lower()),
            "online": sorted(bot.state.clients.values(), key=lambda c: c.nick.lower()),
            "quiet_gap": int(bot.setting("quiet_gap_minutes") or 0) if cls.id in AMBIENT_SOURCES else 0,
        }

    @app.get("/scripts/{script_id}")
    async def script_page(request: Request, script_id: str):
        cls = REGISTRY.get(script_id)
        if not cls:
            return Response(status_code=404)
        enabled, settings = db.get_script(script_id)
        return render(request, "script.html", nav="scripts", enabled=enabled, errors={}, **script_ctx(cls, settings))

    @app.post("/scripts/{script_id}")
    async def save_script(request: Request, script_id: str):
        cls = REGISTRY.get(script_id)
        if not cls:
            return Response(status_code=404)
        form = await request.form()
        valid_sounds = {row["id"] for row in db.list_sounds()}
        try:
            settings = parse_form(cls.fields, form, valid_sounds)
            problems = cls.validate(settings)
            if problems:
                raise ValidationError(problems)
        except ValidationError as exc:
            enabled, _ = db.get_script(script_id)
            return render(request, "script.html", status=400, nav="scripts", enabled=enabled, errors=exc.errors,
                          **script_ctx(cls, {}))
        db.save_script(script_id, settings=settings)
        await bot.reload_script(script_id)
        db.log("info", "web", f"instellingen van {script_id} opgeslagen")
        return RedirectResponse(f"/scripts/{script_id}?saved=1", status_code=303)

    @app.get("/scripts/{script_id}/row/{field_key}")
    async def table_row(request: Request, script_id: str, field_key: str):
        cls = REGISTRY.get(script_id)
        fld: Field | None = next((f for f in cls.fields if f.key == field_key and f.type == "table"), None) if cls else None
        if not fld:
            return Response(status_code=404)
        index = int(time.time() * 1000) % 10**9
        channels = sorted(bot.state.channels.items(), key=lambda kv: kv[1].lower())
        return render(request, "partials/table_row.html", f=fld, row={}, index=index, channels=channels)

    @app.get("/empty")
    async def empty():
        return HTMLResponse("")

    # --- geluiden ---

    @app.get("/sounds")
    async def sounds_page(request: Request):
        return render(request, "sounds.html", sounds=db.list_sounds(), max_mb=sound_store.MAX_UPLOAD_BYTES // 2**20)

    @app.post("/sounds")
    async def upload_sound(request: Request):
        form = await request.form(max_files=1, max_part_size=sound_store.MAX_UPLOAD_BYTES + 1024)
        upload = form.get("file")
        if upload is None or isinstance(upload, str):
            return flash(request, "Geen bestand gekozen.", error=True, status=400)
        data = await upload.read(sound_store.MAX_UPLOAD_BYTES + 1)
        title = str(form.get("title") or Path(upload.filename or "").stem)
        try:
            await sound_store.add_sound(db, bot.sounds_dir, data, title)
        except sound_store.SoundError as exc:
            return flash(request, f"Upload mislukt: {exc}", error=True, status=400)
        db.log("info", "web", f"geluid toegevoegd: {title}")
        return Response(status_code=204, headers={"HX-Refresh": "true"})

    @app.post("/sounds/{sound_id}/play")
    async def play_sound(request: Request, sound_id: str):
        if not await bot.play_sound(sound_id, source="web"):
            return flash(request, "Geluid niet gevonden.", error=True, status=404)
        return flash(request, "Wordt afgespeeld.")

    @app.post("/sounds/{sound_id}/delete")
    async def delete_sound(request: Request, sound_id: str):
        sound_store.delete_sound(db, bot.sounds_dir, sound_id)
        return HTMLResponse("")

    @app.post("/sounds/{sound_id}/rename")
    async def rename_sound(request: Request, sound_id: str):
        form = await request.form()
        title = " ".join(str(form.get("title", "")).split())[:120]
        if not title or not db.get_sound(sound_id):
            return flash(request, "Ongeldige naam.", error=True, status=400)
        db.rename_sound(sound_id, title)
        return flash(request, "Naam opgeslagen.")

    # --- instellingen ---

    def settings_ctx() -> dict:
        return {
            "values": {k: bot.setting(k) for k in ("tts_provider", "tts_voice", "tts_lang", "tts_volume",
                                                   "sound_volume", "nickname", "home_channel", "home_password",
                                                   "home_mode", "backup_enabled", "backup_keep",
                                                   "quiet_gap_minutes", "quiet_wait_silence", "tts_gemini_model",
                                                   "tts_gemini_style", "tts_gemini_fallback")},
            "live_voice": bot.assistant.setting("ai_live_voice"),
            "live_voices": LIVE_VOICES,
            "tts_models": TTS_MODELS,
            "tts_usage": bot.tts_usage_today(),
            "tts_status": bot.voice_status(),
            "reasons": GEMINI_REASONS,
            "has_key": bool(os.environ.get("GEMINI_API_KEY", "").strip()),
            "backups": backup.listing(cfg.data_dir),
            "channels": sorted(bot.state.channels.items(), key=lambda kv: kv[1].lower()),
            "home_modes": HOME_MODES,
            "providers": bot.tts.providers,
            "default_nick": cfg.bot_nickname,
        }

    @app.get("/settings")
    async def settings_page(request: Request):
        return render(request, "settings.html", errors={}, **settings_ctx())

    @app.post("/settings")
    async def save_settings(request: Request):
        form = await request.form()
        errors: dict[str, str] = {}
        provider = str(form.get("tts_provider", ""))
        if provider not in bot.tts.providers:
            errors["tts_provider"] = "onbekende provider"
        voice = str(form.get("tts_voice", ""))
        if voice not in {v for v, _ in bot.tts.providers["piper"].voices()}:
            errors["tts_voice"] = "onbekende stem"
        lang = str(form.get("tts_lang", "nl"))
        if lang not in {v for v, _ in bot.tts.providers["google"].voices()}:
            errors["tts_lang"] = "onbekende taal"
        vols = {}
        for key in ("tts_volume", "sound_volume"):
            raw = str(form.get(key, ""))
            if not raw.isdigit() or not 0 <= int(raw) <= 100:
                errors[key] = "moet tussen 0 en 100 liggen"
            else:
                vols[key] = int(raw)
        nick = " ".join(str(form.get("nickname", "")).split())
        if len(nick) > 30 or (nick and len(nick) < 3):
            errors["nickname"] = "3 tot 30 tekens"
        raw_home = str(form.get("home_channel", "")).strip()
        home = int(raw_home) if raw_home.isdigit() else None
        if raw_home and home is None:
            errors["home_channel"] = "ongeldig kanaal"
        home_mode = str(form.get("home_mode", "when_alone"))
        if home_mode not in {m for m, _ in HOME_MODES}:
            errors["home_mode"] = "ongeldige keuze"
        home_password = str(form.get("home_password", ""))
        if len(home_password) > 100:
            errors["home_password"] = "te lang"
        raw_keep = str(form.get("backup_keep", "")).strip()
        if not raw_keep.isdigit() or not 1 <= int(raw_keep) <= 90:
            errors["backup_keep"] = "tussen 1 en 90"
        tts_model = str(form.get("tts_gemini_model", "")) or TTS_MODELS[0][0]
        if tts_model not in {m for m, _ in TTS_MODELS}:
            errors["tts_gemini_model"] = "onbekend model"
        tts_style = " ".join(str(form.get("tts_gemini_style", "")).split())
        if len(tts_style) > 80:
            errors["tts_gemini_style"] = "maximaal 80 tekens"
        gemini_voice = str(form.get("ai_live_voice", "")) or bot.assistant.setting("ai_live_voice")
        if gemini_voice not in LIVE_VOICES:
            errors["ai_live_voice"] = "onbekende stem"
        raw_gap = str(form.get("quiet_gap_minutes", "")).strip()
        if not raw_gap.isdigit() or not 0 <= int(raw_gap) <= 240:
            errors["quiet_gap_minutes"] = "tussen 0 en 240"
        if errors:
            return render(request, "settings.html", status=400, errors=errors, **settings_ctx())
        home_changed = home != bot.setting("home_channel")
        db.set_setting("home_channel", home)
        db.set_setting("home_password", home_password)
        db.set_setting("home_mode", home_mode)
        db.set_setting("backup_enabled", form.get("backup_enabled") == "on")
        db.set_setting("backup_keep", int(raw_keep))
        db.set_setting("tts_gemini_model", tts_model)
        db.set_setting("tts_gemini_style", tts_style)
        db.set_setting("tts_gemini_fallback", form.get("tts_gemini_fallback") == "on")
        db.set_setting("ai_live_voice", gemini_voice)
        db.set_setting("quiet_gap_minutes", int(raw_gap))
        db.set_setting("quiet_wait_silence", form.get("quiet_wait_silence") == "on")
        if home_changed:
            await bot.go_home()
        db.set_setting("tts_provider", provider)
        db.set_setting("tts_voice", voice)
        db.set_setting("tts_lang", lang)
        for key, val in vols.items():
            db.set_setting(key, val)
        if nick != (bot.setting("nickname") or ""):
            await bot.set_nickname(nick)
        db.log("info", "web", "instellingen opgeslagen")
        return RedirectResponse("/settings?saved=1", status_code=303)

    @app.post("/settings/go-home")
    async def go_home(request: Request):
        if not bot.setting("home_channel"):
            return flash(request, "Stel eerst een standaardkanaal in en sla op.", error=True, status=400)
        if not bot.state.connected:
            return flash(request, "De bot is niet verbonden met TeamSpeak.", error=True, status=503)
        moved = await bot.go_home()
        return flash(request, "Bot wordt verplaatst." if moved else "De bot zit al in het standaardkanaal.")

    @app.post("/settings/test-voice")
    async def test_voice(request: Request):
        form = await request.form()
        text = " ".join(str(form.get("text", "")).split())[:300] or "Hallo, ik ben Johan, de huis-DJ."
        if not await bot.say(text, source="web"):
            return flash(request, "TTS mislukt, zie het logboek.", error=True, status=502)
        return flash(request, "Testzin wordt uitgesproken.")

    # --- back-ups ---

    @app.post("/backups/make")
    async def backup_make(request: Request):
        name = await bot.make_backup("handmatig")
        if name is None:
            return flash(request, "Back-up mislukt, zie het logboek.", error=True, status=500)
        return Response(status_code=204, headers={"HX-Refresh": "true"})

    @app.get("/backups/{name}")
    async def backup_download(name: str):
        path = backup.resolve(cfg.data_dir, name)
        if path is None:
            return Response(status_code=404)
        return FileResponse(path, media_type="application/vnd.sqlite3", filename=name)

    @app.post("/backups/{name}/restore")
    async def backup_restore(request: Request, name: str):
        error = await bot.restore_backup(name)
        if error:
            return flash(request, f"Niet teruggezet: {error}.", error=True, status=400)
        return Response(status_code=204, headers={"HX-Refresh": "true"})

    # --- statistieken ---

    @app.get("/stats")
    async def stats_page(request: Request, days: int = 30):
        days = days if days in (7, 30, 90, 365) else 30
        today = datetime.now(tz).date()
        since = (today - timedelta(days=days - 1)).isoformat()
        people = db.query(
            "SELECT s.uid, COALESCE(p.nick, s.uid) AS nick, SUM(s.seconds) AS seconds, SUM(s.afk_seconds) AS afk, "
            "COUNT(*) AS days_seen FROM stats_presence s LEFT JOIN people p ON p.uid = s.uid "
            "WHERE s.day >= ? GROUP BY s.uid ORDER BY seconds DESC LIMIT 100", (since,))
        events: dict[str, dict[str, int]] = defaultdict(dict)
        for r in db.query("SELECT uid, kind, SUM(count) AS n FROM stats_events WHERE day >= ? GROUP BY uid, kind",
                          (since,)):
            events[r["uid"]][r["kind"]] = r["n"]
        per_day = {r["day"]: r for r in db.query(
            "SELECT day, COUNT(*) AS people, SUM(seconds) AS seconds FROM stats_presence WHERE day >= ? "
            "GROUP BY day", (since,))}
        bars = []
        for i in range(days):
            d = (today - timedelta(days=days - 1 - i)).isoformat()
            r = per_day.get(d)
            bars.append({"day": d, "hours": (r["seconds"] if r else 0) / 3600, "people": r["people"] if r else 0})
        peak = max((b["hours"] for b in bars), default=0) or 1
        return render(request, "stats.html", people=people, events=events, bars=bars, peak=peak, days=days,
                      enabled="stats" in bot.scripts, voice=voice_stats(since, days, today))

    def voice_stats(since: str, days: int, today) -> dict:
        per_day: dict[str, dict[str, int]] = defaultdict(dict)
        totals: dict[str, int] = defaultdict(int)
        for r in db.tts_usage(since):
            per_day[r["day"]][r["kind"]] = r["count"]
            totals[r["kind"]] += r["count"]
        bars = []
        for i in range(days):
            d = (today - timedelta(days=days - 1 - i)).isoformat()
            u = per_day.get(d, {})
            bars.append({"day": d, "google": u.get("gemini", 0) + u.get("cached", 0),
                         "piper": u.get("fallback", 0) + u.get("local", 0), **u})
        peak = max((b["google"] + b["piper"] for b in bars), default=0)
        return {"totals": totals, "bars": bars, "peak": peak or 1, "any": peak > 0,
                "status": bot.voice_status(), "provider": bot.setting("tts_provider"),
                "reasons": GEMINI_REASONS, "models": TTS_MODELS}

    # --- mensen ---

    def online_uids() -> dict[str, int]:
        return {c.uid: c.channel for c in bot.state.clients.values() if c.uid}

    def get_person_or_none(uid: str):
        return db.get_person(uid) if uid and len(uid) <= 64 else None

    @app.get("/people")
    async def people_page(request: Request):
        online = online_uids()
        people = sorted(db.list_people(), key=lambda p: (p["uid"] not in online, -p["last_seen"]))
        return render(request, "people.html", people=people, online=online, sounds=db.list_sounds())

    @app.post("/people/save")
    async def people_save(request: Request):
        form = await request.form()
        person = get_person_or_none(str(form.get("uid", "")))
        if not person:
            return flash(request, "Onbekende gebruiker.", error=True, status=404)
        spoken = " ".join(str(form.get("spoken", "")).split())
        if len(spoken) > 60:
            return flash(request, "Uitspraak mag maximaal 60 tekens zijn.", error=True, status=400)
        sound = str(form.get("sound", "")) or None
        if sound and not db.get_sound(sound):
            return flash(request, "Onbekend geluid.", error=True, status=400)
        db.update_person(person["uid"], spoken, sound)
        return flash(request, f"Opgeslagen voor {person['nick'] or person['uid']}.")

    @app.post("/people/say")
    async def people_say(request: Request):
        form = await request.form()
        person = get_person_or_none(str(form.get("uid", "")))
        if not person:
            return flash(request, "Onbekende gebruiker.", error=True, status=404)
        spoken = " ".join(str(form.get("spoken", "")).split())[:60] or person["spoken"] or person["nick"]
        if not await bot.say(f"Hallo {spoken}!", source="web"):
            return flash(request, "TTS mislukt, zie het logboek.", error=True, status=502)
        return flash(request, f"Johan zegt: Hallo {spoken}!")

    @app.get("/people/view")
    async def person_page(request: Request, uid: str = ""):
        person = get_person_or_none(uid)
        if not person:
            return RedirectResponse("/people", status_code=303)
        return render(request, "person.html", nav="people", person=person, memories=db.memories(uid),
                      privacy_since=db.privacy_since(uid),
                      online=uid in online_uids())

    @app.post("/people/memory/add")
    async def memory_add(request: Request):
        form = await request.form()
        person = get_person_or_none(str(form.get("uid", "")))
        fact = " ".join(str(form.get("fact", "")).split())
        if not person or not fact or len(fact) > 200:
            return flash(request, "Feit is leeg of te lang (max. 200 tekens).", error=True, status=400)
        if not db.add_memory(person["uid"], fact, "web"):
            return flash(request, "Deze persoon heeft privacy aan: Johan onthoudt niets.", error=True, status=400)
        return Response(status_code=204, headers={"HX-Refresh": "true"})

    @app.post("/people/privacy")
    async def person_privacy(request: Request):
        form = await request.form()
        person = get_person_or_none(str(form.get("uid", "")))
        on = str(form.get("on", ""))
        if not person or on not in ("0", "1"):
            return flash(request, "Ongeldig verzoek.", error=True, status=400)
        await bot.set_privacy(person["uid"], on == "1", by_admin=True)
        for c in list(bot.state.clients.values()):
            if c.uid == person["uid"]:
                await bot.chat_client(c.clid, "De beheerder heeft privacy voor je " + (
                    "aangezet: Johan doet niets meer met je stem en is vergeten wat hij over je wist."
                    if on == "1" else "uitgezet: Johan luistert weer als je 'Hé Johan' zegt."))
        return Response(status_code=204, headers={"HX-Refresh": "true"})

    @app.post("/people/memory/delete")
    async def memory_delete(request: Request):
        form = await request.form()
        raw = str(form.get("id", ""))
        if raw.isdigit():
            db.delete_memory(int(raw), str(form.get("uid", "")))
        return HTMLResponse("")

    @app.post("/people/delete")
    async def person_delete(request: Request):
        form = await request.form()
        person = get_person_or_none(str(form.get("uid", "")))
        if person:
            db.delete_person(person["uid"])
            db.log("info", "web", f"persoon {person['nick']} en bijbehorende herinneringen verwijderd")
        return Response(status_code=204, headers={"HX-Redirect": "/people"})

    # --- AI ---

    def ai_ctx() -> dict:
        a = bot.assistant
        return {
            "values": {k: a.setting(k) for k in AI_DEFAULTS},
            "key_set": bool(api_key()),
            "usage": a.usage_today(),
            "stt_ready": a.stt.ready,
            "stt_error": a.stt.error,
            "last_error": a.last_error,
            "default_persona": DEFAULT_PERSONA,
            "live_voices": LIVE_VOICES,
            "live_active": a.live.client.nick if a.live is not None and a.live.active else None,
            "diag_log": [r for r in db.recent_log(300) if r["source"] == "diagnose"][:40],
        }

    @app.get("/ai")
    async def ai_page(request: Request):
        return render(request, "ai.html", errors={}, **ai_ctx())

    @app.post("/ai")
    async def save_ai(request: Request):
        form = await request.form()
        errors: dict[str, str] = {}

        def lines(name: str, max_items: int, max_len: int) -> list[str]:
            items = [ln.strip() for ln in str(form.get(name, "")).splitlines() if ln.strip()]
            if len(items) > max_items or any(len(i) > max_len for i in items):
                errors[name] = f"maximaal {max_items} regels van {max_len} tekens"
            return items

        def number(name: str, lo: int, hi: int) -> int:
            raw = str(form.get(name, "")).strip()
            if not raw.isdigit() or not lo <= int(raw) <= hi:
                errors[name] = f"tussen {lo} en {hi}"
                return lo
            return int(raw)

        model = str(form.get("ai_model", "")).strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9.\-]{2,79}", model):
            errors["ai_model"] = "ongeldige modelnaam"
        text_model = str(form.get("ai_text_model", "")).strip()
        if text_model and not re.fullmatch(r"[a-z0-9][a-z0-9.\-]{2,79}", text_model):
            errors["ai_text_model"] = "ongeldige modelnaam"
        fallback = str(form.get("ai_fallback_model", "")).strip()
        if fallback and not re.fullmatch(r"[a-z0-9][a-z0-9.\-]{2,79}", fallback):
            errors["ai_fallback_model"] = "ongeldige modelnaam"
        persona = str(form.get("ai_persona", "")).strip() or DEFAULT_PERSONA
        if len(persona) > 2000:
            errors["ai_persona"] = "maximaal 2000 tekens"
        wake = [w.lower() for w in lines("ai_wake_words", 10, 20)]
        if not wake or any(not re.fullmatch(r"[a-zà-ÿ]{2,20}", w) for w in wake):
            errors["ai_wake_words"] = "één woord per regel, alleen letters"
        mode = str(form.get("ai_mode", "qa"))
        if mode not in ("qa", "live"):
            errors["ai_mode"] = "ongeldige keuze"
        live_model = str(form.get("ai_live_model", "")).strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9.\-]{2,79}", live_model):
            errors["ai_live_model"] = "ongeldige modelnaam"
        live_voice = str(form.get("ai_live_voice", ""))
        if live_voice not in LIVE_VOICES:
            errors["ai_live_voice"] = "onbekende stem"
        ack = " ".join(str(form.get("ai_ack", "")).split())
        if len(ack) > 100:
            errors["ai_ack"] = "maximaal 100 tekens"
        values = {
            "ai_enabled": form.get("ai_enabled") == "on",
            "ai_model": model,
            "ai_fallback_model": fallback,
            "ai_text_model": text_model,
            "ai_persona": persona,
            "ai_wake_words": wake,
            "ai_mode": mode,
            "ai_live_model": live_model,
            "ai_live_voice": live_voice,
            "ai_live_idle": number("ai_live_idle", 5, 120),
            "ai_live_pause": number("ai_live_pause", 300, 3000),
            "ai_ack": ack,
            "ai_max_sentences": number("ai_max_sentences", 1, 10),
            "ai_chat_reply": form.get("ai_chat_reply") == "on",
            "ai_private_chat": form.get("ai_private_chat") == "on",
            "ai_user_cooldown": number("ai_user_cooldown", 0, 3600),
            "ai_daily_limit": number("ai_daily_limit", 0, 1000000),
            "ai_allowed_uids": lines("ai_allowed_uids", 200, 64),
            "ai_diag_uids": lines("ai_diag_uids", 10, 64),
            "ai_share_names": form.get("ai_share_names") == "on",
            "ai_memory": form.get("ai_memory") == "on",
            "ai_stop_mute": number("ai_stop_mute", 0, 60),
        }
        if errors:
            ctx = ai_ctx()
            ctx["values"] = values
            return render(request, "ai.html", status=400, errors=errors, **ctx)
        for key, value in values.items():
            db.set_setting(key, value)
        await bot.assistant.apply_settings()
        db.log("info", "web", f"AI-instellingen opgeslagen (AI {'aan' if values['ai_enabled'] else 'uit'})")
        return RedirectResponse("/ai?saved=1", status_code=303)

    @app.post("/ai/ask")
    async def ai_ask(request: Request):
        form = await request.form()
        text = " ".join(str(form.get("text", "")).split())
        if not text or len(text) > 500:
            return flash(request, "Vraag is leeg of langer dan 500 tekens.", error=True, status=400)
        if not api_key():
            return flash(request, "GEMINI_API_KEY is niet ingesteld.", error=True, status=400)
        result = await bot.assistant.answer(Client(0, "__web__", "de beheerder", bot.state.channel), text=text)
        if result is None:
            return flash(request, "Mislukt, zie het logboek.", error=True, status=502)
        return flash(request, f"Johan: {result['answer'] or '(geen antwoord)'}")

    @app.get("/ai/models")
    async def ai_models(request: Request):
        if not api_key():
            return HTMLResponse('<p class="muted">Stel eerst GEMINI_API_KEY in.</p>')
        try:
            models = await asyncio.to_thread(gemini.list_models, api_key())
        except gemini.LLMError as exc:
            return render(request, "partials/flash.html", message=str(exc), error=True)
        return render(request, "partials/models.html", models=models)

    return app

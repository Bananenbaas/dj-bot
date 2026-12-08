"""Actuele info zonder sleutel: weer via Open-Meteo, samenvattingen via Wikipedia."""
from __future__ import annotations

import html.parser
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

USER_AGENT = "dj-bot/1.0 (+https://github.com/Bananenbaas/dj-bot)"
TIMEOUT = 8
WEATHER_TTL = 15 * 60  # Open-Meteo werkt per kwartier bij
MAX_PLACES = 500

# WMO-weercodes (Open-Meteo) in spreektaal.
WMO = {
    0: "onbewolkt", 1: "overwegend helder", 2: "half bewolkt", 3: "bewolkt", 45: "mist", 48: "mist met rijp",
    51: "lichte motregen", 53: "motregen", 55: "dichte motregen", 56: "lichte ijzel", 57: "ijzel",
    61: "lichte regen", 63: "regen", 65: "zware regen", 66: "lichte ijzel", 67: "zware ijzel",
    71: "lichte sneeuw", 73: "sneeuw", 75: "zware sneeuw", 77: "korrelsneeuw",
    80: "lichte buien", 81: "buien", 82: "zware buien", 85: "sneeuwbuien", 86: "zware sneeuwbuien",
    95: "onweer", 96: "onweer met hagel", 99: "zwaar onweer met hagel",
}
MONTHS = ["januari", "februari", "maart", "april", "mei", "juni", "juli", "augustus", "september", "oktober",
          "november", "december"]
FACTS_TTL = 7 * 24 * 3600  # de weetjes per dag veranderen zelden
WEEKDAYS = ["maandag", "dinsdag", "woensdag", "donderdag", "vrijdag", "zaterdag", "zondag"]


class InfoError(Exception):
    pass


def _get(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return json.loads(resp.read(2 * 1024 * 1024))
    except urllib.error.HTTPError as exc:
        raise InfoError(f"HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise InfoError(f"niet bereikbaar ({exc})") from exc


_lock = threading.Lock()
_places: dict[str, tuple[str, float, float] | None] = {}
_forecasts: dict[tuple[float, float], tuple[float, dict]] = {}


def geocode(place: str) -> tuple[str, float, float] | None:
    key = place.strip().lower()
    with _lock:
        if key in _places:
            return _places[key]
    q = urllib.parse.urlencode({"name": place.strip(), "count": 1, "language": "nl", "format": "json"})
    data = _get(f"https://geocoding-api.open-meteo.com/v1/search?{q}")
    hit = (data.get("results") or [None])[0]
    try:
        found = (hit.get("name") or place, float(hit["latitude"]), float(hit["longitude"])) if hit else None
    except (KeyError, TypeError, ValueError) as exc:
        raise InfoError("onverwacht antwoord van de plaatsenzoeker") from exc
    with _lock:
        if len(_places) >= MAX_PLACES:
            _places.clear()
        _places[key] = found
    return found


def _forecast(lat: float, lon: float, tz: str) -> dict:
    key = (round(lat, 2), round(lon, 2))
    with _lock:
        hit = _forecasts.get(key)
        if hit and time.monotonic() - hit[0] < WEATHER_TTL:
            return hit[1]
    q = urllib.parse.urlencode({
        "latitude": lat, "longitude": lon, "timezone": tz, "forecast_days": 7, "wind_speed_unit": "kmh",
        "current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m,precipitation",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,"
                 "precipitation_sum,wind_speed_10m_max",
    })
    data = _get(f"https://api.open-meteo.com/v1/forecast?{q}")
    with _lock:
        if len(_forecasts) >= MAX_PLACES:
            _forecasts.clear()
        _forecasts[key] = (time.monotonic(), data)
    return data


def _deg(value) -> str:
    """Zo dat de spraakmotor het goed uitspreekt ('min 3' in plaats van '-3')."""
    n = round(value or 0)
    return f"min {-n}" if n < 0 else str(n)


def _which_day(day: str, today: date) -> date | None:
    """'' / nu / vandaag / morgen / overmorgen / een weekdag → datum (None = nu)."""
    d = day.strip().lower()
    if d in ("", "nu", "now", "op dit moment"):
        return None
    if d in ("vandaag", "today"):
        return today
    if d in ("morgen", "tomorrow"):
        return today + timedelta(days=1)
    if d == "overmorgen":
        return today + timedelta(days=2)
    for i, name in enumerate(WEEKDAYS):
        if d.startswith(name[:2]) and name.startswith(d[:3]):
            ahead = (i - today.weekday()) % 7
            return today + timedelta(days=ahead)
    try:
        return date.fromisoformat(d)
    except ValueError:
        return None


def weather(place: str, day: str, tz: str) -> str:
    """Blokkerend. Korte beschrijving in het Nederlands, of InfoError."""
    try:
        return _weather(place, day, tz)
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise InfoError("onverwacht antwoord van de weerdienst") from exc


def _weather(place: str, day: str, tz: str) -> str:
    found = geocode(place)
    if not found:
        raise InfoError(f"plaats '{place}' niet gevonden")
    name, lat, lon = found
    data = _forecast(lat, lon, tz)
    today = datetime.now().astimezone().date()
    daily = data.get("daily") or {}
    dates = daily.get("time") or []
    if dates:
        today = date.fromisoformat(dates[0])
    target = _which_day(day, today)
    if target is None:
        cur = data.get("current") or {}
        return (f"{name}, nu: {WMO.get(cur.get('weather_code'), 'onbekend weer')}, "
                f"{_deg(cur.get('temperature_2m'))} graden (voelt als {_deg(cur.get('apparent_temperature'))}), "
                f"wind {round(cur.get('wind_speed_10m') or 0)} km/u, neerslag {cur.get('precipitation') or 0} mm.")
    iso = target.isoformat()
    if iso not in dates:
        raise InfoError("zo ver vooruit is er geen verwachting (maximaal een week)")
    i = dates.index(iso)

    def val(k):
        return (daily.get(k) or [None] * len(dates))[i]

    label = "vandaag" if target == today else "morgen" if target == today + timedelta(days=1) else \
        WEEKDAYS[target.weekday()]
    return (f"{name}, {label}: {WMO.get(val('weather_code'), 'onbekend weer')}, "
            f"{_deg(val('temperature_2m_min'))} tot {_deg(val('temperature_2m_max'))} graden, "
            f"kans op neerslag {val('precipitation_probability_max') or 0} procent "
            f"({val('precipitation_sum') or 0} mm), wind tot {round(val('wind_speed_10m_max') or 0)} km/u.")


def wiki(topic: str, lang: str = "nl", max_chars: int = 700) -> str:
    """Blokkerend. Samenvatting van het best passende Wikipedia-artikel, of InfoError."""
    lang = lang if lang.isalpha() and len(lang) <= 3 else "nl"
    q = urllib.parse.urlencode({"action": "query", "list": "search", "srsearch": topic.strip(), "srlimit": 1,
                                "format": "json"})
    hits = (_get(f"https://{lang}.wikipedia.org/w/api.php?{q}").get("query") or {}).get("search") or []
    if not hits:
        raise InfoError(f"niets gevonden over '{topic}'")
    title = hits[0]["title"]
    page = _get(f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/"
                + urllib.parse.quote(title.replace(" ", "_"), safe=""))
    extract = " ".join(str(page.get("extract") or "").split())
    if not extract:
        raise InfoError(f"geen samenvatting voor '{title}'")
    if len(extract) > max_chars:
        cut = extract[:max_chars]
        extract = cut[:cut.rfind(". ") + 1] or cut
    return f"{title}: {extract}"


class _Items(html.parser.HTMLParser):
    """Tekst van elke <li>, zonder voetnoten."""

    def __init__(self) -> None:
        super().__init__()
        self.items: list[str] = []
        self._buf: list[str] | None = None
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag == "li":
            self._buf = []
        elif tag in ("sup", "style", "script"):
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in ("sup", "style", "script"):
            self._skip = max(0, self._skip - 1)
        elif tag == "li" and self._buf is not None:
            self.items.append(" ".join("".join(self._buf).split()))
            self._buf = None

    def handle_data(self, data):
        if self._buf is not None and not self._skip:
            self._buf.append(data)


_facts: dict[tuple[int, int], tuple[float, list[str]]] = {}


def facts(day: int, month: int) -> list[str]:
    """Blokkerend. De weetjes van "Wist je dat..." op de hoofdpagina van de Nederlandse Wikipedia voor die dag,
    als hele zin ("Wist je dat ...?"). InfoError als de pagina niet te halen is."""
    key = (day, month)
    with _lock:
        hit = _facts.get(key)
    if hit and time.time() - hit[0] < FACTS_TTL:
        return hit[1]
    page = f"Sjabloon:Hoofdpagina - wist je dat {day} {MONTHS[month - 1]}"
    q = urllib.parse.urlencode({"action": "parse", "page": page, "prop": "text", "format": "json",
                                "formatversion": 2, "disablelimitreport": 1})
    data = _get(f"https://nl.wikipedia.org/w/api.php?{q}")
    if "error" in data:
        raise InfoError(f"Wikipedia: {data['error'].get('code', 'fout')}")
    parser = _Items()
    parser.feed(str((data.get("parse") or {}).get("text") or ""))
    out = []
    for item in parser.items:
        # Een weetje begint met "..." en is een vraag; de rest zijn kopjes van de hoofdpagina.
        if item.startswith("...") and item.endswith("?") and 15 <= len(item) <= 400:
            out.append("Wist je dat " + item.lstrip(". ").strip())
    with _lock:
        _facts[key] = (time.time(), out)
    return out

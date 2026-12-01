"""Minimale Twitch Helix-client (app access token via client credentials)."""
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

TOKEN_URL = "https://id.twitch.tv/oauth2/token"
STREAMS_URL = "https://api.twitch.tv/helix/streams"


class TwitchError(Exception):
    pass


def credentials() -> tuple[str, str]:
    return os.environ.get("TWITCH_CLIENT_ID", "").strip(), os.environ.get("TWITCH_CLIENT_SECRET", "").strip()


class Twitch:
    def __init__(self):
        self._token = ""
        self._expires = 0.0
        self._lock = threading.Lock()

    def _get_token(self, client_id: str, secret: str, force: bool = False) -> str:
        with self._lock:
            if self._token and not force and time.time() < self._expires - 300:
                return self._token
            data = urllib.parse.urlencode(
                {"client_id": client_id, "client_secret": secret, "grant_type": "client_credentials"}
            ).encode()
            try:
                with urllib.request.urlopen(urllib.request.Request(TOKEN_URL, data=data, method="POST"), timeout=15) as r:
                    body = json.loads(r.read(65536))
            except urllib.error.HTTPError as exc:
                raise TwitchError(f"Twitch-token geweigerd (HTTP {exc.code}): controleer Client ID en Secret") from exc
            except (urllib.error.URLError, TimeoutError) as exc:
                raise TwitchError(f"Twitch onbereikbaar: {exc}") from exc
            self._token = body.get("access_token", "")
            self._expires = time.time() + int(body.get("expires_in", 3600))
            if not self._token:
                raise TwitchError("Twitch gaf geen token")
            return self._token

    def live_streams(self, logins: list[str]) -> dict[str, dict]:
        """Blokkerend. Geeft {login: stream} voor de streamers die nu live zijn."""
        client_id, secret = credentials()
        if not client_id or not secret:
            raise TwitchError("TWITCH_CLIENT_ID en TWITCH_CLIENT_SECRET ontbreken")
        logins = [login.lower() for login in logins if login][:100]
        if not logins:
            return {}
        query = urllib.parse.urlencode([("user_login", login) for login in logins] + [("first", "100")])
        for attempt in (1, 2):
            token = self._get_token(client_id, secret, force=attempt == 2)
            req = urllib.request.Request(f"{STREAMS_URL}?{query}",
                                         headers={"Client-Id": client_id, "Authorization": f"Bearer {token}"})
            try:
                with urllib.request.urlopen(req, timeout=15) as r:
                    body = json.loads(r.read(1 << 20))
                return {s["user_login"].lower(): s for s in body.get("data", []) if s.get("type") == "live"}
            except urllib.error.HTTPError as exc:
                if exc.code == 401 and attempt == 1:
                    continue  # token verlopen of ingetrokken: één keer vernieuwen
                raise TwitchError(f"Twitch-API fout (HTTP {exc.code})") from exc
            except (urllib.error.URLError, TimeoutError) as exc:
                raise TwitchError(f"Twitch onbereikbaar: {exc}") from exc
        return {}

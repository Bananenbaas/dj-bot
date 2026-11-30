import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Config:
    data_dir: Path
    bridge_host: str
    bridge_port: int
    bridge_token: str
    admin_password: str
    timezone: str
    secure_cookie: bool
    bot_nickname: str
    web_port: int


def load() -> Config:
    data_dir = Path(os.environ.get("DJBOT_DATA_DIR", "/data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    return Config(
        data_dir=data_dir,
        bridge_host=os.environ.get("DJBOT_BRIDGE_HOST", "djbot-connector"),
        bridge_port=int(os.environ.get("DJBOT_BRIDGE_PORT", "7600")),
        bridge_token=os.environ.get("DJBOT_BRIDGE_TOKEN", ""),
        admin_password=os.environ.get("ADMIN_PASSWORD", ""),
        timezone=os.environ.get("TZ", "Europe/Amsterdam") or "Europe/Amsterdam",
        secure_cookie=os.environ.get("WEB_SECURE_COOKIE", "false").lower() == "true",
        bot_nickname=os.environ.get("BOT_NICKNAME", "Huis DJ Johan"),
        web_port=int(os.environ.get("WEB_PORT", "8080")),
    )

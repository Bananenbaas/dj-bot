import logging
import os
from contextlib import asynccontextmanager

import uvicorn

from . import config
from .db import Database
from .runtime import Bot
from .web import create_app


def build_app():
    logging.basicConfig(level=os.environ.get("DJBOT_LOG_LEVEL", "INFO").upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = config.load()
    db = Database(cfg.data_dir / "djbot.sqlite")
    bot = Bot(cfg, db)

    @asynccontextmanager
    async def lifespan(_app):
        await bot.start()
        yield
        await bot.stop()

    return create_app(bot, lifespan), cfg


def main() -> None:
    app, cfg = build_app()
    uvicorn.run(app, host="0.0.0.0", port=cfg.web_port, proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()

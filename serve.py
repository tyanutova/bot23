"""Только API и фоновая задача, без Telegram: для стенда проверки."""
import asyncio
import logging

from aiohttp import web

import config
import db
import worker
from web import create_app


async def main():
    db.init_db()
    runner = web.AppRunner(create_app())
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", config.HTTP_PORT).start()
    await worker.run()


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    asyncio.run(main())

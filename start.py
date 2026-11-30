import asyncio
import logging
import logging.handlers
import os

from typing import List, Optional

import discord
from discord.ext import commands
from aiohttp import ClientSession
from dotenv import load_dotenv

from bot import CSGDiscordBot
from config import STATUSES


async def main():
    load_dotenv()

    # The ROOT logger gets the file handler, so discord.log also captures wavelink,
    # the bot's own messages and asyncio errors, not just discord.py's.
    logger = logging.getLogger()
    logger.setLevel(logging.INFO)

    handler = logging.handlers.RotatingFileHandler(
        filename="discord.log",
        encoding="utf-8",
        maxBytes=32 * 1024 * 1024,
        backupCount=5,
    )
    dt_fmt = "%Y-%m-%d %H:%M:%S"
    formatter = logging.Formatter(
        "[{asctime}] [{levelname:<8}] {name}: {message}", dt_fmt, style="{"
    )
    handler.setFormatter(formatter)
    logger.addHandler(handler)

    discord.utils.setup_logging(formatter=formatter)

    async with ClientSession():
        extensions = ["owner", "guild", "fun", "default", "music", "birthday"]

        debug_mode = os.getenv("DEBUG_MODE") == "1"

        intents = discord.Intents.default()
        intents.message_content = True

        async with CSGDiscordBot(
            intents=intents,
            statuses=STATUSES,
            extensions=extensions,
            testing_guild=os.getenv("TEST_GUILD"),
            debug_mode=debug_mode,
        ) as bot:
            await bot.start(os.getenv("CSGDISCORDBOT_TOKEN"))


if __name__ == "__main__":
    asyncio.run(main())
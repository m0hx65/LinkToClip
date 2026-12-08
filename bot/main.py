from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiohttp.web_runner import AppRunner

from bot.handlers.download import router as download_router
from bot.health_server import start_if_configured
from bot.middlewares import SettingsMiddleware
from services import ig_meta, ig_stories, mtproto_sender, tiktok_web
from services.downloader import close_http_session
from utils.config import load_settings
from utils.logging_setup import setup_logging

logger = logging.getLogger(__name__)


async def main() -> None:
    settings = load_settings()
    setup_logging(settings.log_level)
    settings.temp_dir.mkdir(parents=True, exist_ok=True)

    bot = Bot(
        settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())
    dp.update.middleware.register(SettingsMiddleware(settings))
    dp.include_router(download_router)

    logger.info("Bot starting")
    if settings.mtproto_enabled:
        logger.info("MTProto large-file uploads enabled (up to ~2 GB, no splitting)")
    else:
        logger.info(
            "API_ID/API_HASH not set — videos over ~50 MB will be split into parts. "
            "Get credentials at https://my.telegram.org to send large files whole."
        )
    logger.info(
        "Using long polling (getUpdates). Run only one process with this BOT_TOKEN — e.g. stop a "
        "local run if the bot is deployed on Render, or scale duplicate workers to one. "
        "TelegramConflictError means another instance is still polling."
    )
    http_runner: AppRunner | None = await start_if_configured()
    try:
        await dp.start_polling(bot)
    finally:
        await ig_stories.close_client()
        await ig_meta.close_client()
        await tiktok_web.close_client()
        await mtproto_sender.close_client()
        await close_http_session()
        if http_runner is not None:
            await http_runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())

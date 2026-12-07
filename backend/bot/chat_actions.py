import asyncio
import logging
from contextlib import asynccontextmanager, suppress

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

logger = logging.getLogger(__name__)


async def _send_typing(bot: Bot, chat_id: int):
    try:
        await bot.send_chat_action(chat_id=chat_id, action="typing")
    except TelegramAPIError:
        logger.debug("Could not send Telegram typing action for chat %s", chat_id, exc_info=True)


async def _refresh_typing(bot: Bot, chat_id: int):
    while True:
        await asyncio.sleep(4)
        await _send_typing(bot, chat_id)


@asynccontextmanager
async def typing_action(bot: Bot, chat_id: int):
    await _send_typing(bot, chat_id)
    task = asyncio.create_task(_refresh_typing(bot, chat_id))
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

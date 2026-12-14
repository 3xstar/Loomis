"""Telegram command menus and client-side relay operations."""

import logging

import httpx
from aiogram.exceptions import TelegramAPIError
from aiogram.types import (
    BotCommand, BotCommandScopeAllPrivateChats, BotCommandScopeChat, BotCommandScopeDefault,
    ErrorEvent, LinkPreviewOptions, MessageEntity,
)
from aiogram.utils.deep_linking import create_start_link
from fastapi import HTTPException

from backend.services.relay import private_telegram_relay_enabled, relay_error_detail, relay_request

from .i18n import COMMAND_DESCRIPTIONS, MAIN_MENU, ONBOARDING, WELCOME, bot_language, translate
from .keyboards import main_menu


logger = logging.getLogger(__name__)
chat_languages: dict[tuple[int, int], str] = {}


async def log_update_error(event: ErrorEvent) -> bool:
    logger.error("Telegram update %s failed.", event.update.update_id, exc_info=event.exception)
    return True


async def clear_global_commands(bot) -> None:
    for scope in (BotCommandScopeDefault(), BotCommandScopeAllPrivateChats()):
        try:
            await bot.delete_my_commands(scope=scope)
        except TelegramAPIError as exc:
            logger.warning("Could not clear Telegram commands for scope %s (%s).", scope.type, type(exc).__name__)


async def set_chat_commands(bot, chat_id: int, language: str | None = None) -> None:
    scope = BotCommandScopeChat(chat_id=chat_id)
    if language is None:
        await bot.delete_my_commands(scope=scope)
        chat_languages.pop((bot.id, chat_id), None)
        return
    await bot.set_my_commands([
        BotCommand(command=command, description=labels[language == "en"])
        for command, labels in COMMAND_DESCRIPTIONS.items()
    ], scope=scope)
    chat_languages[(bot.id, chat_id)] = language


async def send_help_link(message, text):
    localized = translate(text)
    prefix = localized.partition("/help")[0]
    await message.answer(localized, entities=[
        MessageEntity(type="bot_command", offset=len(prefix.encode("utf-16-le")) // 2, length=len("/help")),
    ])


async def send_onboarding(message, session, account):
    if not account.telegram_onboarded:
        link = await create_start_link(message.bot, "help")
        await message.answer(
            translate(ONBOARDING).format(link),
            parse_mode="HTML", link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        account.telegram_onboarded = True
        await session.commit()


async def send_navigation(bot, chat_id: int, language: str, *, signed_in: bool,
                          text: str | None = None) -> None:
    await set_chat_commands(bot, chat_id, language if signed_in else None)
    locale = bot_language.set(language)
    try:
        await bot.send_message(
            chat_id, translate(text or (MAIN_MENU if signed_in else WELCOME)),
            reply_markup=main_menu(signed_in),
            parse_mode="HTML" if not signed_in and not text else None,
        )
    finally:
        bot_language.reset(locale)


async def refresh_local_navigation(bot, chat_id: int, language: str, *, signed_in: bool) -> None:
    try:
        await send_navigation(bot, chat_id, language, signed_in=signed_in)
    except TelegramAPIError:
        logger.warning("Could not refresh local Telegram navigation for chat %s.", chat_id)


async def telegram_relay(path: str, **body) -> dict:
    try:
        result = await relay_request(f"telegram/{path}", body)
        if path == "start" and not result.get("username"):
            raise ValueError("Telegram relay did not return a bot username")
        return result
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(503, relay_error_detail(exc)) from exc


async def telegram_event(key: str) -> dict:
    return await telegram_relay("poll", key=key)


async def refresh_relay_navigation(telegram_id: int, language: str, *, signed_in: bool) -> None:
    if not private_telegram_relay_enabled():
        return
    try:
        await telegram_relay("navigation", telegram_id=telegram_id, language=language, signed_in=signed_in)
    except HTTPException:
        logger.warning("Could not refresh the Telegram navigation after an account change.")

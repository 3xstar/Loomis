"""Telegram command menus and client-side relay operations."""

import logging

import httpx
from aiogram.types import BotCommand, BotCommandScopeChat
from fastapi import HTTPException

from backend.services.relay import relay_request


logger = logging.getLogger(__name__)
COMMANDS = (
    ("start", "Главное меню и статус", "Main menu & status"),
    ("projects", "Мои проекты", "My projects"),
    ("new_project", "Создать проект", "Create project"),
    ("hub", "Хаб моделей и агентов", "Model & agent hub"),
    ("settings", "Настройки аккаунта", "Account settings"),
)


async def set_chat_commands(bot, chat_id: int, language: str | None = None) -> None:
    scope = BotCommandScopeChat(chat_id=chat_id)
    if language is None:
        await bot.delete_my_commands(scope=scope)
        return
    await bot.set_my_commands([
        BotCommand(command=command, description=en if language == "en" else ru)
        for command, ru, en in COMMANDS
    ], scope=scope)


async def telegram_relay(path: str, **body) -> dict:
    try:
        return await relay_request(f"telegram/{path}", body)
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(503, "Релей-сервер Telegram недоступен.") from exc


async def telegram_event(key: str) -> dict:
    return await telegram_relay("poll", key=key)


async def refresh_relay_navigation(telegram_id: int, language: str, *, signed_in: bool) -> None:
    try:
        await telegram_relay("navigation", telegram_id=telegram_id, language=language, signed_in=signed_in)
    except HTTPException:
        logger.warning("Could not refresh the Telegram navigation after an account change.")

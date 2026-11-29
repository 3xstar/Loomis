from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select

from backend.bot.i18n import bot_language
from backend.bot.runner import chat_languages, refresh_local_navigation, send_onboarding
from backend.database.db import async_session_factory
from backend.database.models import User


class AccountMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        sender = data.get("event_from_user")
        async with async_session_factory() as session:
            data["session"] = session
            data["account"] = None if sender is None else await session.scalar(
                select(User).where(User.telegram_id == sender.id, User.telegram_signed_out.is_(False))
            )
            account = data["account"]
            state = data.get("state")
            preference = (await state.get_data()).get("welcome_language") if state and account is None else None
            profile = (sender.language_code or "").lower().split("-", 1)[0] if sender else ""
            language = account.language if account else preference or ("ru" if profile == "ru" else "en")
            locale = bot_language.set(language)
            try:
                message = event.message if isinstance(event, CallbackQuery) else event
                if account and isinstance(message, Message) and message.chat.type == "private":
                    bot = data["bot"]
                    command = (message.text or "").split(maxsplit=1)
                    is_start = isinstance(event, Message) and command and command[0].split("@", 1)[0] == "/start"
                    if not is_start and chat_languages.get((bot.id, message.chat.id)) != language:
                        await refresh_local_navigation(bot, message.chat.id, language, signed_in=True)
                    if not is_start:
                        await send_onboarding(message, session, account)
                return await handler(event, data)
            finally:
                selected = bot_language.get()
                bot_language.reset(locale)
                if state and account is None and (preference or selected != language):
                    await state.update_data(welcome_language=selected)

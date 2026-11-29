from aiogram import BaseMiddleware
from sqlalchemy import select

from backend.bot.i18n import bot_language
from backend.database.db import async_session_factory
from backend.database.models import User


class AccountMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        sender = data.get("event_from_user")
        async with async_session_factory() as session:
            data["session"] = session
            data["account"] = None if sender is None else await session.scalar(
                select(User).where(User.telegram_id == sender.id)
            )
            account = data["account"]
            state = data.get("state")
            preference = (await state.get_data()).get("welcome_language") if state and account is None else None
            profile = (sender.language_code or "").lower().split("-", 1)[0] if sender else ""
            language = account.language if account else preference or ("ru" if profile == "ru" else "en")
            locale = bot_language.set(language)
            try:
                return await handler(event, data)
            finally:
                selected = bot_language.get()
                bot_language.reset(locale)
                if state and account is None and (preference or selected != language):
                    await state.update_data(welcome_language=selected)

"""Single-process email relay and standalone Loomis Telegram bot."""

import asyncio
import hmac
import logging
import math
import secrets
import smtplib
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from time import monotonic
from typing import Annotated, Literal

from aiogram import Bot, Dispatcher, F
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, ErrorEvent, InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from fastapi import Depends, FastAPI, Header, HTTPException, Response
from pydantic import BaseModel, Field, SecretStr, StringConstraints
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from starlette.routing import WebSocketRoute

from backend.api.auth import CurrentUser, Session, Username, router as auth_router, save_account
from backend.api.ws import worker_events
from backend.api.messages import install_error_handlers
from backend.bot.i18n import LocalizeTelegram, RECOVERY_MESSAGES, bot_language, translate
from backend.bot.runner import log_update_error, send_navigation
from backend.core.orchestrator import orchestrator
from backend.core.github import bind_github, github_token
from backend.database.db import async_session_factory, engine
from backend.database.models import User
from backend.main import dispatcher as bot_dispatcher, initialize_schema
from backend.main import poll_telegram as run_telegram_polling
from backend.services.email_service import deliver_verification
from backend.services.model_library_sync import LibraryExchange, exchange_library
from backend.services.project_sync import ProjectExchange, apply_snapshots, notify_changes, project_exchange
from backend.settings import settings

logger = logging.getLogger(__name__)
dispatcher = Dispatcher(disable_fsm=True)
Ticket = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{43}$")]
email_deadlines: dict[str, float] = {}


@dispatcher.errors()
async def telegram_update_error(event: ErrorEvent) -> bool:
    return await log_update_error(event)


@dataclass
class TelegramTicket:
    key: str
    action: str
    expires: float
    telegram_id: int | None
    event: dict = field(default_factory=lambda: {"status": "pending"})


tickets: dict[str, TelegramTicket] = {}
tickets_by_key: dict[str, str] = {}


def prune_tickets() -> None:
    now = monotonic()
    for code, ticket in list(tickets.items()):
        if ticket.expires <= now:
            tickets_by_key.pop(ticket.key, None)
            del tickets[code]


def authorized(authorization: Annotated[str, Header()] = "") -> None:
    secret = settings.relay_secret.strip()
    if not secret or not hmac.compare_digest(authorization.encode(), f"Bearer {secret}".encode()):
        raise HTTPException(401, "Invalid relay credentials")


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not settings.relay_secret.strip():
        raise RuntimeError("Set RELAY_SECRET before starting the relay")
    token = settings.bot_token.strip()
    app.state.bot = None
    async with engine.begin() as connection:
        await connection.run_sync(initialize_schema)
    if not token or not settings.relay_enable_bot_polling:
        try:
            yield
        finally:
            await engine.dispose()
        return
    async with Bot(token=token).context() as bot:
        bot.session.middleware(LocalizeTelegram())
        polling = None
        try:
            app.state.bot = orchestrator.bot = bot
            if settings.relay_recover_projects:
                await orchestrator.recover_active_projects()
            polling = asyncio.create_task(run_telegram_polling(bot, dispatcher))
            yield
        finally:
            if polling is not None:
                polling.cancel()
                await asyncio.gather(polling, return_exceptions=True)
            try:
                await orchestrator.shutdown()
            finally:
                app.state.bot = orchestrator.bot = None
                await engine.dispose()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None,
              openapi_url=None)
install_error_handlers(app)
app.include_router(auth_router, prefix="/relay")
# The worker endpoint authenticates with its own worker token.
app.router.routes.append(WebSocketRoute("/ws/workers", worker_events))


@app.get("/relay/desktop/profile")
async def desktop_profile(user: CurrentUser, response: Response):
    response.headers["Cache-Control"] = "no-store"
    token = None
    if user.github_token:
        try:
            token = github_token(user.github_token)
        except ValueError:
            logger.warning("GitHub token needs relinking for account %s", user.id)
    return {
        "id": user.id, "username": user.username, "login_name": user.login_name,
        "has_password": user.has_password, "email": user.email, "email_verified": user.email_verified,
        "github_account_id": user.github_account_id, "github_username": user.github_username,
        "github_avatar_url": user.github_avatar_url, "github_token": token,
        "telegram_id": user.telegram_id, "telegram_username": user.telegram_username,
        "telegram_avatar_url": user.telegram_avatar_url, "language": user.language,
        "tg_logs_enabled": user.tg_logs_enabled,
    }


@app.post("/relay/desktop/projects", response_model=ProjectExchange, response_model_exclude_unset=True)
async def exchange_desktop_projects(data: ProjectExchange, user: CurrentUser, session: Session, response: Response):
    response.headers["Cache-Control"] = "no-store"
    notices = {}
    changed = await apply_snapshots(session, user.id, data.projects, notices=notices)
    await session.commit()
    await notify_changes(changed, notices)
    outgoing = await project_exchange(session, user.id, data.versions)
    await session.commit()
    if data.versions is None:
        return ProjectExchange(projects=outgoing.projects)
    return outgoing


@app.post("/relay/desktop/model-library", response_model=LibraryExchange)
async def exchange_desktop_model_library(data: LibraryExchange, user: CurrentUser, session: Session, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await exchange_library(session, user.id, data.entries)


class DesktopPasswordImport(BaseModel):
    username: Username
    password_hash: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}:[0-9a-f]{64}$")]


@app.post("/relay/desktop/password", status_code=204)
async def import_desktop_password(data: DesktopPasswordImport, user: CurrentUser, session: Session):
    try:
        changed = await session.scalar(update(User).where(
            User.id == user.id, User.password_hash.is_(None),
            User.login_name.is_(None) | (User.login_name == data.username.casefold()),
        ).values(username=data.username, login_name=data.username.casefold(),
                 password_hash=data.password_hash).returning(User.id))
    except IntegrityError:
        await session.rollback()
        raise HTTPException(409, "Логин уже занят.") from None
    if changed is None:
        raise HTTPException(409, "У аккаунта Loomis уже заданы учётные данные.")
    await save_account(session)


class DesktopGitHubImport(BaseModel):
    token: SecretStr


@app.post("/relay/desktop/github", status_code=204)
async def import_desktop_github(data: DesktopGitHubImport, user: CurrentUser, session: Session):
    if user.github_linked:
        raise HTTPException(409, "К аккаунту Loomis уже привязан GitHub.")
    token = data.token.get_secret_value()
    if not 1 <= len(token) <= 255:
        raise HTTPException(422, "Некорректный токен GitHub.")
    await bind_github(session, user, token, device_flow=True)


class EmailDelivery(BaseModel):
    address: str = Field(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    code: str = Field(pattern=r"^[0-9]{6}$")
    purpose: Literal["register", "link", "unlink", "reset", "password_login", "email_login", "tg_email_login"]
    language: Literal["ru", "en"] = "ru"


@app.post("/relay/email/send", dependencies=[Depends(authorized)])
async def send_email(data: EmailDelivery):
    now = monotonic()
    for address, deadline in list(email_deadlines.items()):
        if deadline <= now:
            del email_deadlines[address]
    address = data.address.casefold()
    if address in email_deadlines:
        retry = str(math.ceil(email_deadlines[address] - now))
        raise HTTPException(429, "Email cooldown", headers={"Retry-After": retry})
    email_deadlines[address] = now + 55
    try:
        await deliver_verification(address, data.code, data.purpose, data.language)
    except (OSError, ValueError, smtplib.SMTPException) as exc:
        if email_deadlines.get(address) == now + 55:
            del email_deadlines[address]
        if isinstance(exc, smtplib.SMTPResponseException):
            detail = f"SMTP rejected email delivery (SMTP {exc.smtp_code})"
        elif isinstance(exc, smtplib.SMTPRecipientsRefused):
            detail = "SMTP rejected the recipient"
        elif isinstance(exc, TimeoutError):
            detail = "SMTP connection timed out"
        elif isinstance(exc, OSError) and str(exc) == "No SMTP fallback available":
            detail = "Email delivery failed: Brevo unavailable or unconfigured and no SMTP fallback configured"
        else:
            detail = f"Email delivery failed ({type(exc).__name__})"
        logger.warning("%s", detail)
        raise HTTPException(502, detail) from None
    return {"status": "sent"}


class TelegramStart(BaseModel):
    key: Ticket
    code: Ticket | None = None
    action: Literal["auth", "link", "reset", "unlink"]
    telegram_id: int | None = Field(default=None, gt=0)
    language: Literal["ru", "en"] = "ru"


class TelegramRecovery(BaseModel):
    telegram_id: int = Field(gt=0)
    event: Literal["offline", "online", "restart"]
    language: Literal["ru", "en"] = "ru"


@app.post("/relay/telegram/recovery", dependencies=[Depends(authorized)])
async def telegram_recovery(data: TelegramRecovery):
    bot = app.state.bot
    if bot is None:
        raise HTTPException(503, "Telegram is unavailable")
    try:
        await bot.send_message(data.telegram_id, translate(RECOVERY_MESSAGES[data.event], data.language))
    except TelegramForbiddenError as exc:
        raise HTTPException(403, "Telegram delivery blocked") from exc
    except TelegramAPIError as exc:
        raise HTTPException(502, "Telegram delivery failed.") from exc
    return {"ok": True}


class TelegramPoll(BaseModel):
    key: Ticket


class TelegramNavigation(BaseModel):
    telegram_id: int = Field(gt=0)
    language: Literal["ru", "en"]
    signed_in: bool


@app.post("/relay/telegram/navigation", dependencies=[Depends(authorized)])
async def telegram_navigation(data: TelegramNavigation):
    bot = app.state.bot
    if bot is None:
        raise HTTPException(503, "Telegram unavailable")
    chat_id = data.telegram_id
    signed_in = data.signed_in
    language = data.language
    if signed_in:
        async with async_session_factory() as session:
            account_language = await session.scalar(select(User.language).where(
                User.telegram_id == chat_id, User.telegram_signed_out.is_(False),
            ))
        signed_in = account_language is not None
        if signed_in:
            language = account_language
    state = bot_dispatcher.fsm.get_context(bot=bot, chat_id=chat_id, user_id=chat_id)
    async with bot_dispatcher.fsm.events_isolation.lock(key=state.key):
        await state.set_state(None)
        await state.set_data({} if signed_in else {"welcome_language": language})
        try:
            await send_navigation(bot, chat_id, language, signed_in=signed_in)
        except TelegramAPIError as exc:
            raise HTTPException(502, "Telegram navigation update failed") from exc
    return {"ok": True, "language": language}


@app.post("/relay/telegram/start")
async def start_telegram(data: TelegramStart, authorization: Annotated[str, Header()] = ""):
    approval = data.action in {"reset", "unlink"}
    if approval:
        authorized(authorization)
    bot = app.state.bot
    if bot is None:
        raise HTTPException(503, "Telegram unavailable")
    if approval != (data.telegram_id is not None) or approval == (data.code is not None):
        raise HTTPException(422, "Invalid Telegram action")
    try:
        username = (await bot.me()).username
    except TelegramAPIError as exc:
        raise HTTPException(502, "Telegram bot lookup failed.") from exc
    prune_tickets()
    code = data.code or secrets.token_urlsafe(32)
    if code in tickets or data.key in tickets_by_key:
        raise HTTPException(409, "Telegram ticket already exists")
    tickets[code] = TelegramTicket(data.key, data.action, monotonic() + (600 if approval else 300),
                                   data.telegram_id)
    tickets_by_key[data.key] = code
    if approval:
        prompt = "Подтвердить сброс пароля Loomis?" if data.action == "reset" else "Отвязать Telegram от Loomis?"
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=translate("Подтвердить", data.language), callback_data=f"yes:{code}"),
            InlineKeyboardButton(text=translate("Отклонить", data.language), callback_data=f"no:{code}"),
        ]])
        try:
            await bot.send_message(data.telegram_id, translate(prompt, data.language), reply_markup=markup)
        except TelegramAPIError as exc:
            tickets.pop(code, None)
            tickets_by_key.pop(data.key, None)
            raise HTTPException(502, "Telegram delivery failed.") from exc
    return {"username": username}


@app.post("/relay/telegram/poll")
async def poll_telegram(data: TelegramPoll):
    prune_tickets()
    ticket = tickets.get(tickets_by_key.get(data.key))
    return ticket.event if ticket else {"status": "expired_token"}


@dispatcher.message(Command("start"), F.chat.type == "private")
async def telegram_start(message: Message, command: CommandObject):
    prune_tickets()
    payload = command.args or ""
    action, _, code = payload.partition("_")
    ticket = tickets.get(code)
    if ticket is None or ticket.action != action or action not in {"auth", "link"}:
        raise SkipHandler
    sender = message.from_user
    if sender is None:
        return
    async with async_session_factory() as session:
        account = await session.scalar(select(User).where(User.telegram_id == sender.id))
    state = bot_dispatcher.fsm.get_context(bot=message.bot, chat_id=message.chat.id, user_id=sender.id)
    async with bot_dispatcher.fsm.events_isolation.lock(key=state.key):
        preference = (await state.get_data()).get("welcome_language")
        profile = (sender.language_code or "").lower().split("-", 1)[0]
        language = account.language if account else preference or ("ru" if profile == "ru" else "en")
        if ticket.event["status"] == "pending":
            ticket.event = {"status": "approved", "telegram_id": sender.id, "language": language,
                            "username": f"@{sender.username}" if sender.username else sender.full_name, "code": code}
        signed_in = account is not None and not account.telegram_signed_out
        await state.set_state(None)
        await state.set_data({"welcome_language": preference} if preference and not signed_in else {})
        if account:
            orchestrator.telegram_projects.pop(account.id, None)
        text = ("Аккаунт Telegram подтверждён — задайте логин и пароль в окне Loomis на ПК"
                if action == "auth" and account is None else "Вернитесь в Loomis, чтобы продолжить.")
        await send_navigation(message.bot, message.chat.id, language, signed_in=signed_in, text=text)


@dispatcher.callback_query(F.data.startswith("yes:") | F.data.startswith("no:"))
async def telegram_approval(callback: CallbackQuery):
    prune_tickets()
    decision, code = callback.data.split(":", 1)
    ticket = tickets.get(code)
    if ticket and ticket.telegram_id == callback.from_user.id and ticket.event["status"] == "pending":
        ticket.event = {"status": "approved" if decision == "yes" else "rejected",
                        "telegram_id": callback.from_user.id}
        await callback.answer("Loomis")
        await callback.message.edit_reply_markup(reply_markup=None)
        return
    await callback.answer(translate("Запрос истёк.", callback.from_user.language_code))


@dispatcher.message(F.chat.type == "private")
@dispatcher.callback_query(F.message.chat.type == "private")
async def standalone_update(event: Message | CallbackQuery, event_update: Update, bot: Bot):
    return await bot_dispatcher.feed_update(bot, event_update)

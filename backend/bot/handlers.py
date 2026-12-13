import asyncio
import json
import logging
import re
from collections import deque
from contextlib import suppress
from contextvars import ContextVar
from datetime import datetime
from hashlib import sha256
from time import time
from uuid import UUID
from html import escape
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart, MagicData, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, LinkPreviewOptions, Message
from emoji import replace_emoji
from fastapi import HTTPException
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.auth import (
    CHALLENGE_ERROR, EMAIL_ERROR, PASSWORD_HINT, USERNAME_ERROR, AccountCredentialsUpdate, AuthSecret, Credentials,
    EmailInput, EmailRegistration, OAuthRegistration, PasswordStrengthError,
    GitHubDevicePoll, GitHubUnlinkPassword, LoginIdentifier, RecoveryDevicePoll, RecoveryPassword, RecoveryStart,
    UserPreferences, Username, VerifyCode,
    authenticate, begin_recovery, begin_registration, begin_password_login, bind_telegram_account,
    change_password, confirm_telegram_login_link, finish_oauth_registration, issue_oauth_registration,
    complete_recovery, confirm_registration, disconnect_github, poll_github_unlink, require_other_provider, resolve_telegram_unlink,
    exchange_github_device, github_login_account,
    link_telegram, unlink_telegram_account, poll_github_device, request_github_device, resolve_telegram_login, save_account,
    password_hash, password_matches, poll_github_recovery, poll_recovery, resolve_recovery_telegram, start_email_link, start_github_device,
    start_email_unlink, start_github_unlink, update_credentials, update_preferences, validate_password_strength,
    verify_email_link, verify_email_unlink, verify_recovery, verify_password_login,
)
from backend.api.projects import (
    AgentCreate, AgentPatch, ClearView, ExistingAgentTest, HubImport, ModelGroupInput, PresetCreate,
    IMAGE_MODEL_CHECK_FAILED, IMAGE_MODEL_UNSUPPORTED,
    create_model_group, delete_model_group, edit_model_group, list_model_groups,
    PresetView, ProjectAction, ProjectCreate, ProjectCreateRequest, ProjectPatch, build_project_spec, clear_view,
    WORKSPACE_ACTIONS, WorkspaceSelection, bind_workspace_path, create_preset, create_project, delete_agent, delete_preset, edit_agent,
    ensure_project_workspace, import_presets, list_presets, new_workspace, persist_new_agent,
    project_commits, project_preflight, project_stats, push_project, reconcile_workspace, remove_project, require_draft, require_github, retry_agent, rollback_commit,
    store_spec_media, team_recovery, test_agent, update_project,
)
from backend.api.ws import manager
from backend.core import chat_files
from backend.core.doc_parser import parse_document
from backend.core.github import github_repo_name
from backend.core.hub_chat import CLI_QUESTION_DEFAULTS, CONTEXT_LIMIT, HubChatError, hub_chat
from worker.adapters.provider_errors import is_provider_error_message
from backend.core.media import MAX_MEDIA_BYTES, MEDIA_TYPES, make_media
from backend.core.model_performance import model_key
from backend.core.council import approval_text
from backend.core.orchestrator import (
    RESUMABLE_STATUSES, TEAM_CHAT_WORKING, TEAM_CHAT_WORKING_STATUSES, history_visible,
    orchestrator, require_team_chat_available,
)
from backend.core.voice import VoiceTranscriber
from backend.database.db import async_session_factory
from backend.database.models import (
    AgentConfig, AgentMessage, ModelLeaderboard, Project, ProjectMedia,
    SpecItem, TelegramProjectAction, User, UserModelPreset,
)
from backend.services.project_summary import COMPLETION_SUMMARY_KEY, collect_completion_summary
from backend.settings import DATA_ROOT
from worker.adapters.native_api import NATIVE_PROVIDERS

from .chat_actions import typing_action
from .delivery import RESULT_ACTIONS, completion_summary
from .formatting import telegram_html
from .keyboards import (
    PROJECT_BUTTONS, action_available, can_push, cancel_keyboard,
    inline_menu, REVISION_HINT, ROLLBACK_LABEL,
    approval_token, main_menu, pause_keyboard, profile_keyboard, project_keyboard, project_mode_keyboard, project_reply_keyboard,
    projects_keyboard, recovery_keyboard, reply_keyboard, spec_keyboard, team_can_edit,
)
from .i18n import (
    ACCOUNT_ROWS, ACTION_CANCELED, CANCEL, GUEST_ROWS, HELP_HINT, HELP_TEXT, MAIN_MENU, RUSSIAN_LABELS,
    bot_language, status_label, translate,
)
from .middlewares import AccountMiddleware
from .runner import send_help_link, send_navigation, send_onboarding, set_chat_commands
from .states import AccountSetup, AgentInteraction, BotSettings, HubInteraction, HubSetup, ModelGroupSetup, ModelLibrary, ProjectSettings, ProjectSetup

telegram_operation = ContextVar("telegram_operation", default=None)


async def identify_update(handler, event, data):
    token = telegram_operation.set(f"{data['bot'].id}:{event.update_id}")
    try:
        return await handler(event, data)
    finally:
        telegram_operation.reset(token)


router = Router()
router.message.filter(F.chat.type == "private")
router.callback_query.filter(F.message.chat.type == "private")
account_middleware = AccountMiddleware()
router.message.outer_middleware(account_middleware)
router.callback_query.outer_middleware(account_middleware)

logger = logging.getLogger(__name__)
transcriber = VoiceTranscriber()
LINK_HELP = "Создайте аккаунт или привяжите его кнопками ниже."
DOCUMENT_TYPES = {".pdf", ".docx", ".txt", ".md"}
AUDIO_TYPES = {".ogg", ".mp3", ".wav"}


WORKER_CHOICE = re.compile(
    r"^(Выполнить через API|Ждать подключения ПК|Run via API|Wait for PC) \[([0-9]{1,10}):([a-f0-9]{8})\]$"
)
RESULT_ACTION_LABELS = {
    translate(label, locale): index for index, label in enumerate(RESULT_ACTIONS) for locale in ("ru", "en")
}
RESULT_ACTION_PATTERN = re.compile(
    rf"^({'|'.join(map(re.escape, RESULT_ACTION_LABELS))}) \[([0-9]{{1,10}})\]$"
)


@router.message(F.text.regexp(RESULT_ACTION_PATTERN), MagicData(F.account))
async def mobile_result_action(message: Message, state: FSMContext, session: AsyncSession, account: User):
    label, project_id = RESULT_ACTION_PATTERN.fullmatch(message.text).groups()
    project = await owned_project(session, account, int(project_id))
    if project is None or project.status not in {"review_pending", "completed"}:
        await message.answer("Проект больше не ожидает проверки.")
        return
    action = RESULT_ACTION_LABELS[label]
    if action == 0:
        if project.status == "completed":
            await show_completion(message, project, session)
        else:
            run_project_action(message, project, "confirm_completion")
    elif action == 1:
        await open_project_chat(message, state, account, project, session)
    else:
        if can_push(project):
            await send_push(message, project, session)
        else:
            await show_project_menu(message, project, session)


@router.message(F.text.regexp(WORKER_CHOICE), MagicData(F.account))
async def choose_worker_dispatch(message: Message, account: User):
    match = WORKER_CHOICE.fullmatch(message.text)
    label, project_id, token = match.groups()
    choice = "api" if label in {"Выполнить через API", "Run via API"} else "wait"
    try:
        await orchestrator.choose_worker_dispatch(int(project_id), account.id, token, choice)
    except (OSError, ValueError) as exc:
        await message.answer(translate(str(exc)))
        return
    keyboard = (project_reply_keyboard() if account.id in orchestrator.telegram_projects
                else main_menu(True))
    status = ("Этап передан резервной API-модели." if choice == "api"
              else "Этап продолжится после подключения ПК.")
    await message.answer(translate(status), reply_markup=keyboard)


async def select_project(message, state, account, project_id):
    active = await state.get_state()
    await state.clear()
    await state.update_data(project_id=project_id)
    if active or orchestrator.telegram_projects.get(account.id) != project_id:
        orchestrator.telegram_projects[account.id] = project_id
        await message.answer("Управление проектом", reply_markup=project_reply_keyboard())


async def leave_project(message, state, account):
    active = await state.get_state()
    await state.clear()
    if account:
        project = orchestrator.telegram_projects.pop(account.id, None)
        if active or project is not None:
            await message.answer(MAIN_MENU, reply_markup=main_menu(True))


def navigation_labels(rows):
    return {translate(label, lang): label for row in rows for label in row for lang in ("ru", "en")}


GUEST_BUTTONS = navigation_labels(GUEST_ROWS)
PROJECTS_BUTTONS, NEW_PROJECT_BUTTONS = (
    navigation_labels(((label,),)) for label in ACCOUNT_ROWS[0]
)
SECTION_BUTTONS = {
    text: action
    for label, action in zip((*ACCOUNT_ROWS[1], *ACCOUNT_ROWS[2]), ("models", "account", "settings", "logout"))
    for text in navigation_labels(((label,),))
}
CANCEL_BUTTONS = navigation_labels(((CANCEL,),))
LOGOUT_BUTTONS = (("Да, выйти", CANCEL),)
SETTINGS_ROWS = (("Общие", "Язык"), ("Назад",))
GENERAL_ROWS = (
    ("Переключить рабочие логи в Telegram",),
    ("Назад",),
)
LANGUAGE_ROWS = (("Русский", "English"), ("Назад",))
SETTINGS_BUTTONS = navigation_labels(SETTINGS_ROWS)
GENERAL_BUTTONS = navigation_labels(GENERAL_ROWS)
LANGUAGE_BUTTONS = navigation_labels(LANGUAGE_ROWS)
LIBRARY_MENUS = {
    ModelLibrary.menu: (("Модели", "Пресеты", "Назад"),),
    ModelLibrary.models: (("Список моделей", "Добавить модель", "Назад"),),
    ModelLibrary.presets: (("Список пресетов", "Добавить пресет", "Назад"),),
}
LIBRARY_BUTTONS = navigation_labels(tuple(rows[0] for rows in LIBRARY_MENUS.values()))


async def show_library_menu(message, state, section, text=None):
    await state.set_data({})
    await state.set_state(section)
    title = "Пресеты" if section == ModelLibrary.presets else "Модели"
    await message.answer(text or title, reply_markup=reply_keyboard(LIBRARY_MENUS[section]))


@router.message(StateFilter(ModelLibrary), MagicData(F.account), F.text.in_(LIBRARY_BUTTONS))
async def library_navigation(message: Message, state: FSMContext, session: AsyncSession, account: User):
    label = LIBRARY_BUTTONS[message.text]
    section = await state.get_state()
    if label == "Назад":
        if section == ModelLibrary.menu.state:
            await state.clear()
            await message.answer(MAIN_MENU, reply_markup=main_menu(True))
        else:
            await show_library_menu(message, state, ModelLibrary.menu)
    elif section == ModelLibrary.menu.state:
        if label == "Модели":
            await show_library_menu(message, state, ModelLibrary.models)
        elif label == "Пресеты":
            await show_library_menu(message, state, ModelLibrary.presets)
    elif section == ModelLibrary.models.state:
        if label == "Список моделей":
            await show_hub(message, session, account)
        elif label == "Добавить модель":
            await start_hub_model(message, state)
    elif label == "Список пресетов":
        await show_model_groups(message, session, account)
    elif label == "Добавить пресет":
        await start_group_form(message, state)


async def show_account_menu(message: Message, session: AsyncSession, account: User, text: str):
    bot_language.set(account.language)
    await send_navigation(message.bot, message.chat.id, account.language, signed_in=True, text=text)
    await send_onboarding(message, session, account)


@router.message(Command("login"))
async def sign_in(message: Message, state: FSMContext, session: AsyncSession, account: User | None):
    if account is not None:
        await show_account_menu(message, session, account, MAIN_MENU)
        return
    await state.clear()
    await show_welcome(message)


@router.message(StateFilter(None), F.text.in_(GUEST_BUTTONS))
async def guest_navigation(message: Message, state: FSMContext, session: AsyncSession,
                           account: User | None, dispatcher: Dispatcher):
    if account is not None:
        await show_account_menu(message, session, account, MAIN_MENU)
        return
    label = GUEST_BUTTONS[message.text]
    if label == GUEST_ROWS[0][0]:
        await begin_bot_github_login(message, message.from_user, state, dispatcher)
    elif label == GUEST_ROWS[0][1]:
        await begin_bot_telegram_registration(message, state, session)
    elif label in GUEST_ROWS[1]:
        await begin_credentials(message, state, "login" if label == GUEST_ROWS[1][0] else "register")
    elif label == GUEST_ROWS[2][0]:
        await begin_bot_recovery(message, state, account)
    else:
        await change_welcome_language(message, state, "en" if bot_language.get() == "ru" else "ru")


@router.message(Command("help"))
async def help_command(message: Message, account: User | None):
    await message.answer(HELP_TEXT, parse_mode="HTML")
    if account is None:
        await show_welcome(message)


@router.message(Command("models", "hub", "account", "settings", "logout"))
@router.message(MagicData(F.account), F.text.in_(SECTION_BUTTONS))
async def account_navigation(message: Message, state: FSMContext, session: AsyncSession,
                             account: User | None, command: CommandObject | None = None):
    if account is None:
        await show_welcome(message)
        return
    action = command.command if command else SECTION_BUTTONS[message.text]
    await leave_project(message, state, account)
    if action == "logout":
        await state.set_data({"logout_account_id": account.id})
        await state.set_state(AccountSetup.logout)
        await message.answer("Выйти из аккаунта Loomis?", reply_markup=reply_keyboard(LOGOUT_BUTTONS))
    elif action in {"models", "hub"}:
        await show_library_menu(message, state, ModelLibrary.menu)
    elif action == "settings":
        await show_bot_settings(message, state)
    else:
        await show_account_settings(message, account)


@router.message(AccountSetup.logout, F.text.in_(navigation_labels((("Да, выйти",),))))
async def confirm_logout(message: Message, state: FSMContext, session: AsyncSession, account: User | None):
    if account is None or account.id != (await state.get_data()).get("logout_account_id"):
        await state.clear()
        if account is None:
            await show_welcome(message)
        else:
            await message.answer(MAIN_MENU, reply_markup=main_menu(True))
        return
    if not await unlink_telegram_account(session, account.id, message.chat.id):
        account.telegram_signed_out = True
        await save_account(session)
    await state.clear()
    await state.set_data({"welcome_language": bot_language.get()})
    await show_welcome(message)


PROJECT_NAVIGATION = {
    **PROJECT_BUTTONS,
    **{translate(label, language): "Действия проекта"
       for label in ("Личный чат с ИИ", "Агенты проекта", "Обсуждение плана", "Старт / Пауза",
                     "Настройки проекта", "Статистика", "История коммитов", "Push в Git", "Очистить чат")
       for language in ("ru", "en")},
    **{translate("Общий чат ИИ", language): "Общий чат" for language in ("ru", "en")},
    **{RUSSIAN_LABELS.get(label, label): action for label, action in PROJECT_BUTTONS.items()},
}


@router.message(F.text.func(lambda value: isinstance(value, str) and value.strip() in PROJECT_NAVIGATION))
async def project_navigation(message: Message, state: FSMContext, session: AsyncSession, account: User | None):
    label = PROJECT_NAVIGATION[message.text.strip()]
    if label == "Все проекты":
        await leave_project(message, state, account)
        await show_projects(message, session, account)
        return
    project = await owned_project(session, account, (await state.get_data()).get("project_id"))
    if project is None:
        await leave_project(message, state, account)
        await show_projects(message, session, account)
        return
    if message.text.strip() != translate(label):
        await message.answer("Управление проектом", reply_markup=project_reply_keyboard())
    if label == "Общий чат":
        await open_project_chat(message, state, account, project, session)
    else:
        await show_project_menu(message, project, session)


async def prompt_username(message: Message, state: FSMContext, mode: str):
    await state.update_data(auth_mode=mode)
    await state.set_state(AccountSetup.username)
    prompt = "Введите логин или Email Loomis:" if mode == "login" else USERNAME_ERROR
    await message.answer(prompt, reply_markup=cancel_keyboard())


async def show_welcome(message: Message):
    await send_navigation(message.bot, message.chat.id, bot_language.get(), signed_in=False)


@router.message(CommandStart())
async def start(message: Message, command: CommandObject, session: AsyncSession,
                account: User | None, state: FSMContext):
    payload = (command.args or "").strip()
    if payload == "help":
        if account is not None:
            await set_chat_commands(message.bot, message.chat.id, account.language)
        await help_command(message, account)
        return
    if payload.startswith("auth_"):
        code = payload.removeprefix("auth_")
        sender = message.from_user
        authorized = None
        if sender and re.fullmatch(r"[A-Za-z0-9_-]{43}", code):
            try:
                authorized = await confirm_telegram_login_link(
                    session, code, sender.id, telegram_name(sender), account, language=bot_language.get(),
                )
            except HTTPException as error:
                await session.rollback()
                await answer_error(message, error)
                return
        if isinstance(authorized, dict):
            await state.clear()
            await send_navigation(message.bot, message.chat.id, bot_language.get(), signed_in=False,
                                  text="Аккаунт Telegram подтверждён — задайте логин и пароль в окне Loomis на ПК")
        elif authorized:
            await state.clear()
            await show_account_menu(message, session, authorized, "Вход в Loomis Desktop выполнен")
        else:
            await send_navigation(message.bot, message.chat.id, bot_language.get(),
                                  signed_in=account is not None, text="Запрос входа истёк или недоступен.")
        return
    if payload.startswith("link_"):
        await link_account(message, payload.removeprefix("link_"), session, state, account)
        return
    if account is None:
        await state.set_state(None)
        await state.set_data({"welcome_language": bot_language.get()})
        await show_welcome(message)
        return
    if await state.get_state() == ProjectSetup.spec_buffer.state:
        await show_account_menu(message, session, account, MAIN_MENU)
        project_id = (await state.get_data()).get("project_id")
        await message.answer("Материалы ТЗ открыты. Отправьте текст, изображение, аудио или документ.", reply_markup=spec_keyboard(project_id))
    else:
        await leave_project(message, state, account)
        await show_account_menu(message, session, account, f"Здравствуйте, {account.username}! Выберите действие.")


async def save_telegram_avatar(message: Message, session: AsyncSession) -> None:
    telegram_id = message.from_user.id
    directory = DATA_ROOT / "temp_uploads" / "avatars"
    filename = f"tg_{telegram_id}.jpg"
    temporary = None
    try:
        photos = await message.bot.get_user_profile_photos(telegram_id, limit=1)
        if not photos.photos:
            return
        directory.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=directory, delete=False) as file:
            temporary = Path(file.name)
            await message.bot.download(photos.photos[0][-1], destination=file)
        temporary.replace(directory / filename)
    except (TelegramAPIError, OSError, TimeoutError):
        logger.warning("Не удалось загрузить аватар Telegram для пользователя %s.", telegram_id)
        return
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
    await session.execute(update(User).where(User.telegram_id == telegram_id)
                          .values(telegram_avatar_url=f"/static/avatars/{filename}"))
    await session.commit()


async def link_account(message: Message, code: str, session: AsyncSession, state: FSMContext,
                       account: User | None = None):
    sender = message.from_user
    username = f"@{sender.username}" if sender.username else sender.first_name
    try:
        linked = re.fullmatch(r"[0-9]{6}|[A-Za-z0-9_-]{43}", code) and await link_telegram(
            session, code, sender.id, username,
        )
    except HTTPException as error:
        await answer_error(message, error)
        return
    if linked:
        await save_telegram_avatar(message, session)
        await state.clear()
        account = await session.scalar(select(User).where(User.telegram_id == sender.id))
        await show_account_menu(message, session, account, "Telegram привязан к аккаунту Loomis.")
    else:
        await state.clear()
        await message.answer("Запрос истёк или Telegram уже привязан к другому аккаунту Loomis.",
                             reply_markup=main_menu(account is not None))


@router.message(Command("new", "new_project", "project"))
@router.message(MagicData(F.account), F.text.in_(NEW_PROJECT_BUTTONS))
async def new_project(message: Message, state: FSMContext, account: User | None):
    if account is None:
        await message.answer(LINK_HELP, reply_markup=main_menu(False))
    elif await state.get_state() in {ProjectSetup.spec_buffer.state, ProjectSetup.spec_edit.state}:
        project_id = (await state.get_data()).get("project_id")
        await message.answer("Сначала завершите сбор материалов ТЗ.", reply_markup=spec_keyboard(project_id))
    else:
        await leave_project(message, state, account)
        await state.set_state(ProjectSetup.mode)
        await message.answer("Выберите тип разработки проекта", reply_markup=project_mode_keyboard())


@router.callback_query(ProjectSetup.mode, F.data.in_({"project_mode:desktop", "project_mode:mobile"}))
async def choose_project_mode(callback: CallbackQuery, state: FSMContext, account: User | None):
    await callback.answer()
    if account is None:
        return
    await state.update_data(delivery_mode=callback.data.split(":")[1])
    await state.set_state(ProjectSetup.name)
    await callback.message.answer("Введите название проекта:", reply_markup=cancel_keyboard())


@router.message(Command("projects"))
@router.message(MagicData(F.account), F.text.in_(PROJECTS_BUTTONS))
async def projects(message: Message, state: FSMContext, session: AsyncSession, account: User | None):
    await leave_project(message, state, account)
    await show_projects(message, session, account)


async def show_projects(message, session: AsyncSession, account: User | None):
    if account is None:
        await message.answer(LINK_HELP, reply_markup=main_menu(False))
        return
    items = (await session.scalars(
        select(Project).where(Project.owner_id == account.id, Project.deleted_at.is_(None))
        .order_by(Project.created_at.desc())
    )).all()
    if not items:
        await message.answer("У вас пока нет проектов.", reply_markup=main_menu(True))
    else:
        await message.answer("Ваши проекты:", reply_markup=projects_keyboard(items))


@router.message(F.text.in_(CANCEL_BUTTONS))
async def cancel(message: Message, state: FSMContext, session: AsyncSession, account: User | None):
    active = await state.get_state()
    data = await state.get_data()
    if account is not None:
        if active in HubSetup.__all_states_names__ and not data.get("project_id"):
            await show_library_menu(message, state, ModelLibrary.models, ACTION_CANCELED)
            return
        if active in {ModelGroupSetup.name.state, ModelGroupSetup.members.state} and "group_id" in data:
            await show_library_menu(message, state, ModelLibrary.presets, ACTION_CANCELED)
            return
    if code := data.get("desktop_auth_code"):
        if await resolve_telegram_login(session, code, message.chat.id, None):
            await session.commit()
    project = await owned_project(session, account, data.get("project_id"))
    await state.set_state(None)
    await state.set_data({"welcome_language": bot_language.get()} if account is None else {})
    if account:
        orchestrator.telegram_projects.pop(account.id, None)
    if account is None:
        await show_welcome(message)
    else:
        await message.answer(ACTION_CANCELED, reply_markup=main_menu(True))
    if project is not None:
        await state.update_data(project_id=project.id)
        await show_project_menu(message, project, session)


@router.callback_query(F.data == "cancel")
async def cancel_callback(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    await callback.answer("Действие отменено")
    await cancel(callback.message, state, session, account)


@router.callback_query(F.data.in_({"auth:login", "auth:register"}))
async def choose_credentials(callback: CallbackQuery, state: FSMContext, account: User | None):
    await callback.answer()
    if account:
        await callback.message.answer("Telegram уже привязан.", reply_markup=main_menu(True))
        return
    if callback.data == "auth:login":
        await begin_credentials(callback.message, state, "login")
    else:
        await begin_credentials(callback.message, state, "register")


async def begin_credentials(message, state, mode):
    data = await state.get_data()
    await state.set_data({key: data[key] for key in ("desktop_auth_code", "welcome_language") if key in data})
    await prompt_username(message, state, mode)


@router.callback_query(F.data.in_({"auth:language:ru", "auth:language:en"}))
async def welcome_language(callback: CallbackQuery, state: FSMContext, account: User | None):
    await callback.answer()
    if account is None:
        await change_welcome_language(callback.message, state, callback.data.rsplit(":", 1)[1])


async def change_welcome_language(message, state, language):
    await state.set_state(None)
    await state.set_data({"welcome_language": language})
    bot_language.set(language)
    await show_welcome(message)


async def guest_auth_error(message, state, text):
    await state.set_state(None)
    await state.set_data({"welcome_language": bot_language.get()})
    await send_navigation(message.bot, message.chat.id, bot_language.get(), signed_in=False, text=text)


@router.message(AccountSetup.username)
async def username_input(message: Message, state: FSMContext, session: AsyncSession, account: User | None):
    mode = (await state.get_data())["auth_mode"]
    try:
        username = TypeAdapter(LoginIdentifier if mode == "login" else Username).validate_python(message.text or "")
    except ValidationError:
        prompt = "Введите логин или Email Loomis:" if mode == "login" else USERNAME_ERROR
        await message.answer(prompt, reply_markup=cancel_keyboard() if account is None else None)
        return
    if mode == "profile_username":
        if account is None:
            await state.clear()
            return
        try:
            await update_credentials(AccountCredentialsUpdate(username=username), session, account)
        except HTTPException as exc:
            await answer_error(message, exc)
            return
        await state.clear()
        await message.answer("Логин изменён.", reply_markup=main_menu(True))
        await show_account_settings(message, account)
        return
    await state.update_data(auth_username=username)
    if mode == "register":
        await state.set_state(AccountSetup.email)
        await message.answer("Введите адрес электронной почты:", reply_markup=cancel_keyboard())
        return
    await state.set_state(AccountSetup.password)
    await message.answer(PASSWORD_HINT if mode == "oauth" else "Введите пароль Loomis:", reply_markup=cancel_keyboard())


async def prompt_oauth_username(message, state, pending_token):
    await state.set_data({"oauth_registration": pending_token, "welcome_language": bot_language.get()})
    await prompt_username(message, state, "oauth")


async def begin_bot_telegram_registration(message, state, session):
    sender = message.from_user
    account = await session.scalar(select(User).where(User.telegram_id == sender.id))
    if account is not None:
        await complete_bot_sign_in(session, account, sender, {})
        await state.clear()
        await show_account_menu(message, session, account, MAIN_MENU)
        return
    pending_token = await issue_oauth_registration(
        session, {"telegram_id": sender.id, "telegram_username": telegram_name(sender), "bot_sender": sender.id},
        language=bot_language.get(),
    )
    await save_account(session)
    await prompt_oauth_username(message, state, pending_token)


def telegram_name(sender) -> str:
    return f"@{sender.username}" if sender.username else sender.full_name


@router.message(AccountSetup.password)
async def password_input(message: Message, state: FSMContext, session: AsyncSession, account: User | None):
    if account is not None:
        await state.clear()
        await show_account_menu(message, session, account, MAIN_MENU)
        return
    if message.text is not None:
        with suppress(TelegramAPIError):
            await message.delete()
    data = await state.get_data()
    if data["auth_mode"] in {"register", "oauth"}:
        try:
            validate_password_strength(message.text or "", data["auth_username"], data.get("email"))
        except PasswordStrengthError as error:
            await message.answer(str(error.detail), reply_markup=cancel_keyboard())
            return
        await state.update_data(registration_password_hash=await password_hash(message.text))
        await state.set_state(AccountSetup.password_confirm)
        await message.answer("Повторите пароль:", reply_markup=cancel_keyboard())
        return
    try:
        credentials = Credentials(username=data["auth_username"], password=message.text or "")
        user = await authenticate(session, credentials)
        if user.email_verified and user.email:
            key = await begin_password_login(session, user, telegram_id=message.from_user.id)
            await state.update_data(password_login_key=key)
            await state.set_state(AccountSetup.password_login_code)
            await message.answer("Введите 6-значный код из письма:", reply_markup=cancel_keyboard())
            return
        text = await complete_bot_sign_in(session, user, message.from_user, data)
    except ValidationError:
        await message.answer("Введите пароль Loomis:", reply_markup=cancel_keyboard())
        return
    except (HTTPException, IntegrityError) as error:
        await session.rollback()
        detail = str(error.detail) if isinstance(error, HTTPException) else "Логин, Email, Telegram или GitHub уже привязан к аккаунту."
        await message.answer(detail, reply_markup=cancel_keyboard())
        return
    await state.clear()
    await show_account_menu(message, session, user, text)
    await message.answer("Привяжите Email в настройках аккаунта.")


@router.message(AccountSetup.password_confirm)
async def confirm_registration_password(message: Message, state: FSMContext, session: AsyncSession,
                                        account: User | None):
    if account is not None:
        await state.clear()
        await show_account_menu(message, session, account, MAIN_MENU)
        return
    if message.text is not None:
        with suppress(TelegramAPIError):
            await message.delete()
    data = await state.get_data()
    confirmation_hash = data.pop("registration_password_hash")
    password = message.text or ""
    await state.set_data(data)
    await state.set_state(AccountSetup.password)
    if not await password_matches(password, confirmation_hash):
        await message.answer("Пароли не совпадают. Введите пароль заново:", reply_markup=cancel_keyboard())
        return
    sender = message.from_user
    try:
        if data["auth_mode"] == "oauth":
            user = await finish_oauth_registration(session, OAuthRegistration(
                username=data["auth_username"], password=password, password_confirm=password,
                pending_token=data["oauth_registration"],
            ), telegram_id=sender.id)
            await state.clear()
            await show_account_menu(message, session, user, "Аккаунт создан.")
            return
        credentials = EmailRegistration(username=data["auth_username"], password=password, password_confirm=password,
                                        email=data["email"], language=bot_language.get())
        key = await begin_registration(session, credentials, telegram_id=sender.id,
                                       telegram_name=telegram_name(sender))
    except PasswordStrengthError as error:
        await session.rollback()
        await message.answer(str(error.detail), reply_markup=cancel_keyboard())
        return
    except HTTPException as error:
        await session.rollback()
        await guest_auth_error(message, state, str(error.detail))
        return
    await state.update_data(email_key=key, email_mode="register")
    await state.set_state(AccountSetup.email_code)
    await message.answer("Введите 6-значный код из письма:", reply_markup=cancel_keyboard())


@router.message(AccountSetup.password_login_code)
async def password_login_code(message: Message, state: FSMContext, session: AsyncSession, account: User | None):
    if account is not None:
        await state.clear()
        await show_account_menu(message, session, account, MAIN_MENU)
        return
    if message.text is not None:
        with suppress(TelegramAPIError):
            await message.delete()
    data = await state.get_data()
    try:
        code = VerifyCode(key=data["password_login_key"], code=message.text or "")
        user = await verify_password_login(session, code, telegram_id=message.from_user.id)
        text = await complete_bot_sign_in(session, user, message.from_user, data)
    except ValidationError:
        await message.answer("Введите 6-значный код из письма:", reply_markup=cancel_keyboard())
        return
    except (HTTPException, IntegrityError) as error:
        await session.rollback()
        if isinstance(error, HTTPException) and error.detail == CHALLENGE_ERROR:
            await message.answer(CHALLENGE_ERROR, reply_markup=cancel_keyboard())
        else:
            await guest_auth_error(message, state, str(error.detail) if isinstance(error, HTTPException)
                                   else "Логин или Telegram уже привязан к аккаунту.")
        return
    await state.clear()
    await show_account_menu(message, session, user, text)


async def complete_bot_sign_in(session: AsyncSession, user: User, sender, data: dict) -> str:
    await bind_telegram_account(session, user, sender.id, telegram_name(sender))
    desktop_code = data.get("desktop_auth_code")
    if desktop_code and not await resolve_telegram_login(session, desktop_code, sender.id, user.id):
        raise HTTPException(410, "Запрос входа истёк или недоступен.")
    user.language = bot_language.get()
    await save_account(session)
    return "Вход в Loomis Desktop подтверждён." if desktop_code else "Вы вошли в Loomis."


@router.callback_query(F.data == "auth:github")
async def start_bot_github_login(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None,
                                 dispatcher: Dispatcher):
    await callback.answer()
    if account is not None:
        await show_account_menu(callback.message, session, account, MAIN_MENU)
        return
    await begin_bot_github_login(callback.message, callback.from_user, state, dispatcher)


async def begin_bot_github_login(message, sender, state, dispatcher):
    if await state.get_state() == AccountSetup.sign_in_github.state:
        return
    try:
        flow = await request_github_device(f"telegram:{sender.id}", repository_access=True)
    except HTTPException:
        await guest_auth_error(message, state, "Не удалось начать вход через GitHub. Повторите попытку.")
        return
    device = GitHubDevicePoll.model_validate(flow)
    await message.answer(
        f'Код GitHub: <code>{escape(flow["user_code"])}</code>\n'
        'Введите код на <a href="https://github.com/login/device">github.com/login/device</a>. '
        'Бот сообщит о результате.',
        parse_mode="HTML", reply_markup=cancel_keyboard(),
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )
    await state.update_data(github_device_code=device.device_code)
    await state.set_state(AccountSetup.sign_in_github)
    orchestrator.background_reply(wait_for_bot_github_login(
        message, sender, device, flow["interval"], state, dispatcher.fsm.events_isolation,
    ))


async def github_sign_in_pending(state, device):
    return (await state.get_state() == AccountSetup.sign_in_github.state
            and (await state.get_data()).get("github_device_code") == device.device_code)


async def wait_for_bot_github_login(message, sender, device, interval, state, isolation):
    error_text = "Код GitHub истёк. Начните вход заново."
    token = None
    while time() < device.expires_at:
        await asyncio.sleep(min(interval, max(0, device.expires_at - time())))
        if not await github_sign_in_pending(state, device):
            return
        try:
            result = await exchange_github_device(device, f"telegram:{sender.id}")
        except HTTPException:
            error_text = "Не удалось завершить вход через GitHub. Повторите попытку."
            break
        if isinstance(result, str):
            token = result
            break
        if result["status"] == "access_denied":
            error_text = "Вход через GitHub отклонён."
            break
        if result["status"] == "expired_token":
            break
        if result["status"] == "slow_down":
            interval = max(interval + 5, result["interval"] or 0)

    async with isolation.lock(key=state.key):
        if not await github_sign_in_pending(state, device):
            return
        data = await state.get_data()
        if token is not None:
            try:
                async with async_session_factory() as session:
                    user = await github_login_account(session, token, language=bot_language.get(),
                                                      telegram_id=sender.id, telegram_name=telegram_name(sender))
                    if isinstance(user, dict):
                        await prompt_oauth_username(message, state, user["pending_token"])
                        return
                    text = await complete_bot_sign_in(session, user, sender, data)
                    await state.clear()
                    await state.update_data(welcome_language=bot_language.get())
                    await show_account_menu(message, session, user, text)
            except HTTPException as error:
                error_text = str(error.detail) if error.status_code in (409, 410) else (
                    "Не удалось завершить вход через GitHub. Повторите попытку."
                )
            except IntegrityError:
                error_text = "Логин или Telegram уже привязан к аккаунту."
            else:
                return
        await guest_auth_error(message, state, error_text)


@router.callback_query(F.data == "new_project")
async def new_project_callback(callback: CallbackQuery, state: FSMContext, account: User | None):
    await callback.answer()
    await new_project(callback.message, state, account)


@router.callback_query(F.data == "projects")
async def projects_callback(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    await callback.answer()
    await leave_project(callback.message, state, account)
    await show_projects(callback.message, session, account)


async def show_account_settings(message, account):
    github = f"GitHub: @{escape(account.github_username)}" if account.github_username else "GitHub: не привязан"
    email_linked = bool(account.email_verified and account.email)
    email = escape(account.email) if email_linked else translate("Не привязана")
    login = escape(account.login_name or account.username or "Loomis")
    await message.answer(
        f"<b>Аккаунт</b> · {login}\n"
        f"{translate('Электронная почта')}: {email}\n{github}",
        parse_mode="HTML", reply_markup=profile_keyboard(account.github_linked, email_linked),
    )


@router.callback_query(F.data.in_({"profile", "profile:back"}))
async def profile_callback(callback: CallbackQuery, state: FSMContext, account: User | None):
    if account is None:
        await callback.answer("Привяжите Telegram к аккаунту Loomis.", show_alert=True)
        return
    await callback.answer()
    await leave_project(callback.message, state, account)
    if callback.data == "profile:back":
        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.message.answer(MAIN_MENU, reply_markup=main_menu(True))
    else:
        await show_account_settings(callback.message, account)


async def show_bot_settings(message, state):
    await state.set_state(BotSettings.menu)
    await message.answer("Настройки", reply_markup=reply_keyboard(SETTINGS_ROWS))


async def show_general_settings(message, state, account):
    await state.set_state(BotSettings.general)
    logs = "Рабочие логи в Telegram: включены" if account.tg_logs_enabled else "Рабочие логи в Telegram: выключены"
    await message.answer(f"Общие\n{logs}", reply_markup=reply_keyboard(GENERAL_ROWS))


@router.message(BotSettings.menu, MagicData(F.account), F.text.in_(SETTINGS_BUTTONS))
async def settings_navigation(message: Message, state: FSMContext, account: User):
    label = SETTINGS_BUTTONS[message.text]
    if label == "Общие":
        await show_general_settings(message, state, account)
    elif label == "Язык":
        await state.set_state(BotSettings.language)
        await message.answer("Выберите язык.", reply_markup=reply_keyboard(LANGUAGE_ROWS))
    else:
        await state.clear()
        await message.answer(MAIN_MENU, reply_markup=main_menu(True))


@router.message(BotSettings.general, MagicData(F.account), F.text.in_(GENERAL_BUTTONS))
async def general_navigation(message: Message, state: FSMContext, session: AsyncSession, account: User):
    label = GENERAL_BUTTONS[message.text]
    if label == GENERAL_ROWS[0][0]:
        await session.execute(update(User).where(User.id == account.id).values(tg_logs_enabled=~User.tg_logs_enabled))
        await session.commit()
        await session.refresh(account)
        await show_general_settings(message, state, account)
    else:
        await show_bot_settings(message, state)


@router.message(BotSettings.language, MagicData(F.account), F.text.in_(LANGUAGE_BUTTONS))
async def settings_language(message: Message, state: FSMContext, session: AsyncSession, account: User):
    label = LANGUAGE_BUTTONS[message.text]
    if label == "Назад":
        await show_bot_settings(message, state)
        return
    language = "ru" if label == "Русский" else "en"
    await update_preferences(UserPreferences(language=language), session, account)
    bot_language.set(language)
    await set_chat_commands(message.bot, message.chat.id, language)
    await message.answer("Язык сохранён.", reply_markup=reply_keyboard(LANGUAGE_ROWS))


github_flows = set()


@router.callback_query(F.data.in_({"profile:github", "profile:unlink"}))
async def account_github(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    if account is None:
        await callback.answer("Привяжите Telegram к аккаунту Loomis.", show_alert=True)
        return
    await callback.answer()
    message = callback.message
    unlink = callback.data == "profile:unlink"
    if unlink:
        try:
            require_other_provider(account, "github")
        except HTTPException as exc:
            await message.answer(str(exc.detail))
            return
    if unlink and not account.github_linked:
        await show_account_settings(message, account)
    elif unlink and account.has_password:
        await state.clear()
        await state.set_state(AccountSetup.github_unlink_password)
        await message.answer("Введите текущий пароль для отвязки GitHub.", reply_markup=cancel_keyboard())
    elif not unlink and account.github_linked:
        await show_account_settings(message, account)
    elif account.id in github_flows:
        await message.answer("Код уже выдан. Используйте предыдущее сообщение.")
    else:
        owner_id = account.id
        github_flows.add(owner_id)
        try:
            flow = await start_github_unlink(session, account) if unlink else await start_github_device(account)
            await message.answer(
                f'Код GitHub: <code>{escape(flow["user_code"])}</code>\n'
                'Введите код на <a href="https://github.com/login/device">github.com/login/device</a>. '
                'Бот сообщит о результате.', parse_mode="HTML",
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        except HTTPException as exc:
            github_flows.discard(owner_id)
            await answer_error(message, exc)
        except BaseException:
            github_flows.discard(owner_id)
            raise
        else:
            orchestrator.background_reply(wait_for_github(message, owner_id, callback.from_user.id, flow, unlink=unlink))


@router.message(AccountSetup.github_unlink_password, F.text)
async def github_unlink_password(message: Message, state: FSMContext, session: AsyncSession, account: User | None):
    with suppress(TelegramAPIError):
        await message.delete()
    if account is None:
        await state.clear()
        await show_welcome(message)
        return
    try:
        await disconnect_github(GitHubUnlinkPassword(password=message.text), session, account)
    except ValidationError:
        await message.answer("Неверный текущий пароль.")
        return
    except HTTPException as exc:
        await answer_error(message, exc)
        return
    await state.clear()
    await message.answer("GitHub отвязан.", reply_markup=main_menu(True))
    await show_account_settings(message, account)


async def wait_for_github(message, owner_id, telegram_id, flow, *, unlink):
    interval = flow["interval"]
    request = GitHubDevicePoll.model_validate(flow)
    try:
        while (remaining := request.expires_at - time()) > 0:
            await asyncio.sleep(min(interval, remaining))
            async with async_session_factory() as session:
                account = await session.get(User, owner_id)
                if account is None or account.telegram_id != telegram_id or account.telegram_signed_out:
                    return
                bot_language.set(account.language)
                if unlink != account.github_linked:
                    await show_account_settings(message, account)
                    return
                poll = poll_github_unlink if unlink else poll_github_device
                result = await poll(request, session, account)
                status = result["status"]
                if status == "authorized":
                    await show_account_settings(message, account)
                    return
            if status == "access_denied":
                await message.answer("Вход через GitHub отклонён.")
                return
            if status == "expired_token":
                break
            if status == "slow_down":
                interval = max(interval + 5, result["interval"] or 0)
        await message.answer("Код GitHub истёк. Начните вход заново.")
    except HTTPException as exc:
        await answer_error(message, exc)
    finally:
        github_flows.discard(owner_id)


@router.callback_query(F.data == "profile:new_password")
async def new_password_callback(callback: CallbackQuery, state: FSMContext, account: User | None):
    if account is None:
        await callback.answer("Привяжите Telegram к аккаунту Loomis.", show_alert=True)
        return
    await callback.answer()
    await state.clear()
    if not account.has_password:
        await state.set_state(AccountSetup.new_password)
        await callback.message.answer(PASSWORD_HINT, reply_markup=cancel_keyboard())
        return
    await state.set_state(AccountSetup.old_password)
    await callback.message.answer("Введите старый пароль:", reply_markup=cancel_keyboard())
    await callback.message.answer("Восстановление пароля", reply_markup=inline_menu([
        [("Не помню старый пароль", "profile:reset")],
    ]))


@router.callback_query(F.data == "profile:new_username")
async def profile_credentials_callback(callback: CallbackQuery, state: FSMContext, account: User | None):
    await callback.answer()
    if account is None:
        return
    await state.clear()
    await prompt_username(callback.message, state, "profile_username")


@router.message(AccountSetup.new_password)
async def new_password_input(message: Message, state: FSMContext, session: AsyncSession, account: User | None):
    if message.text is not None:
        with suppress(TelegramAPIError):
            await message.delete()
    if account is None:
        await state.clear()
        return
    password = message.text or ""
    try:
        validate_password_strength(password, account.username, account.email)
    except PasswordStrengthError as exc:
        await answer_error(message, exc)
        return
    try:
        previous = (await state.get_data()).get("verified_password_hash")
        await change_password(session, account, password, previous)
        await save_account(session)
    except HTTPException as exc:
        await state.clear()
        await answer_error(message, exc)
        return
    await state.clear()
    await message.answer("Пароль изменён.", reply_markup=main_menu(True))
    await show_account_settings(message, account)


@router.message(AccountSetup.old_password)
async def old_password_input(message: Message, state: FSMContext, account: User | None):
    if account is None:
        await state.clear()
        return
    if not message.text or len(message.text) > 1024:
        await message.answer("Введите старый пароль:")
        return
    with suppress(TelegramAPIError):
        await message.delete()
    if not await password_matches(message.text, account.password_hash):
        await message.answer("Неверный старый пароль.")
        return
    await state.update_data(verified_password_hash=account.password_hash)
    await state.set_state(AccountSetup.new_password)
    await message.answer(PASSWORD_HINT, reply_markup=cancel_keyboard())


@router.callback_query(F.data.in_({"profile:email", "profile:email_unlink"}))
async def profile_email(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    await callback.answer()
    if account is None:
        return
    if callback.data == "profile:email_unlink":
        try:
            result = await start_email_unlink(session, account)
        except HTTPException as exc:
            await answer_error(callback.message, exc)
            return
        await state.clear()
        await state.update_data(email_mode="unlink", email_key=result["key"])
        await state.set_state(AccountSetup.email_code)
        await callback.message.answer("Введите 6-значный код из письма:", reply_markup=cancel_keyboard())
    elif account.email_verified and account.email:
        await show_account_settings(callback.message, account)
    else:
        await state.clear()
        await state.update_data(email_mode="link")
        await state.set_state(AccountSetup.email)
        await callback.message.answer("Введите адрес электронной почты:", reply_markup=cancel_keyboard())


@router.message(AccountSetup.email)
async def email_input(message: Message, state: FSMContext, session: AsyncSession, account: User | None):
    try:
        email = EmailInput(email=message.text or "")
        if (await state.get_data()).get("email_mode") == "link":
            if account is None:
                await state.clear()
                return
            result = await start_email_link(email, session, account)
        else:
            if account is not None:
                await state.clear()
                return
            await state.update_data(email=email.email)
            await state.set_state(AccountSetup.password)
            await message.answer(PASSWORD_HINT, reply_markup=cancel_keyboard())
            return
    except ValidationError:
        if account is None:
            await guest_auth_error(message, state, "Введите корректный адрес электронной почты:")
        else:
            await message.answer("Введите корректный адрес электронной почты:")
        return
    except HTTPException as exc:
        if account is None:
            await guest_auth_error(message, state, str(exc.detail))
        else:
            await answer_error(message, exc)
        return
    await state.update_data(email_key=result["key"])
    await state.set_state(AccountSetup.email_code)
    await message.answer("Введите 6-значный код из письма:", reply_markup=cancel_keyboard())


@router.message(AccountSetup.email_code)
async def email_code_input(message: Message, state: FSMContext, session: AsyncSession, account: User | None):
    data = await state.get_data()
    mode = data.get("email_mode")
    try:
        proof = VerifyCode(key=data["email_key"], code=message.text or "")
        with suppress(TelegramAPIError):
            await message.delete()
        if mode == "register" and account is None:
            user = await confirm_registration(session, proof, telegram_id=message.from_user.id,
                                              desktop_code=data.get("desktop_auth_code"))
        elif mode == "link" and account is not None:
            await verify_email_link(proof, session, account)
        elif mode == "unlink" and account is not None:
            await verify_email_unlink(proof, session, account)
        else:
            await state.clear()
            return
    except ValidationError:
        if account is None:
            await message.answer("Введите 6-значный код из письма:", reply_markup=cancel_keyboard())
        else:
            await message.answer("Введите 6-значный код из письма:")
        return
    except HTTPException as exc:
        if account is None:
            if exc.detail == CHALLENGE_ERROR:
                await message.answer(CHALLENGE_ERROR, reply_markup=cancel_keyboard())
            else:
                await guest_auth_error(message, state, str(exc.detail))
        else:
            await answer_error(message, exc)
        return
    await state.clear()
    if mode == "register":
        text = "Вход в Loomis Desktop подтверждён." if data.get("desktop_auth_code") else "Аккаунт создан."
        await show_account_menu(message, session, user, text)
    else:
        text = "Email отвязан." if mode == "unlink" else "Электронная почта подтверждена."
        await message.answer(text, reply_markup=main_menu(True))
        await show_account_settings(message, account)


@router.callback_query(F.data.in_({"auth:reset", "profile:reset"}))
async def bot_recovery_start(callback: CallbackQuery, state: FSMContext, account: User | None):
    await callback.answer()
    if (callback.data == "profile:reset") != (account is not None):
        return
    await begin_bot_recovery(callback.message, state, account)


async def begin_bot_recovery(message, state, account):
    await state.clear()
    await state.update_data(recovery_user=account.id if account else None)
    await state.set_state(AccountSetup.recovery_method)
    await message.answer("Отменить восстановление можно кнопкой ниже.", reply_markup=cancel_keyboard())
    await message.answer("Выберите способ восстановления пароля.", reply_markup=recovery_keyboard())


@router.callback_query(AccountSetup.recovery_method, F.data.in_({
    "reset:method:email", "reset:method:github", "reset:method:telegram",
}))
async def bot_recovery_method(callback: CallbackQuery, state: FSMContext, session: AsyncSession,
                              account: User | None):
    await callback.answer()
    if (await state.get_data())["recovery_user"] != (account.id if account else None):
        await state.clear()
        return
    method = callback.data.rsplit(":", 1)[1]
    if account is not None:
        await prompt_recovery(callback.message, state, session, account, "", method)
    else:
        await state.update_data(recovery_method=method)
        await state.set_state(AccountSetup.recovery_identifier)
        prompt = "Введите адрес электронной почты:" if method == "email" else "Введите электронную почту или логин:"
        await callback.message.answer(prompt, reply_markup=cancel_keyboard())


@router.message(AccountSetup.recovery_identifier)
async def bot_recovery_identifier(message: Message, state: FSMContext, session: AsyncSession,
                                  account: User | None):
    if account is not None:
        await state.clear()
        return
    method = (await state.get_data())["recovery_method"]
    try:
        recovery = RecoveryStart(identifier=message.text or "", method=method)
    except ValidationError:
        await guest_auth_error(message, state, EMAIL_ERROR if method == "email" else "Введите электронную почту или логин:")
        return
    await prompt_recovery(message, state, session, None, recovery.identifier, method)


async def prompt_recovery(message, state, session, account, identifier, method):
    try:
        flow = await begin_recovery(session, account, identifier, method)
    except HTTPException as exc:
        if account is None:
            await guest_auth_error(message, state, str(exc.detail))
        else:
            await answer_error(message, exc)
        return
    await state.update_data(recovery=flow, next_check=0)
    if flow["method"] == "email":
        await state.set_state(AccountSetup.recovery_code)
        await message.answer("Если к аккаунту привязана почта, мы отправили на неё код.",
                             reply_markup=cancel_keyboard())
        await message.answer("Введите 6-значный код из письма:")
        return
    await state.set_state(AccountSetup.recovery_wait)
    rows = [[("Проверить подтверждение", "reset:check")], [("Отмена", "cancel")]]
    if flow["method"] == "github":
        await state.update_data(next_check=time() + flow["interval"])
        await message.answer(
            translate("Введите код на GitHub.") + f'\n<code>{escape(flow["user_code"])}</code>\n'
            'https://github.com/login/device', parse_mode="HTML", reply_markup=inline_menu(rows),
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    else:
        await message.answer("Подтвердите сброс в привязанном Telegram.", reply_markup=inline_menu(rows))


@router.callback_query(AccountSetup.recovery_wait, F.data == "reset:check")
async def bot_recovery_check(callback: CallbackQuery, state: FSMContext, session: AsyncSession,
                             account: User | None):
    data = await state.get_data()
    flow = data["recovery"]
    if data["recovery_user"] != (account.id if account else None):
        await callback.answer()
        await state.clear()
        await callback.message.answer("Подтверждение недоступно или истекло. Начните заново.",
                                      reply_markup=main_menu(account is not None))
        return
    if time() < data["next_check"]:
        await callback.answer("Подтверждение ещё ожидается.")
        return
    try:
        if flow["method"] == "github":
            result = await poll_github_recovery(RecoveryDevicePoll.model_validate(flow), session)
            if result["status"] == "slow_down":
                flow["interval"] = max(flow["interval"] + 5, result.get("interval") or 0)
            await state.update_data(recovery=flow, next_check=time() + flow["interval"])
        else:
            result = await poll_recovery(AuthSecret(key=flow["key"]), session)
            await state.update_data(next_check=time() + 1)
    except HTTPException as exc:
        await callback.answer()
        if account is None:
            await guest_auth_error(callback.message, state, str(exc.detail))
        else:
            await callback.message.answer(str(exc.detail), reply_markup=main_menu(True))
            await state.clear()
        return
    if result["status"] in {"pending", "authorization_pending", "slow_down"}:
        await callback.answer("Подтверждение ещё ожидается.")
    elif result["status"] == "authorized":
        await callback.answer()
        await bot_recovery_password_prompt(callback.message, state, result.get("key", flow["key"]))
    else:
        await callback.answer()
        await state.clear()
        await callback.message.answer("Подтверждение недоступно или истекло. Начните заново.",
                                      reply_markup=main_menu(account is not None))


@router.callback_query(F.data.startswith("unlink_tg:"))
async def bot_confirm_telegram_unlink(callback: CallbackQuery, session: AsyncSession, state: FSMContext,
                                      account: User | None):
    key = callback.data.split(":", 1)[1]
    try:
        unlinked = await resolve_telegram_unlink(session, callback.from_user.id, key)
    except HTTPException as exc:
        await callback.answer(str(exc.detail), show_alert=True)
        return
    if unlinked:
        await callback.answer()
        await callback.message.edit_reply_markup(reply_markup=None)
        if account:
            orchestrator.telegram_projects.pop(account.id, None)
        await state.set_state(None)
        await state.set_data({"welcome_language": bot_language.get()})
        await show_welcome(callback.message)
    else:
        await callback.answer(
            "Подтверждение недоступно или истекло.",
            show_alert=True,
        )


@router.callback_query(F.data.startswith("reset_yes:") | F.data.startswith("reset_no:"))
async def bot_recovery_telegram(callback: CallbackQuery, session: AsyncSession):
    action, key = callback.data.split(":", 1)
    approved = action == "reset_yes"
    if await resolve_recovery_telegram(session, callback.from_user.id, key, approved):
        await callback.answer()
        await callback.message.edit_text("Сброс пароля подтверждён." if approved else "Сброс пароля отклонён.")
    else:
        await callback.answer("Подтверждение недоступно или истекло. Начните заново.", show_alert=True)


@router.message(AccountSetup.recovery_code)
async def bot_recovery_code(message: Message, state: FSMContext, session: AsyncSession, account: User | None):
    try:
        flow = (await state.get_data())["recovery"]
        proof = VerifyCode(key=flow["key"], code=message.text or "")
        with suppress(TelegramAPIError):
            await message.delete()
        result = await verify_recovery(proof, session)
    except ValidationError:
        if account is None:
            await guest_auth_error(message, state, "Введите 6-значный код из письма:")
        else:
            await message.answer("Введите 6-значный код из письма:")
        return
    except HTTPException as exc:
        if account is None:
            await guest_auth_error(message, state, str(exc.detail))
        else:
            await answer_error(message, exc)
        return
    await bot_recovery_password_prompt(message, state, result["key"])


async def bot_recovery_password_prompt(message, state, key):
    await state.update_data(recovery_grant=key)
    await state.set_state(AccountSetup.recovery_password)
    await message.answer(PASSWORD_HINT, reply_markup=cancel_keyboard())


@router.message(AccountSetup.recovery_password)
async def bot_recovery_password(message: Message, state: FSMContext, session: AsyncSession,
                                account: User | None):
    data = await state.get_data()
    sender = message.from_user
    if message.text:
        with suppress(TelegramAPIError):
            await message.delete()
    if data["recovery_user"] != (account.id if account else None):
        await state.clear()
        await message.answer("Подтверждение недоступно или истекло. Начните заново.")
        return
    try:
        proof = RecoveryPassword(key=data["recovery_grant"], password=message.text or "")
        user_id = await complete_recovery(
            session, proof, require_user_id=data["recovery_user"],
            telegram_id=sender.id if account is None else None,
            telegram_name=telegram_name(sender) if account is None else None,
        )
    except ValidationError:
        if account is None:
            await guest_auth_error(message, state, PASSWORD_HINT)
        else:
            await message.answer(PASSWORD_HINT)
        return
    except HTTPException as exc:
        if account is None:
            await guest_auth_error(message, state, str(exc.detail))
        else:
            await answer_error(message, exc)
        return
    await state.clear()
    user = await session.get_one(User, user_id)
    if account is not None:
        await message.answer("Пароль изменён.", reply_markup=main_menu(True))
        await show_account_settings(message, user)
    elif user.telegram_id == sender.id:
        await show_account_menu(message, session, user, "Пароль изменён.")
    else:
        await message.answer("Пароль изменён. Откройте Loomis Desktop или привязанный Telegram.",
                             reply_markup=main_menu(False))



@router.callback_query(F.data.startswith("approve:") | F.data.startswith("reject:"))
async def confirm_telegram_login(callback: CallbackQuery, session: AsyncSession, state: FSMContext,
                                 account: User | None):
    if not isinstance(callback.message, Message) or callback.message.chat.type != "private":
        await callback.answer("Запрос входа недоступен.", show_alert=True)
        return
    action, code = callback.data.split(":", 1)
    approved = action == "approve"
    if (approved and account is None) or not await resolve_telegram_login(
        session, code, callback.from_user.id, account.id if approved else None,
    ):
        await session.rollback()
        await callback.answer("Запрос входа истёк или недоступен.", show_alert=True)
        return
    await session.commit()
    if (await state.get_data()).get("desktop_auth_code") == code:
        await state.clear()
    await callback.answer()
    await callback.message.edit_text("Вход в Loomis Desktop подтверждён." if approved else "Вход отклонён.")


@router.callback_query(F.data.startswith("project:"))
async def project_card(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    project_id = int(callback.data.split(":", 1)[1])
    project = await owned_project(session, account, project_id)
    await callback.answer()
    if project is None:
        await callback.message.answer("Проект не найден.")
        return
    await select_project(callback.message, state, account, project.id)
    if project.status == "draft":
        await state.set_state(ProjectSetup.spec_buffer)
    else:
        await state.set_state(AgentInteraction.question)
    if project.status == "completed":
        await show_completion(callback.message, project, session)
        return
    await show_project_menu(callback.message, project, session)


async def current_project_keyboard(project, session, *, workspace_missing):
    recovery = await team_recovery(project, session)
    return project_keyboard(project, workspace_missing=workspace_missing, missing_slots=bool(recovery.slots))


async def workspace_missing(project, session):
    try:
        return await reconcile_workspace(project, session) is None
    except (HTTPException, OSError, RuntimeError, ValueError):
        return True


async def show_project_menu(message, project, session, *, callback=None):
    missing = await workspace_missing(project, session)
    markup = await current_project_keyboard(project, session, workspace_missing=missing)
    if callback is not None and callback.message.reply_markup != markup:
        with suppress(TelegramAPIError):
            await callback.message.edit_reply_markup(reply_markup=markup)
            return
    await message.answer(f"{project.name}\nСтатус: {status_label(project.status)}\n{workspace_details(project)}",
                         parse_mode=None, reply_markup=markup)


async def refresh_project_menu(callback, project, session):
    await show_project_menu(callback.message, project, session, callback=callback)


async def show_completion(message, project, session):
    markup = await current_project_keyboard(project, session, workspace_missing=await workspace_missing(project, session))
    summary = (project.turn_state or {}).get(COMPLETION_SUMMARY_KEY)
    await session.close()
    if summary is None:
        # Older completed projects have no snapshot. Serialize the first read
        # with project transitions before saving it for subsequent opens.
        async with orchestrator.runtime(project.id).execution_lock:
            async with async_session_factory() as fresh_session:
                current = await fresh_session.get(Project, project.id)
                if current is None or current.deleted_at is not None or current.status != "completed":
                    return
                state = dict(current.turn_state or {})
                summary = state.get(COMPLETION_SUMMARY_KEY)
                if summary is None:
                    summary = await collect_completion_summary(current, fresh_session)
                    current.turn_state = {**state, COMPLETION_SUMMARY_KEY: summary}
                    await fresh_session.commit()
    for index, part in enumerate(telegram_html(translate(completion_summary(summary)))):
        await message.answer(part, parse_mode="HTML", reply_markup=markup if index == 0 else None)


def workspace_details(project: Project) -> str:
    if project.delivery_mode == "mobile":
        return "Результат придёт в Telegram."
    path = f"Папка проекта на ПК: {project.workspace_path}" if project.workspace_path else translate(
        "Рабочая папка на сервере ещё не настроена."
    )
    return path + (f"\nGit-репозиторий: {project.git_repo_url}" if project.git_repo_url else "")


async def owned_project(session, account: User | None, project_id: int):
    if account is None:
        return None
    return await session.scalar(select(Project).where(
        Project.id == project_id, Project.owner_id == account.id, Project.deleted_at.is_(None),
    ).execution_options(populate_existing=True))


async def refresh_owned_project_menu(callback, session, account, project_id):
    project = await owned_project(session, account, project_id)
    if project is None:
        await dismiss_confirmation(callback)
    else:
        await refresh_project_menu(callback, project, session)


@router.callback_query(F.data.startswith("open_buffer:"))
async def open_buffer(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    project_id = int(callback.data.split(":", 1)[1])
    project = await buffer_project(session, account, project_id)
    await callback.answer()
    if project is None:
        await refresh_owned_project_menu(callback, session, account, project_id)
    else:
        await select_project(callback.message, state, account, project.id)
        await state.set_state(ProjectSetup.spec_buffer)
        count = await session.scalar(select(func.count(SpecItem.id)).where(SpecItem.project_id == project.id))
        await callback.message.answer(f"Материалы ТЗ — {count} записей. Отправьте текст, изображение, аудио или документ.", reply_markup=spec_keyboard(project.id))


@router.callback_query(F.data.startswith("spec_items:"))
async def list_buffer_items(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    _, project_id, page = callback.data.split(":")
    project = await buffer_project(session, account, int(project_id))
    await callback.answer()
    if project is None:
        await refresh_owned_project_menu(callback, session, account, int(project_id))
        return
    await select_project(callback.message, state, account, project.id)
    await state.set_state(ProjectSetup.spec_buffer)
    page = max(int(page), 0)
    size = 8
    items = list(await session.scalars(
        select(SpecItem).where(SpecItem.project_id == project.id)
        .order_by(SpecItem.position, SpecItem.id).offset(page * size).limit(size + 1)
    ))
    rows = []
    for item in items[:size]:
        preview = " ".join((item.content if item.title == "Текст" else item.title).split())[:52]
        rows.append([(preview or item.title, f"spec_entry:{project.id}:{item.id}:view")])
    pages = []
    if page:
        pages.append(("Назад", f"spec_items:{project.id}:{page - 1}"))
    if len(items) > size:
        pages.append(("Далее", f"spec_items:{project.id}:{page + 1}"))
    if pages:
        rows.append(pages)
    rows.append([("К материалам ТЗ", f"open_buffer:{project.id}")])
    await callback.message.answer("Фрагменты ТЗ" if items else "На этой странице нет фрагментов ТЗ.",
                                  reply_markup=inline_menu(rows))


async def buffer_entry(session, project, item_id):
    return await session.scalar(select(SpecItem).where(SpecItem.id == item_id, SpecItem.project_id == project.id))


@router.callback_query(F.data.startswith("spec_entry:"))
async def manage_buffer_entry(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    _, project_id, item_id, action = callback.data.split(":")
    project = await buffer_project(session, account, int(project_id))
    await callback.answer()
    if project is None:
        await refresh_owned_project_menu(callback, session, account, int(project_id))
        return
    try:
        async with orchestrator.runtime(project.id).execution_lock:
            await require_draft(session, project)
            item = await buffer_entry(session, project, int(item_id))
            if item is None:
                raise HTTPException(404, "Фрагмент ТЗ не найден.")
            if action == "delete":
                await session.delete(item)
                await session.commit()
    except HTTPException as exc:
        await answer_error(callback.message, exc)
        return

    await select_project(callback.message, state, account, project.id)
    await state.set_state(ProjectSetup.spec_buffer)
    if action == "view":
        prefix = f"spec_entry:{project.id}:{item.id}:"
        await answer_formatted(callback.message, item.content)
        await callback.message.answer("Действия с фрагментом", reply_markup=inline_menu([
            [("Редактировать", prefix + "edit"), ("Удалить", prefix + "delete")],
            [("Фрагменты ТЗ", f"spec_items:{project.id}:0")],
        ]))
    elif action == "edit":
        await state.update_data(spec_item_id=item.id)
        await state.set_state(ProjectSetup.spec_edit)
        await callback.message.answer("Отправьте новый текст фрагмента.", reply_markup=inline_menu([
            [("Отмена", f"spec_items:{project.id}:0")],
        ]))
    elif action == "delete":
        await manager.publish_log(project.id, "Фрагмент ТЗ удалён.")
        await callback.message.answer("Фрагмент ТЗ удалён.", reply_markup=spec_keyboard(project.id))


@router.message(ProjectSetup.spec_edit)
async def save_buffer_entry(message: Message, state: FSMContext, session: AsyncSession, account: User | None):
    data = await state.get_data()
    project = await buffer_project(session, account, data.get("project_id"))
    if project is None:
        await state.set_state(None)
        await message.answer("Материалы ТЗ доступны в черновике.")
        return
    content = (message.text or "").strip()
    if not content:
        await message.answer("Отправьте новый текст фрагмента.")
        return
    try:
        async with orchestrator.runtime(project.id).execution_lock:
            await require_draft(session, project)
            item = await buffer_entry(session, project, data.get("spec_item_id"))
            if item is None:
                raise HTTPException(404, "Фрагмент ТЗ не найден.")
            item.content = content
            await session.commit()
    except HTTPException as exc:
        await answer_error(message, exc)
    else:
        await manager.publish_log(project.id, "Фрагмент ТЗ обновлён.")
        await message.answer("Фрагмент ТЗ обновлён.", reply_markup=spec_keyboard(project.id))
    await state.set_data({"project_id": project.id})
    await state.set_state(ProjectSetup.spec_buffer)


@router.callback_query(F.data.startswith("view_spec:"))
async def view_spec(callback: CallbackQuery, session: AsyncSession, account: User | None):
    project_id = int(callback.data.split(":", 1)[1])
    project = await owned_project(session, account, project_id)
    await callback.answer()
    if project is None:
        await callback.message.answer("Проект не найден.")
        return
    if not project.spec_content:
        await callback.message.answer("ТЗ проекта пока не собрано.")
    else:
        for part in telegram_html(project.spec_content):
            await callback.message.answer(part, parse_mode="HTML")


def project_repo_confirmation(repo: str) -> str:
    return sha256(repo.lower().encode()).hexdigest()[:24]


async def confirm_project_deletion(message: Message, project: Project, repo: str | None):
    callback = f"delete_project:{project.id}"
    rows = [
        [("Удалить только в Loomis", f"{callback}:local")],
        [("Удалить также папку проекта", f"{callback}:folder")],
    ]
    text = f"Удалить проект «{project.name}»?"
    if repo:
        text += f"\nРепозиторий GitHub — {repo}"
        key = project_repo_confirmation(repo)
        rows.extend([
            [("Удалить в Loomis + на GitHub", f"{callback}:{key}")],
            [("Удалить папку и репозиторий GitHub", f"{callback}:folder:{key}")],
        ])
    rows.append([("Отмена", f"{callback}:cancel")])
    await message.answer(text, reply_markup=inline_menu(rows))


@router.callback_query(F.data.startswith("delete_project:"))
async def delete_project_callback(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    _, _, payload = callback.data.partition(":")
    project_id, _, choice = payload.partition(":")
    project_id = int(project_id)
    if choice == "cancel":
        await callback.answer()
        await callback.message.edit_reply_markup(reply_markup=None)
        return
    project = await owned_project(session, account, project_id)
    await callback.answer()
    if project is None:
        await callback.message.answer("Проект не найден.")
        return
    repo = github_repo_name(project.git_repo_url)
    if not choice:
        await confirm_project_deletion(callback.message, project, repo)
        return
    delete_folder = choice == "folder" or choice.startswith("folder:")
    delete_remote = choice not in {"local", "folder"}
    if delete_remote and (not repo or choice.removeprefix("folder:") != project_repo_confirmation(repo)):
        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.message.answer("Связанный репозиторий изменился. Откройте удаление проекта заново.")
        return
    if choice:
        await callback.message.edit_reply_markup(reply_markup=None)
    result = await remove_project(project, session, account, delete_remote=delete_remote,
                                  delete_local_folder=delete_folder)
    if not result.project_deleted:
        await callback.message.answer(result.warning)
        await confirm_project_deletion(callback.message, project, repo)
        return
    if orchestrator.telegram_projects.get(account.id) == project.id:
        await leave_project(callback.message, state, account)
    result_text = "Проект и репозиторий GitHub удалены." if result.github_repo_deleted else "Проект удалён."
    await callback.message.answer(result_text + (f"\n{result.warning}" if result.warning else ""))
    await show_projects(callback.message, session, account)


@router.message(ProjectSetup.name)
async def project_name(message: Message, state: FSMContext, account: User | None):
    if account is None:
        await message.answer(LINK_HELP, reply_markup=main_menu(False))
        return
    try:
        data = ProjectCreate(name=message.text or "")
    except ValidationError:
        await message.answer("Введите название проекта текстом, до 255 символов.")
        return
    await state.update_data(project_name=data.name, default_projects_dir=account.default_projects_dir)
    if (await state.get_data()).get("delivery_mode") == "mobile":
        await new_project_options(message, state)
    else:
        await prompt_workspace(message, state, account)


async def prompt_workspace(message, state, account):
    name = (await state.get_data())["project_name"]
    path = new_workspace(name, account.default_projects_dir)
    await state.set_state(ProjectSetup.workspace)
    await message.answer(
        f"Папка по умолчанию: <code>{escape(path)}</code>", parse_mode="HTML",
        reply_markup=inline_menu([
            [("Использовать эту папку", "new_workspace:default")],
            [("Ввести свой путь на ПК", "new_workspace:custom")],
        ]),
    )


def repo_visibility_keyboard(prefix):
    return inline_menu([[("Приватный", f"{prefix}:private"), ("Публичный", f"{prefix}:public")]])


def github_required_keyboard():
    return inline_menu([[("Аккаунт", "profile")]])


async def prompt_project_git(message, state, account, path):
    await state.update_data(workspace_path=path, default_projects_dir=account.default_projects_dir)
    if not (account.github_token and account.github_username):
        await state.update_data(github_visibility=None)
        await message.answer(
            "Чтобы создать репозиторий, подключите GitHub в настройках аккаунта.",
            reply_markup=github_required_keyboard(),
        )
        await new_project_options(message, state)
        return
    await state.set_state(ProjectSetup.git)
    await message.answer(
        "Создать репозиторий на GitHub?",
        reply_markup=inline_menu([[("Да", "new_git:create"), ("Нет", "new_git:skip")]]),
    )


WORKSPACE_PROMPT = r"Введите полный путь к папке на ПК, например D:\Projects\NewApp."


@router.callback_query(ProjectSetup.workspace, F.data.in_({"new_workspace:default", "new_workspace:custom"}))
async def choose_workspace(callback: CallbackQuery, state: FSMContext, account: User | None):
    await callback.answer()
    if account is None:
        return
    if callback.data == "new_workspace:default":
        await prompt_project_git(callback.message, state, account, None)
    else:
        await callback.message.answer(WORKSPACE_PROMPT, reply_markup=cancel_keyboard())


@router.message(ProjectSetup.workspace)
async def enter_workspace(message: Message, state: FSMContext, account: User | None):
    if account is None:
        return
    path = (message.text or "").strip()
    if len(path) > 1024 or not Path(path).is_absolute():
        await message.answer(WORKSPACE_PROMPT)
        return
    await prompt_project_git(message, state, account, path)


@router.callback_query(ProjectSetup.git, F.data.startswith("new_git:"))
async def choose_project_git(callback: CallbackQuery, state: FSMContext, account: User | None):
    await callback.answer()
    if account is None:
        return
    action = callback.data.split(":")[1]
    if action == "create" and account.github_username:
        await callback.message.answer(
            "Кто сможет увидеть код? Публичный репозиторий виден всем. Приватный виден только вам и тем, кому вы дадите доступ.",
            reply_markup=repo_visibility_keyboard("new_git"),
        )
    elif action in {"skip", "private", "public"}:
        await state.update_data(github_visibility=None if action == "skip" else action)
        await new_project_options(callback.message, state)


def setting_rows(settings, prefix, *, commit_options=True):
    exact = settings.commit_mode == "exact_count"
    rows = [
        [(translate("Выбрано: {}").format(translate(label)) if getattr(settings, field) == key else label,
          f"{prefix}{field}:{key}")
         for key, label in options.items()]
        for field, options in SETTING_OPTIONS.items()
        if (commit_options and (not exact or field != "auto_push_mode")) or field not in COMMIT_SETTINGS
    ]
    if exact and commit_options:
        rows.append([(translate("Целевое число коммитов · {}").format(settings.target_commit_count),
                      f"{prefix}target_commit_count")])
    return rows


async def new_project_data(state):
    fields = await state.get_data()
    return ProjectCreateRequest(name=fields["project_name"], **{
        field: value for field, value in fields.items() if field in ProjectCreateRequest.model_fields
    })


async def new_project_options(message, state):
    data = await new_project_data(state)
    await state.set_state(ProjectSetup.options)
    rows = setting_rows(data, "new_option:")
    rows.append([(f"Дедлайн · {data.deadline_minutes} мин.", "new_option:deadline")])
    if data.delivery_mode == "mobile":
        destination = "Результат придёт в Telegram."
        if data.commit_mode == "exact_count":
            rows.append([("Создать репозиторий на GitHub", "new_option:git")])
            if data.github_visibility:
                destination += "\nGitHub: " + translate(
                    "Создать приватный" if data.github_visibility == "private" else "Создать публичный"
                )
    else:
        rows.append([("Изменить папку", "new_option:workspace"), ("Создать репозиторий на GitHub", "new_option:git")])
        git = translate({"private": "Создать приватный", "public": "Создать публичный"}.get(
            data.github_visibility, "Без репозитория",
        ))
        path = data.workspace_path or new_workspace(data.name, (await state.get_data()).get("default_projects_dir"))
        destination = f"Папка на ПК: <code>{escape(path)}</code>\nGitHub: {escape(git)}"
    selected = (await state.get_data()).get("new_models", [])
    destination += "\n" + translate("Выбрано моделей: {}").format(len(selected))
    rows.extend([
        [("Из моделей", "new_option:models"), ("Из пресетов", "new_option:groups")],
        [("Добавить вручную", "new_option:manual")],
        [("Создать проект", "new_option:save"), ("Отмена", "cancel")],
    ])
    await message.answer(
        f"Настройки нового проекта · <b>{escape(data.name)}</b>\n{destination}",
        parse_mode="HTML", reply_markup=inline_menu(rows),
    )


@router.callback_query(ProjectSetup.options, F.data.startswith("new_option:"))
async def change_new_project(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    await callback.answer()
    if account is None:
        return
    _, field, *values = callback.data.split(":")
    message = callback.message
    if field == "target_commit_count":
        await state.set_state(ProjectSetup.target_commit_count)
        await message.answer(COMMIT_COUNT_PROMPT, reply_markup=cancel_keyboard())
    elif field == "deadline":
        await state.set_state(ProjectSetup.deadline)
        await message.answer(DEADLINE_PROMPT, reply_markup=cancel_keyboard())
    elif field == "workspace" and (await new_project_data(state)).delivery_mode == "desktop":
        await prompt_workspace(message, state, account)
    elif field == "git":
        draft = await new_project_data(state)
        if draft.delivery_mode == "desktop" or draft.commit_mode == "exact_count":
            await prompt_project_git(message, state, account, draft.workspace_path)
    elif field in {"models", "groups"}:
        await start_model_picker(message, state, session, account, field, "new")
    elif field == "manual":
        await state.update_data(new_models=[], manual_model=True)
        await finish_new_project(message, state, session, account)
    elif field == "save":
        await finish_new_project(message, state, session, account)
    elif len(values) == 1 and values[0] in SETTING_OPTIONS.get(field, {}):
        await state.update_data({field: values[0]})
        if (field == "commit_mode" and values != ["exact_count"]
                and (await new_project_data(state)).delivery_mode == "mobile"):
            await state.update_data(github_visibility=None)
        await new_project_options(message, state)


DEADLINE_PROMPT = "Введите дедлайн запроса целым числом от 1 до 1440 минут."


@router.message(ProjectSetup.deadline)
async def new_project_deadline(message: Message, state: FSMContext):
    try:
        data = ProjectPatch(deadline_minutes=int(message.text or ""))
    except ValueError:
        await message.answer(DEADLINE_PROMPT)
        return
    await state.update_data(deadline_minutes=data.deadline_minutes)
    await new_project_options(message, state)


COMMIT_COUNT_PROMPT = "Введите целевое число коммитов от 1 до 50. По умолчанию 5."


@router.message(ProjectSetup.target_commit_count)
async def new_project_commit_count(message: Message, state: FSMContext):
    try:
        target = ProjectPatch(target_commit_count=int(message.text or "")).target_commit_count
    except ValueError:
        await message.answer(COMMIT_COUNT_PROMPT)
        return
    await state.update_data(commit_mode="exact_count", target_commit_count=target, auto_push_mode="after_each")
    await new_project_options(message, state)


async def finish_new_project(message, state, session, account):
    try:
        data = await new_project_data(state)
        project = await create_project(session, account.id, data, initiated_from_telegram=True)
    except HTTPException as exc:
        await answer_error(message, exc)
        await new_project_options(message, state)
        return
    draft = await state.get_data()
    import_failed = False
    if draft.get("new_models"):
        try:
            await import_project_models(session, project, draft["new_models"])
        except HTTPException as exc:
            import_failed = True
            await answer_error(message, exc)
    await select_project(message, state, account, project.id)
    if draft.get("manual_model") or import_failed:
        await show_agents(message, project, session)
    await state.set_state(ProjectSetup.spec_buffer)
    await message.answer(f"{escape(workspace_details(project))}\n\n"
                         "Материалы ТЗ — 0 записей. Отправьте текст, изображение, аудио или документ.",
                         parse_mode="HTML", reply_markup=spec_keyboard(project.id))


async def buffer_project(session: AsyncSession, account: User | None, project_id: int | None) -> Project | None:
    if account is None or project_id is None:
        return None
    return await session.scalar(select(Project).where(Project.id == project_id, Project.owner_id == account.id,
                                                        Project.deleted_at.is_(None), Project.status == "draft"))


async def read_attachment(message: Message, bot: Bot) -> tuple[str, str]:
    if message.voice:
        attachment, title, suffix = message.voice, "Голосовое сообщение", ".ogg"
    elif message.audio:
        attachment = message.audio
        title = attachment.file_name or attachment.title or "Аудиозапись"
        suffix = Path(attachment.file_name or "audio.mp3").suffix.lower()
    else:
        attachment = message.document
        title = attachment.file_name or "Документ"
        suffix = Path(title).suffix.lower()
    if suffix not in DOCUMENT_TYPES | AUDIO_TYPES:
        raise ValueError("Поддерживаются .pdf, .docx, .txt, .md, .ogg, .mp3 и .wav.")
    upload_dir = DATA_ROOT / "temp_uploads"
    upload_dir.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=upload_dir) as directory:
        path = Path(directory) / f"upload{suffix}"
        await bot.download(attachment, destination=path)
        if suffix in AUDIO_TYPES:
            return title, await transcriber.transcribe(path)
        return title, await parse_document(path)


async def read_media(message, bot, project_id):
    if message.photo:
        attachment, name = message.photo[-1], "photo.jpg"
    elif message.voice:
        attachment, name = message.voice, "voice.ogg"
    else:
        attachment = message.audio or message.document
        if attachment is None:
            return None
        name = attachment.file_name or "audio.mp3"
        if Path(name).suffix.lower() not in MEDIA_TYPES and message.document:
            return None
    if attachment.file_size and attachment.file_size > MAX_MEDIA_BYTES:
        raise ValueError("Размер медиафайла должен быть до 5 МБ.")
    stream = await bot.download(attachment)
    return make_media(project_id, name, stream.read(MAX_MEDIA_BYTES + 1))


@router.message(ProjectSetup.spec_buffer, F.text | F.voice | F.audio | F.document | F.photo)
async def spec_item(message: Message, bot: Bot, state: FSMContext, session: AsyncSession, account: User | None):
    project = await buffer_project(session, account, (await state.get_data()).get("project_id"))
    if project is None:
        project = await owned_project(session, account, (await state.get_data()).get("project_id"))
        if project is None:
            await leave_project(message, state, account)
            return
        await state.set_state(AgentInteraction.question)
        await agent_chat_question(message, bot, state, session, account)
        return
    if message.text is not None:
        title, content = "Текст", message.text.strip()
    else:
        try:
            media = await read_media(message, bot, project.id)
            if media is not None:
                await store_spec_media(session, project, media)
                await message.answer("Медиафайл добавлен в материалы ТЗ.", reply_markup=spec_keyboard(project.id))
                return
            title, content = await read_attachment(message, bot)
        except ValueError as error:
            await message.answer(str(error))
            return
        except Exception:
            logger.exception("Could not read Telegram attachment for project %s", project.id)
            await message.answer("Не удалось прочитать файл. Попробуйте отправить его ещё раз.")
            return
    if not content:
        await message.answer("В сообщении или файле не найден текст.")
        return
    try:
        async with orchestrator.runtime(project.id).execution_lock:
            await require_draft(session, project)
            count, last_position = (await session.execute(
                select(func.count(SpecItem.id), func.max(SpecItem.position)).where(SpecItem.project_id == project.id)
            )).one()
            session.add(SpecItem(project_id=project.id, title=title[:500], content=content,
                                 position=(last_position or 0) + 1))
            await session.commit()
    except HTTPException as exc:
        await answer_error(message, exc)
        return
    await manager.publish_log(project.id, "Запись добавлена в материалы ТЗ.")
    await message.answer(f"Материалы ТЗ — записей: {count + 1}.", reply_markup=spec_keyboard(project.id))


@router.callback_query(F.data.startswith("build_spec:"))
async def finish_spec(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    project_id = int(callback.data.split(":")[1])
    await callback.answer()
    project = await owned_project(session, account, project_id)
    if project is None:
        return
    if project.status != "draft" or await workspace_missing(project, session):
        await refresh_project_menu(callback, project, session)
        return
    await confirm_plan(callback.message, state, project, session)


@router.callback_query(F.data.startswith("cancel_project:"))
async def cancel_project(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    project_id = int(callback.data.split(":", 1)[1])
    project = await buffer_project(session, account, project_id)
    await callback.answer()
    if project is None:
        await refresh_owned_project_menu(callback, session, account, project_id)
        return
    await confirm_project_deletion(callback.message, project, github_repo_name(project.git_repo_url))


@router.callback_query(F.data.startswith("mobile_result:"))
async def resend_mobile_result(callback: CallbackQuery, session: AsyncSession, account: User | None):
    project = await owned_project(session, account, int(callback.data.split(":")[1]))
    await callback.answer()
    if project is None:
        return
    if project.delivery_mode != "mobile" or project.status not in {"review_pending", "completed"}:
        await refresh_project_menu(callback, project, session)
        return

    async def deliver():
        async with orchestrator.runtime(project.id).execution_lock:
            current, _ = await orchestrator.load(project.id)
            if current and current.status in {"review_pending", "completed"}:
                await orchestrator.deliver_mobile_project(current, chat_id=callback.message.chat.id)

    orchestrator.background_reply(deliver())


@router.message(ProjectSetup.spec_buffer)
async def unsupported_spec_item(message: Message):
    await message.answer("Отправьте текст, голосовое сообщение, аудио или документ.")


@router.callback_query(F.data.startswith("project_action:"))
async def project_action(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    _, project_id, action, *version = callback.data.split(":")
    project = await owned_project(session, account, int(project_id))
    await callback.answer()
    if project is None:
        return
    if action == "approve" and project.status == "awaiting_approval" and (
        not project.plan_digest or version != [approval_token(project)]
    ):
        await callback.message.answer("Кнопка устарела. Проверьте актуальный план и подтвердите его заново.")
        await show_plan(callback.message, project)
        await show_project_menu(callback.message, project, session)
        return
    missing = await workspace_missing(project, session)
    recovery = await team_recovery(project, session)
    if not action_available(project, action, workspace_missing=missing, missing_slots=bool(recovery.slots)):
        await refresh_project_menu(callback, project, session)
        return
    if action == "council":
        await confirm_plan(callback.message, state, project, session)
    elif action in {"rollback", "confirm_completion"}:
        prompt = (ROLLBACK_LABEL + "? Незакоммиченные изменения будут потеряны."
                  if action == "rollback" else "Подтвердить завершение проекта?")
        await confirm_action(callback.message, state, prompt, f"confirm_cycle:{project.id}",
                             action_name=action, expected_status=project.status)
    else:
        run_project_action(callback.message, project, action)


PLAN_TEAM_PROMPT = "Перед составлением плана убедитесь, что добавлены все нужные нейросети."


async def confirm_plan(message, state, project, session):
    if project.status not in {"draft", "planning", "ready_to_plan"}:
        return
    agents = await enabled_agents(session, project.id)
    ready = any(agent.agent_role_type != "image_gen" for agent in agents)
    prompt = escape(translate(PLAN_TEAM_PROMPT))
    if agents:
        prompt += "\n\n" + "\n".join(f"• {escape(agent.name)}" for agent in agents)
    if not ready:
        prompt += "\n\n" + escape(translate("Добавьте хотя бы одну универсальную модель."))
    await confirm_action(
        message, state, prompt, f"confirm_plan:{project.id}",
        label="Подтвердить и составить план", enabled=ready, html=True,
        extra=[("Добавить ИИ", f"hub_project:{project.id}")] if team_can_edit(project) else (),
        expected_status=project.status,
    )


async def confirm_action(message, state, prompt, action, *, label="Подтвердить",
                         enabled=True, html=False, extra=(), **options):
    rows = [[entry] for entry in extra]
    if enabled:
        rows.append([(label, action)])
    rows.append([("Отмена", "dismiss_confirmation")])
    sent = await message.answer(prompt, parse_mode="HTML" if html else None, reply_markup=inline_menu(rows))
    await state.update_data(confirmation={"message_id": sent.message_id, "action": action, "options": options})


async def dismiss_confirmation(callback):
    with suppress(TelegramAPIError):
        await callback.message.edit_reply_markup(reply_markup=None)


async def consume_confirmation(callback, state):
    pending = (await state.get_data()).get("confirmation")
    if pending and pending["message_id"] == callback.message.message_id:
        if callback.data in {pending["action"], "dismiss_confirmation"}:
            await state.update_data(confirmation=None)
            await dismiss_confirmation(callback)
            return pending["options"]
    return None


@router.callback_query(F.data == "dismiss_confirmation")
async def cancel_confirmation(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    if await consume_confirmation(callback, state) is None:
        await dismiss_confirmation(callback)


@router.callback_query(F.data.startswith(("confirm_plan:", "confirm_cycle:")))
async def confirm_project_action(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    key, project_id = callback.data.split(":")
    await callback.answer()
    project = await owned_project(session, account, int(project_id))
    options = await consume_confirmation(callback, state)
    if project is None:
        return
    if key == "confirm_plan":
        action = "build_spec" if project.status == "draft" else "council"
    else:
        action = (options or {}).get("action_name")
    missing = await workspace_missing(project, session)
    available = not missing if action == "build_spec" else action_available(project, action, workspace_missing=missing)
    if options is None or project.status != options.get("expected_status") or not available:
        await refresh_project_menu(callback, project, session)
        return
    if action == "build_spec":
        await select_project(callback.message, state, account, project.id)
        await state.set_state(AgentInteraction.question)
    run_project_action(callback.message, project, action)


@router.callback_query(F.data.startswith("review_continue:"))
async def review_continue(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    project = await owned_project(session, account, int(callback.data.split(":")[1]))
    await callback.answer()
    if project is None:
        return
    if project.status != "review_pending":
        await refresh_project_menu(callback, project, session)
        return
    await open_project_chat(callback.message, state, account, project, session)


TEAM_CHAT_BUSY_REPLY = "Агенты сейчас выполняют текущий этап. Дождитесь завершения или нажмите «Пауза», чтобы внести правки"


def run_project_action(message, project, action):
    operation_id = telegram_operation.get()
    expected_revision = project.revision
    expected_status = project.status
    version = ({"plan_digest": project.plan_digest, "agents_revision": project.agents_revision}
               if action == "approve" else {})

    async def perform():
        async with async_session_factory() as session:
            row = await session.get(Project, project.id)
            if row is None or row.deleted_at is not None:
                raise ValueError("Проект не найден.")
            if row.status != expected_status or row.revision != expected_revision:
                raise ValueError("Проект изменился. Обновите меню.")
            if action == "build_spec":
                result = await build_project_spec(
                    row, ProjectAction(action="build_spec", start_planning=True), session,
                    initiated_from_telegram=True,
                )
                return result["status"]
            if action in WORKSPACE_ACTIONS or (action == "pause" and row.status == "council"):
                await ensure_project_workspace(row, session)
            if row.status != expected_status or row.revision != expected_revision:
                raise ValueError("Проект изменился. Обновите меню.")
        if action == "rollback":
            if expected_status in {"running", "finalizing"}:
                await orchestrator.action(project.id, "pause", initiated_from_telegram=True)
            result = await orchestrator.rollback_commit(project.id)
            return result["status"]
        return await orchestrator.action(project.id, action, initiated_from_telegram=True, **version)

    async def save_result(result):
        if operation_id:
            async with async_session_factory() as session:
                await session.execute(update(TelegramProjectAction).where(
                    TelegramProjectAction.operation_id == operation_id,
                ).values(result=result))
                await session.commit()

    async def reply():
        if operation_id:
            async with async_session_factory() as session:
                session.add(TelegramProjectAction(
                    operation_id=operation_id, project_id=project.id, revision=expected_revision,
                    action=action, result="started",
                ))
                try:
                    await session.commit()
                except IntegrityError:
                    await session.rollback()
                    if await session.get(TelegramProjectAction, operation_id):
                        return
                    raise
        try:
            if action in {"build_spec", "council"}:
                async with typing_action(message.bot, message.chat.id):
                    status = await perform()
                    if status == "council":
                        task = orchestrator.runtime(project.id).council
                        if task is not None:
                            await asyncio.gather(asyncio.shield(task), return_exceptions=True)
            else:
                status = await perform()
        except HTTPException as exc:
            await save_result("failed")
            await answer_error(message, exc)
        except (OSError, ValueError, RuntimeError) as exc:
            await save_result("failed")
            await answer_formatted(message, str(exc), project.id)
        else:
            await save_result(status)
            if action == "rollback":
                await message.answer("Откат выполнен.")
        async with async_session_factory() as session:
            latest = await session.get(Project, project.id)
            if latest and latest.deleted_at is None:
                if action in {"approve", "resume"} and latest.status == "awaiting_approval":
                    await show_plan(message, latest)
                await show_project_menu(message, latest, session)

    orchestrator.background_reply(reply())


MODEL_API_LABELS = {
    "api": "OpenAI API",
    "anthropic_api": "Anthropic API",
    "gemini_api": "Gemini API",
}
MODEL_CLI_COMMANDS = {
    "codex": ("Codex CLI", "codex exec --json --sandbox workspace-write -"),
    "claude": ("Claude CLI", "claude -p"),
    "opencode": ("OpenCode CLI", "opencode run"),
    "qwen": ("Qwen CLI", "qwen"),
}
MODEL_CONNECTION_LABELS = {
    **MODEL_API_LABELS,
    **{provider: label for provider, (label, _) in MODEL_CLI_COMMANDS.items()},
}


@router.callback_query(F.data.startswith("agent_add:"))
async def configure_agent(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    _, project_id, provider = callback.data.split(":")
    project = await owned_project(session, account, int(project_id))
    await callback.answer()
    if project is None or provider not in {*MODEL_CONNECTION_LABELS, "cli"}:
        return
    if not team_can_edit(project):
        await refresh_project_menu(callback, project, session)
        return
    await select_project(callback.message, state, account, project.id)
    await state.set_data({"project_id": project.id, "provider": provider})
    await state.set_state(AgentInteraction.role)
    await callback.message.answer("Выберите специализацию модели.", reply_markup=role_keyboard(
        "agent_role", allow_images=provider in MODEL_API_LABELS,
    ))


ROLE_LABELS = {
    "conversational": "Универсальная LLM (Код / Чат)",
    "image_gen": "Генератор изображений",
}


def role_keyboard(prefix, allow_images=True):
    return inline_menu([
        [(label, f"{prefix}:{role}")]
        for role, label in ROLE_LABELS.items() if allow_images or role != "image_gen"
    ] + [[("Отмена", "cancel")]])


@router.callback_query(AgentInteraction.role, F.data.startswith("agent_role:"))
async def choose_agent_role(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    await callback.answer()
    project = await owned_project(session, account, (await state.get_data()).get("project_id"))
    if project is None:
        return
    if not team_can_edit(project):
        await state.set_state(None)
        await refresh_project_menu(callback, project, session)
        return
    role = callback.data.split(":")[1]
    provider = (await state.get_data())["provider"]
    if role not in ROLE_LABELS or (role == "image_gen" and provider not in MODEL_API_LABELS):
        return
    await state.update_data(agent_role_type=role)
    await state.set_state(AgentInteraction.configure)
    examples = {
        "cli": '{"name":"Codex","model":"codex","settings":{"command":"codex exec --json --sandbox workspace-write -","question_command":"codex exec --json --skip-git-repo-check --sandbox read-only -"}}',
        "api": '{"name":"Ollama","model":"qwen3","settings":{"base_url":"http://localhost:11434/v1"}}',
    }
    example = examples.get(provider, "") if role == "conversational" else (
        '{"name":"Изображения","model":"gpt-image-1","settings":'
        '{"base_url":"https://api.openai.com/v1","api_key":"..."}}'
    )
    if provider in NATIVE_PROVIDERS:
        base_url, model, _ = NATIVE_PROVIDERS[provider]
        example = json.dumps({"name": MODEL_API_LABELS[provider], "model": model,
                              "settings": {"base_url": base_url, "api_key": "..."}})
    if provider in MODEL_CLI_COMMANDS:
        label, command = MODEL_CLI_COMMANDS[provider]
        question = CLI_QUESTION_DEFAULTS[provider] + (" -" if provider == "codex" else "")
        example = json.dumps({"name": label, "model": provider,
                              "settings": {"command": command, "question_command": question}})
    await callback.message.answer(f"Отправьте конфигурацию агента в JSON.\n<pre>{escape(example)}</pre>",
                                  parse_mode="HTML", reply_markup=cancel_keyboard())


@router.message(AgentInteraction.configure, F.text)
async def save_agent_config(message: Message, state: FSMContext, session: AsyncSession, account: User | None):
    data = await state.get_data()
    project = await owned_project(session, account, data["project_id"])
    if project is None:
        await state.clear()
        return
    if not team_can_edit(project):
        await state.set_state(None)
        await show_project_menu(message, project, session)
        return
    try:
        values = json.loads(message.text)
        if not isinstance(values, dict):
            raise ValueError("Ожидается объект JSON.")
        values["provider"] = data["provider"]
        values["agent_role_type"] = data["agent_role_type"]
        agent = AgentCreate.model_validate(values)
        await persist_new_agent(AgentConfig(project_id=project.id, **agent.model_dump()), project, session)
    except HTTPException as exc:
        await message.answer(str(exc.detail)[:3900])
        return
    except ValueError:
        await message.answer("Проверьте JSON, модель и уникальность имени агента.")
        return
    await state.set_data({"project_id": project.id})
    await state.set_state(ProjectSetup.spec_buffer if project.status == "draft" else None)
    await message.answer("Агент добавлен.")
    await show_project_menu(message, project, session)
    if project.team_editable and project.status != "draft":
        await confirm_plan(message, state, project, session)


async def enabled_agents(session, project_id):
    return list(await session.scalars(select(AgentConfig).where(
        AgentConfig.project_id == project_id, AgentConfig.enabled.is_(True)
    ).order_by(AgentConfig.id)))


@router.callback_query(F.data.startswith("team_chat:"))
async def open_team_chat(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    await callback.answer()
    project = await owned_project(session, account, int(callback.data.split(":")[1]))
    if project is None:
        return
    if project.status == "draft":
        await refresh_project_menu(callback, project, session)
        return
    await open_project_chat(callback.message, state, account, project, session)


async def open_project_chat(message, state, account, project, session):
    await select_project(message, state, account, project.id)
    if project.status == "draft":
        await state.set_state(ProjectSetup.spec_buffer)
        await message.answer("Отправьте материалы ТЗ.", reply_markup=spec_keyboard(project.id))
        return
    await state.set_state(AgentInteraction.question)
    await show_team_chat(message, project, session)


@router.message(AgentInteraction.question, F.text | F.voice | F.audio | F.photo | F.document)
async def agent_chat_question(message: Message, bot: Bot, state: FSMContext,
                              session: AsyncSession, account: User | None):
    data = await state.get_data()
    project = await owned_project(session, account, data["project_id"])
    if project is None:
        await state.clear()
        return
    if project.status == "draft":
        await state.set_state(ProjectSetup.spec_buffer)
        await spec_item(message, bot, state, session, account)
        return
    try:
        require_team_chat_available(project.status)
        question = (message.text or message.caption or "").strip()
        media = await read_media(message, bot, project.id)
        if message.document and media is None:
            if message.document.file_size and message.document.file_size > MAX_MEDIA_BYTES:
                raise ValueError("Размер документа должен быть до 5 МБ.")
            title, content = await read_attachment(message, bot)
            question = f"{question or 'Проанализируй вложение.'}\n\n{title}\n{content}"
        if media is not None:
            question = f"{question or 'Проанализируй вложение.'}\n\nФайл: {media.filename}"
        if not question:
            await message.answer("В сообщении нет вопроса.")
            return
        if len(question) > 32000:
            raise ValueError("Текст вместе с содержимым документа должен содержать до 32000 символов.")
    except (OSError, ValueError) as exc:
        await answer_formatted(message, str(exc), project.id)
        return
    except Exception:
        logger.exception("Could not download Telegram media for project %s", project.id)
        await message.answer("Не удалось загрузить медиафайл.")
        return

    key = project_chat_key(message, project.id)
    remember_chat_messages(key, [message])

    async def reply():
        try:
            async with typing_action(bot, message.chat.id):
                responses = await orchestrator.chat(
                    project.id, question, media=media, initiated_from_telegram=True, telegram_reply=True,
                )
            for response in responses:
                await send_agent_chat_reply(message, project.owner_id, key, response)
            if any(response.get("project_status") for response in responses):
                async with async_session_factory() as fresh_session:
                    latest = await fresh_session.get(Project, project.id)
                    if latest and latest.deleted_at is None:
                        await show_project_menu(message, latest, fresh_session)
        except (OSError, ValueError, RuntimeError) as exc:
            await answer_formatted(message, str(exc), project.id)

    orchestrator.background_reply(reply())


@router.callback_query(F.data.startswith("permit:"))
async def permit_command(callback: CallbackQuery, session: AsyncSession, account: User | None):
    _, key, decision = callback.data.split(":")
    request = orchestrator.approvals.get(key)
    project = await owned_project(session, account, request.event["project_id"]) if request is not None else None
    if project is None:
        await callback.answer("Запрос закрыт.", show_alert=True)
        return
    try:
        orchestrator.decide(project, key, decision == "1")
    except ValueError as exc:
        await callback.answer(str(exc), show_alert=True)
    else:
        await callback.answer("Решение принято.")


async def answer_formatted(message, content, project_id=None):
    if content == TEAM_CHAT_WORKING:
        sent = await message.answer(TEAM_CHAT_BUSY_REPLY, reply_markup=pause_keyboard(project_id) if project_id else None)
        return [sent]
    return [await message.answer(part, parse_mode="HTML") for part in telegram_html(content)]


telegram_chat_messages = {}


def project_chat_key(message, project_id, channel="team_chat", agent_id=None):
    return message.bot.id, message.chat.id, project_id, channel, agent_id


def remember_chat_messages(key, messages):
    history = telegram_chat_messages.setdefault(key, deque(maxlen=500))
    history.extend((item.date.timestamp(), item.message_id) for item in messages)


def take_chat_messages(key):
    cutoff = time() - 47 * 60 * 60
    return [message_id for date, message_id in telegram_chat_messages.pop(key, ()) if date >= cutoff]


async def send_agent_chat_reply(message, owner_id, key, response):
    content, files = await asyncio.to_thread(
        chat_files.extract_files, response["message"] or response["status"], owner_id,
    )
    sent = await answer_formatted(message, content) if content else []
    sent.extend(await answer_chat_files(message, owner_id, files))
    remember_chat_messages(key, sent)


async def show_chat_history(message, project, session):
    query = select(AgentMessage).where(
        AgentMessage.project_id == project.id, AgentMessage.channel == "team_chat",
        AgentMessage.is_ui_cleared.is_(False), history_visible(project, AgentMessage),
    )
    rows = list(await session.scalars(query.order_by(AgentMessage.id.desc()).limit(10)))
    if not rows:
        await message.answer("В чате пока нет сообщений.")
    key = project_chat_key(message, project.id)
    for row in reversed(rows):
        content, files = row.content, []
        if row.sender_name != "User" and content and "<<<FILE:" in content:
            content, files = await asyncio.to_thread(chat_files.extract_files, content, project.owner_id)
        for part in telegram_html(content or ("—" if not files else "")):
            header = escape(f"{row.sender_name} → {row.target_name}"[:200])
            sent = await message.answer(f"<b>{header}</b>\n{part}", parse_mode="HTML")
            remember_chat_messages(key, [sent])
        if files:
            remember_chat_messages(key, await answer_chat_files(message, project.owner_id, files))
        if row.media_id is not None:
            sent = await send_generated_image(message, session, project.id, row.media_id)
            if sent:
                remember_chat_messages(key, [sent])


async def show_team_chat(message, project, session):
    await show_chat_history(message, project, session)
    prompt = "Отправьте сообщение в общий чат. Используйте @имя, чтобы обратиться к агенту."
    if project.status in {"paused", "blocked", "interrupted", "error"}:
        prompt += "\nМожно задать вопрос, продолжить работу, дать новую задачу или завершить разработку."
    elif project.status in {"review_pending", "completed"}:
        prompt += "\n" + REVISION_HINT
    await message.answer(prompt, reply_markup=inline_menu([
        [("Очистить чат", f"clear_chat:{project.id}:team_chat")],
        [("К проекту", f"project:{project.id}")],
    ]))


async def show_plan(message, project):
    text = approval_text(project) if project.plan_digest else project.plan_content or translate("План пуст.")
    for part in telegram_html(text):
        await message.answer(part, parse_mode="HTML")


COMMIT_SETTINGS = {"commit_mode", "target_commit_count", "auto_push_mode"}


SETTING_OPTIONS = {
    "autonomy_mode": {"autonomous": "Автономный", "consultative": "С вопросами", "step_by_step": "Пошаговый"},
    "failover_mode": {"auto": "Авто", "manual": "С подтверждением"},
    "verbosity_level": {"concise": "Кратко", "balanced": "Сбалансированно", "detailed": "Подробно"},
    "commit_mode": {"sequential": "Последовательные коммиты", "single_preset": "Одним коммитом в конце",
                    "exact_count": "Заданное количество коммитов"},
    "auto_push_mode": {"after_each": "После каждого коммита", "manual_finish": "Вручную по завершении"},
}


async def show_settings(message, project):
    prefix = f"settings:{project.id}:"
    rows = [
        [("Изменить название", prefix + "name")],
        [(f"Дедлайн · {project.deadline_minutes} мин.", prefix + "deadline")],
        *setting_rows(project, prefix, commit_options=project.team_editable),
        [("Аккаунт", "profile")],
    ]
    await message.answer(f"<b>Настройки проекта</b> · {escape(project.name)}",
                         parse_mode="HTML", reply_markup=inline_menu(rows))


@router.callback_query(F.data.startswith("settings:"))
async def change_setting(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    _, project_id, field, *values = callback.data.split(":")
    project = await owned_project(session, account, int(project_id))
    await callback.answer()
    prompts = {"name": "Введите название проекта.", "deadline": DEADLINE_PROMPT,
               "target_commit_count": COMMIT_COUNT_PROMPT}
    if project is None or field not in prompts.keys() | SETTING_OPTIONS.keys():
        return
    message = callback.message
    if field in COMMIT_SETTINGS and not project.team_editable:
        await refresh_project_menu(callback, project, session)
        return
    await select_project(message, state, account, project.id)
    if field in prompts:
        await state.set_state(getattr(ProjectSettings, field))
        await message.answer(prompts[field], reply_markup=cancel_keyboard())
        return
    if len(values) == 1 and values[0] in SETTING_OPTIONS[field]:
        try:
            await update_project(ProjectPatch.model_validate({field: values[0]}), project, session, account)
        except HTTPException as exc:
            await answer_error(message, exc)
            return
    await show_settings(message, project)


@router.message(StateFilter(
    ProjectSettings.name, ProjectSettings.deadline, ProjectSettings.target_commit_count,
))
async def save_project_setting(message: Message, state: FSMContext, session: AsyncSession, account: User | None):
    project = await owned_project(session, account, (await state.get_data()).get("project_id"))
    if project is None:
        await leave_project(message, state, account)
        return
    state_name = await state.get_state()
    fields = {
        ProjectSettings.name.state: ("name", "Введите название проекта длиной до 255 символов."),
        ProjectSettings.deadline.state: ("deadline_minutes", DEADLINE_PROMPT),
        ProjectSettings.target_commit_count.state: ("target_commit_count", COMMIT_COUNT_PROMPT),
    }
    field, prompt = fields[state_name]
    value = (message.text or "").strip()
    try:
        updates = {field: value if field == "name" else int(value)}
        if field == "target_commit_count":
            updates["commit_mode"] = "exact_count"
        data = ProjectPatch.model_validate(updates)
        await update_project(data, project, session, account)
    except ValueError:
        await message.answer(prompt)
        return
    except HTTPException as exc:
        await answer_error(message, exc)
        return
    await state.set_state(None)
    await show_settings(message, project)


async def answer_error(message, exc):
    await message.answer(escape(str(exc.detail)[:3800]), parse_mode="HTML")


async def send_generated_image(message, session, project_id, media_id):
    media = await session.get(ProjectMedia, media_id)
    if media and media.project_id == project_id and media.mime_type.startswith("image/"):
        return await message.answer_photo(BufferedInputFile(media.data, Path(media.filename).name))


@router.callback_query(F.data.startswith("project_panel:"))
async def open_project_panel(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    await callback.answer()
    _, project_id, panel, *args = callback.data.split(":")
    project = await owned_project(session, account, int(project_id))
    if project is None:
        return
    message = callback.message
    if panel == "auto_commit" and len(args) == 1 and args[0] in {"0", "1"}:
        try:
            await update_project(ProjectPatch(auto_commit=args[0] == "1"), project, session, account)
        except HTTPException as exc:
            await answer_error(message, exc)
            return
        await refresh_project_menu(callback, project, session)
    elif panel == "plan" and project.status != "draft" and project.plan_content:
        await show_plan(message, project)
    elif panel == "stats":
        stats = await project_stats(project, session)
        lines = [f"Всего токенов: {stats['total_tokens']}"]
        lines.extend(f"{agent['name']} · {agent['tokens']} токенов · {agent['contribution_percent']:g}% вклада"
                     for agent in stats["agents"])
        for line in lines:
            await message.answer(line, parse_mode=None)
    elif panel == "settings":
        await show_settings(message, project)
    elif panel == "preflight":
        result = await project_preflight(project, session)
        lines = ["Окружение готово." if result["ready"] else "Окружение требует внимания."]
        lines.extend(f"{tool['tool']} · {tool['status']}" for tool in result["tools"])
        if result["missing_slots"]:
            lines.append("Незаполненные слоты: " + ", ".join(map(str, result["missing_slots"])))
        await message.answer("\n".join(lines))
        await refresh_project_menu(callback, project, session)
    elif panel == "workspace":
        missing = await workspace_missing(project, session)
        await message.answer("Папка проекта не найдена." if missing else workspace_details(project), parse_mode=None)
        await refresh_project_menu(callback, project, session)
    elif panel == "bind" and await workspace_missing(project, session):
        await select_project(message, state, account, project.id)
        await state.set_state(ProjectSettings.workspace)
        await message.answer("Введите полный путь к папке проекта на машине, где работает backend Loomis.",
                             reply_markup=cancel_keyboard())
    elif panel == "commits" and not await workspace_missing(project, session):
        await show_commits(message, project, session, page=int(args[0]) if args else 0)
    elif panel == "push" and can_push(project) and not await workspace_missing(project, session):
        await send_push(message, project, session)
    else:
        await refresh_project_menu(callback, project, session)


@router.message(ProjectSettings.workspace, F.text)
async def save_workspace_path(message: Message, state: FSMContext, session: AsyncSession, account: User | None):
    project = await owned_project(session, account, (await state.get_data()).get("project_id"))
    if project is None:
        await state.clear()
        return
    try:
        if await workspace_missing(project, session):
            await bind_workspace_path(WorkspaceSelection(path=message.text), project, session)
    except ValidationError:
        await message.answer("Введите полный путь к папке проекта.")
        return
    except HTTPException as exc:
        await answer_error(message, exc)
        return
    await state.set_state(None)
    await message.answer("Папка проекта проверена.", reply_markup=project_reply_keyboard())
    await show_project_menu(message, project, session)


async def show_commits(message, project, session, *, page=0):
    try:
        commits = await project_commits(project, session)
    except HTTPException as exc:
        await answer_error(message, exc)
        return
    if not commits:
        await message.answer("Коммитов пока нет.")
        return
    size = 10
    page = max(0, min(page, (len(commits) - 1) // size))
    start = page * size
    for index, commit in enumerate(commits[start:start + size], start=start):
        short = commit["short_hash"]
        commit_ref = commit["hash"][:32]
        title = commit["message"].split("\n", 1)[0][:1000]
        stamp = commit["created_at"].astimezone().strftime("%d.%m.%Y %H:%M %Z")
        markup = None
        if index and project.status not in TEAM_CHAT_WORKING_STATUSES:
            markup = inline_menu([[(f"Откатиться до {short}", f"git_back:{project.id}:{commit_ref}")]])
        await message.answer(
            f"<code>{escape(short)}</code> · {escape(title)}\n{escape(commit['author'][:200])} · {escape(stamp)}",
            parse_mode="HTML", reply_markup=markup,
        )

    pages = []
    if page:
        pages.append(("Назад", f"project_panel:{project.id}:commits:{page - 1}"))
    if start + size < len(commits):
        pages.append(("Далее", f"project_panel:{project.id}:commits:{page + 1}"))
    if pages:
        await message.answer("История коммитов", reply_markup=inline_menu([pages]))


@router.callback_query(F.data.startswith(("git_back:", "git_yes:")))
async def git_rollback(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    await callback.answer()
    action, project_id, commit_hash = callback.data.split(":")
    project = await owned_project(session, account, int(project_id))
    if project is None or not re.fullmatch(r"[0-9a-f]{7,32}", commit_hash):
        return
    message = callback.message
    if project.status in TEAM_CHAT_WORKING_STATUSES or await workspace_missing(project, session):
        await refresh_project_menu(callback, project, session)
        return
    if action == "git_back":
        await confirm_action(message, state,
                             f"Откатить файлы и контекст агентов до {commit_hash}? Незакоммиченные изменения будут потеряны.",
                             f"git_yes:{project.id}:{commit_hash}", expected_status=project.status)
        return
    options = await consume_confirmation(callback, state)
    if not options or options["expected_status"] != project.status:
        await refresh_project_menu(callback, project, session)
        return
    try:
        result = await rollback_commit(project, commit_hash, session)
    except HTTPException as exc:
        await answer_error(message, exc)
        return
    context = "Контекст агентов восстановлен." if result["context_restored"] else (
        "История восстановлена по дате коммита. Снимок состояния агентов отсутствует."
    )
    await message.answer(f"Выполнен откат до <code>{commit_hash}</code>. {translate(context)}", parse_mode="HTML")
    await session.refresh(project)
    await show_project_menu(message, project, session)


async def send_push(message, project, session):
    try:
        await push_project(project, session)
    except HTTPException as exc:
        await answer_error(message, exc)
        return
    await message.answer("Изменения отправлены в GitHub.")


CLEAR_CHAT_PROMPT = "Очистить сообщения в чате? Память и контекст сохранятся."


@router.callback_query(F.data.startswith("clear_chat:"))
async def request_clear_chat(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    _, project_id, scope = callback.data.split(":", 2)
    project = await owned_project(session, account, int(project_id))
    await callback.answer()
    if project is None:
        return
    if scope != "team_chat" or project.status == "draft":
        await refresh_project_menu(callback, project, session)
        return
    await confirm_action(callback.message, state, CLEAR_CHAT_PROMPT, f"clear_ok:{project.id}:{scope}")


@router.callback_query(F.data.startswith("clear_ok:"))
async def clear_chat(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    _, project_id, scope = callback.data.split(":", 2)
    project = await owned_project(session, account, int(project_id))
    await callback.answer()
    if project is None:
        return
    if scope != "team_chat" or project.status == "draft":
        await refresh_project_menu(callback, project, session)
        return
    if await consume_confirmation(callback, state) is None:
        return
    try:
        await clear_view(project, ClearView(channel="team_chat"), session)
    except HTTPException as exc:
        await answer_error(callback.message, exc)
        return
    ids = take_chat_messages(project_chat_key(callback.message, project.id))
    await delete_chat_messages(callback.message, ids)
    await callback.message.answer("История чата очищена.")


async def model_ratings(session, keys):
    rows = await session.execute(select(ModelLeaderboard.model_key, ModelLeaderboard.reliability_score).where(
        ModelLeaderboard.model_key.in_(set(keys))
    ))
    return dict(rows.all())


def model_badges(role, score):
    image = " · [IMG]" if role == "image_gen" else ""
    return f"{image} · {score:.0f}%" if score is not None else f"{image} · —"


async def show_agents(message, project, session):
    agents = list(await session.scalars(select(AgentConfig).where(
        AgentConfig.project_id == project.id
    ).order_by(AgentConfig.id)))
    keys = {agent.id: model_key(agent.provider, agent.model, agent.settings) for agent in agents}
    ratings = await model_ratings(session, keys.values())
    recovery = await team_recovery(project, session)
    rows = [] if not team_can_edit(project) else [
        [("Из моделей", f"project_models:{project.id}:models"),
         ("Из пресетов", f"project_models:{project.id}:groups")],
        [("Добавить вручную", f"project_models:{project.id}:manual")],
    ]
    retry_allowed = project.status in RESUMABLE_STATUSES and (
        project.failover_mode != "auto" or all(not agent.enabled or agent.traffic_state == "error" for agent in agents)
    )
    for agent in agents:
        prefix = f"agent_manage:{project.id}:{agent.id}:"
        status = status_label(agent.traffic_state if agent.enabled else "disabled")
        score = ratings.get(keys[agent.id])
        badges = model_badges(agent.agent_role_type, score)
        actions = [
            [("Выключить" if agent.enabled else "Включить", prefix + ("off" if agent.enabled else "on")),
             ("Проверить", prefix + "test")],
            [("Удалить", prefix + "confirm")],
        ]
        if not team_can_edit(project):
            actions = []
        if retry_allowed and agent.enabled and agent.traffic_state == "error":
            actions.append([("Перезапустить (с сохранением контекста)", prefix + "retry")])
        await message.answer(
            f"<b>{escape(agent.name)}</b> · {escape(agent.model)}{badges} · {escape(status)}",
            parse_mode="HTML", reply_markup=inline_menu(actions) if actions else None,
        )
    if recovery.locked:
        for slot in recovery.slots:
            category = ROLE_LABELS["image_gen" if slot.category == "image" else "conversational"]
            tools = " (нужны инструменты)" if slot.requires_tools else ""
            rows.append([(f"Слот {slot.slot}: {category}{tools}", f"team_slot:{project.id}:{slot.slot}")])
    await message.answer("Агенты проекта", reply_markup=inline_menu(rows) if rows else None)


@router.callback_query(F.data.startswith("recover_team:"))
async def recover_team(callback: CallbackQuery, session: AsyncSession, account: User | None):
    await callback.answer()
    project = await owned_project(session, account, int(callback.data.split(":")[1]))
    if project is None:
        return
    recovery = await team_recovery(project, session)
    if recovery.slots:
        await show_agents(callback.message, project, session)
    else:
        await refresh_project_menu(callback, project, session)


@router.callback_query(F.data.startswith("team_slot:"))
async def pick_team_slot_model(callback: CallbackQuery, session: AsyncSession, account: User | None):
    _, project_id, slot_number = callback.data.split(":")
    project = await owned_project(session, account, int(project_id))
    await callback.answer()
    if project is None:
        return
    recovery = await team_recovery(project, session)
    slot = next((item for item in recovery.slots if item.slot == int(slot_number)), None)
    if slot is None:
        await refresh_project_menu(callback, project, session)
        return
    if not slot.models:
        await callback.message.answer("В Model Hub нет совместимых моделей.")
        return
    for start in range(0, len(slot.models), 20):
        rows = [[(model.name, f"hub_import:{project.id}:{model.id}:{slot.slot}")]
                for model in slot.models[start:start + 20]]
        await callback.message.answer(f"Выберите модель для слота {slot.slot}.", reply_markup=inline_menu(rows))


@router.callback_query(F.data.startswith("agent_manage:"))
async def manage_agent(callback: CallbackQuery, session: AsyncSession, account: User | None):
    _, project_id, agent_id, action = callback.data.split(":")
    project = await owned_project(session, account, int(project_id))
    agent = await session.get(AgentConfig, int(agent_id)) if project is not None else None
    if agent is None or agent.project_id != project.id:
        await callback.answer("Агент недоступен.", show_alert=True)
        return
    await callback.answer()
    message = callback.message
    if (action in {"confirm", "delete", "on", "off", "test"} and not team_can_edit(project)
            or action == "retry" and (project.status not in RESUMABLE_STATUSES or not agent.enabled)):
        await refresh_project_menu(callback, project, session)
        return
    if action == "confirm":
        await message.answer(f"Удалить агента <b>{escape(agent.name)}</b>?", parse_mode="HTML", reply_markup=inline_menu([
            [("Подтвердить удаление", f"agent_manage:{project.id}:{agent.id}:delete")]
        ]))
        return
    try:
        if action == "retry":
            await retry_agent(project, agent)
            await message.answer("Запрос на возобновление работы принят.")
        elif action in {"on", "off"}:
            await edit_agent(AgentPatch(enabled=action == "on"), project, agent, session)
        elif action == "test":
            await test_agent(ExistingAgentTest(agent_id=agent.id), project, session)
        elif action == "delete":
            await delete_agent(project, agent, session)
        else:
            return
    except HTTPException as exc:
        await answer_formatted(message, str(exc.detail)[:3900])
        return
    await show_agents(message, project, session)


async def show_hub(message, session, account, project=None):
    if project is not None and not team_can_edit(project):
        await show_project_menu(message, project, session)
        return
    presets = await list_presets(session, account)
    keys = {preset.id: PresetView.model_validate(preset).model_key for preset in presets}
    ratings = await model_ratings(session, keys.values())
    for preset in presets:
        badges = model_badges(preset.agent_role_type, ratings.get(keys[preset.id]))
        if project is None:
            rows = [
                [("Чат", f"hub_chat:{preset.id}")],
                [("Добавить в проект", f"hub_choose:{preset.id}"), ("Удалить", f"hub_delete:{preset.id}")],
            ]
        else:
            rows = [[("Добавить в текущий проект", f"hub_import:{project.id}:{preset.id}")]]
        await message.answer(
            f"<b>{escape(preset.name)}</b> · {escape(preset.adapter_type)} · "
            f"{escape(preset.config_json['model'])}{badges}\nПотрачено токенов: {preset.total_tokens_used}",
            parse_mode="HTML", reply_markup=inline_menu(rows),
        )
    if project is not None:
        await message.answer("Модели" if presets else "Моделей пока нет.", reply_markup=inline_menu([
            [("Добавить модель", f"hub_new:{project.id}")],
        ]))
    elif not presets:
        await message.answer("Моделей пока нет.")


HUB_CHAT_CLEAR = "Очистить чат"
HUB_CHAT_RESET = "Сбросить сессию"
HUB_CHAT_BACK = "К списку моделей"
HUB_CHAT_TOKEN_WARNING = 8_000
HUB_CHAT_PROMPT = "Запрос объёмный (~{} токенов) и может потратить заметную часть баланса. Отправить?"


@router.callback_query(F.data.regexp(r"^hub_chat:[0-9]+$"))
async def open_hub_chat(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    await callback.answer()
    if account is None:
        return
    preset_id = int(callback.data.split(":")[1])
    preset = await session.scalar(select(UserModelPreset).where(
        UserModelPreset.id == preset_id, UserModelPreset.owner_id == account.id,
    ))
    if preset is None:
        await callback.message.answer("Пресет не найден.")
        return
    orchestrator.telegram_projects.pop(account.id, None)
    await state.set_data({"preset_id": preset_id})
    await state.set_state(HubInteraction.chat)
    await callback.message.answer(
        "Чат модели «{}»\nОтправьте сообщение, фото, файл или аудио.".format(escape(replace_emoji(preset.name, ""))),
        parse_mode="HTML", reply_markup=reply_keyboard([[HUB_CHAT_CLEAR, HUB_CHAT_BACK], [HUB_CHAT_RESET]]),
    )


async def leave_hub_chat(message, state, account):
    await leave_project(message, state, account)
    await show_library_menu(message, state, ModelLibrary.models)


@router.callback_query(F.data == "groups")
async def show_groups_tab(callback: CallbackQuery, state: FSMContext, account: User | None):
    await callback.answer()
    if account is not None:
        await leave_project(callback.message, state, account)
        await show_library_menu(callback.message, state, ModelLibrary.presets)


async def show_model_groups(message, session, account):
    groups = await list_model_groups(session, account)
    for group in groups:
        members = ", ".join(model.name for model in group.models) or translate("Моделей пока нет.")
        await message.answer(
            f"<b>{escape(group.name)}</b>\n{escape(members[:3500])}", parse_mode="HTML",
            reply_markup=inline_menu([
                [("Редактировать", f"group_edit:{group.id}"), ("Удалить", f"group_delete:{group.id}")],
            ]),
        )
    if not groups:
        await message.answer("Пресетов пока нет.")


@router.callback_query(F.data.startswith("group_edit:"))
async def start_group_edit(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    await callback.answer()
    if account is None:
        return
    group_id = int(callback.data.split(":")[1])
    group = next((row for row in await list_model_groups(session, account) if row.id == group_id), None)
    if group_id and group is None:
        await callback.message.answer("Пресет не найден.")
        return
    await leave_project(callback.message, state, account)
    await start_group_form(callback.message, state, group)


async def start_group_form(message, state, group=None):
    await state.set_data({
        "group_id": group.id if group else 0,
        "group_name": group.name if group else None,
        "group_members": [model.id for model in group.models] if group else [],
    })
    await state.set_state(ModelGroupSetup.name)
    keyboard = inline_menu([[("Оставить название", "group_keep_name")], [("Отмена", "cancel")]]) if group else cancel_keyboard()
    await message.answer("Введите название пресета (до 100 символов).", reply_markup=keyboard)


@router.message(ModelGroupSetup.name, F.text)
async def group_name(message: Message, state: FSMContext, session: AsyncSession, account: User | None):
    name = message.text.strip()
    if account is None:
        return
    if not 1 <= len(name) <= 100:
        await message.answer("Введите название пресета (до 100 символов).")
        return
    await state.update_data(group_name=name)
    await start_model_picker(message, state, session, account, "models", "edit")


@router.callback_query(ModelGroupSetup.name, F.data == "group_keep_name")
async def keep_group_name(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    await callback.answer()
    if account is not None and (await state.get_data()).get("group_name"):
        await start_model_picker(callback.message, state, session, account, "models", "edit")


@router.callback_query(F.data.regexp(r"^group_(delete|remove):[0-9]+$"))
async def remove_model_group(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    await callback.answer()
    if account is None:
        return
    action, group_id = callback.data.split(":")
    if action == "group_delete":
        await confirm_action(callback.message, state, "Удалить пресет?", f"group_remove:{group_id}")
        return
    if await consume_confirmation(callback, state) is None:
        return
    try:
        await delete_model_group(int(group_id), session, account)
    except HTTPException as exc:
        await answer_error(callback.message, exc)
        return
    await callback.message.answer("Пресет удалён.")


@router.callback_query(F.data.startswith("project_models:"))
async def pick_project_models(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    _, project_id, mode = callback.data.split(":")
    project = await owned_project(session, account, int(project_id))
    await callback.answer()
    if project is None:
        return
    if not team_can_edit(project):
        await refresh_project_menu(callback, project, session)
        return
    await select_project(callback.message, state, account, project.id)
    if mode == "manual":
        await callback.message.answer("Выберите тип подключения.", reply_markup=inline_menu([
            [(label, f"agent_add:{project.id}:{provider}")]
            for provider, label in MODEL_CONNECTION_LABELS.items()
        ]))
    else:
        await start_model_picker(callback.message, state, session, account, mode, "project")


async def start_model_picker(message, state, session, account, source, purpose):
    data = await state.get_data()
    selected = data.get("group_members" if purpose == "edit" else "new_models", [])
    await state.update_data(picker_source=source, picker_purpose=purpose,
                            picker_selection=selected if source == "models" else [])
    await state.set_state(ModelGroupSetup.members)
    choices = await model_choices(session, account, source)
    sent = await message.answer(
        "Выберите пресеты." if source == "groups" else "Выберите модели.",
        reply_markup=model_picker_keyboard(choices, selected if source == "models" else [], 0),
    )
    await state.update_data(picker_message=sent.message_id)


async def model_choices(session, account, source):
    if source == "groups":
        return {row.id: (row.name, [model.id for model in row.models])
                for row in await list_model_groups(session, account) if row.models}
    return {row.id: (row.name, [row.id]) for row in await list_presets(session, account)}


def model_picker_keyboard(choices, selected, page):
    entries = list(choices.items())
    page = max(0, min(page, (len(entries) - 1) // 12))
    rows = [[(f"{'✓' if key in selected else '[ ]'} {name[:95]}", f"mp:toggle:{key}:{page}")]
            for key, (name, _) in entries[page * 12:(page + 1) * 12]]
    navigation = []
    if page:
        navigation.append(("Назад", f"mp:page:{page - 1}"))
    if (page + 1) * 12 < len(entries):
        navigation.append(("Далее", f"mp:page:{page + 1}"))
    if navigation:
        rows.append(navigation)
    rows.append([("Сохранить выбор", "mp:save"), ("Отмена", "mp:cancel")])
    return inline_menu(rows)


async def import_project_models(session, project, ids):
    existing = set(await session.scalars(select(AgentConfig.preset_id).where(AgentConfig.project_id == project.id)))
    missing = [model_id for model_id in ids if model_id not in existing]
    if missing:
        await import_presets(HubImport(preset_ids=missing), project, session)


@router.callback_query(ModelGroupSetup.members, F.data.startswith("mp:"))
async def model_picker_action(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    data = await state.get_data()
    if account is None or data.get("picker_message") != callback.message.message_id:
        await callback.answer()
        return
    if data["picker_purpose"] == "project":
        project = await owned_project(session, account, data["project_id"])
        if project is None or not team_can_edit(project):
            await callback.answer()
            await state.set_state(None)
            if project is not None:
                await refresh_project_menu(callback, project, session)
            return
    _, action, *values = callback.data.split(":")
    choices = await model_choices(session, account, data["picker_source"])
    selected = [key for key in data["picker_selection"] if key in choices]
    if action in {"page", "toggle"}:
        if action == "toggle":
            key = int(values[0])
            if key in selected:
                selected.remove(key)
            elif key in choices:
                selected.append(key)
            await state.update_data(picker_selection=selected)
        await callback.answer()
        markup = model_picker_keyboard(choices, selected, int(values[-1]))
        if markup != callback.message.reply_markup:
            await callback.message.edit_reply_markup(reply_markup=markup)
        return

    purpose = data["picker_purpose"]
    ids = list(dict.fromkeys(model_id for key in selected for model_id in choices[key][1]))
    if action == "save" and (len(ids) > 100 or (not ids and purpose == "edit")):
        await callback.answer(translate("Выберите от 1 до 100 моделей."), show_alert=True)
        return
    await callback.answer()
    if purpose == "edit":
        if action == "save":
            form = ModelGroupInput(name=data["group_name"], model_ids=ids)
            try:
                if data["group_id"]:
                    await edit_model_group(data["group_id"], form, session, account)
                else:
                    await create_model_group(form, session, account)
            except HTTPException as exc:
                await answer_error(callback.message, exc)
                return
        text = "Пресет сохранён." if action == "save" else ACTION_CANCELED
        await show_library_menu(callback.message, state, ModelLibrary.presets, text)
    elif purpose == "new":
        if action == "save":
            await state.update_data(new_models=ids)
        await new_project_options(callback.message, state)
    else:
        project = await owned_project(session, account, data["project_id"])
        if project is None:
            return
        if action == "save":
            try:
                await import_project_models(session, project, ids)
            except HTTPException as exc:
                await answer_error(callback.message, exc)
                return
        await state.set_data({"project_id": project.id})
        await state.set_state(ProjectSetup.spec_buffer if project.status == "draft" else None)
        if action == "save" and project.team_editable and project.status != "draft":
            await confirm_plan(callback.message, state, project, session)
        else:
            await show_agents(callback.message, project, session)
    await dismiss_confirmation(callback)


@router.message(StateFilter(HubInteraction.chat, HubInteraction.confirm_prompt),
                F.text | F.voice | F.audio | F.photo | F.document)
async def hub_chat_message(message: Message, bot: Bot, state: FSMContext, account: User | None):
    if account is None:
        await state.clear()
        await show_welcome(message)
        return
    preset_id = (await state.get_data())["preset_id"]
    if message.text in {HUB_CHAT_BACK, translate(HUB_CHAT_BACK, "en")}:
        await leave_hub_chat(message, state, account)
        return
    if await state.get_state() == HubInteraction.confirm_prompt.state:
        await message.answer("Подтвердите или отмените отложенный запрос.")
        return
    key = project_chat_key(message, None, "hub", preset_id)
    remember_chat_messages(key, [message])
    if message.text in {HUB_CHAT_CLEAR, translate(HUB_CHAT_CLEAR, "en")}:
        await confirm_action(message, state, CLEAR_CHAT_PROMPT, f"hub_clear:{preset_id}")
        return
    if message.text in {HUB_CHAT_RESET, translate(HUB_CHAT_RESET, "en")}:
        await confirm_action(message, state, "Сбросить историю и вложения этой сессии?", f"hub_reset:{preset_id}")
        return
    content = message.text or message.caption or ""
    attachment = message.document or message.audio or message.voice or (message.photo[-1] if message.photo else None)
    file_id = filename = None
    attachment_bytes = 0
    if attachment is not None:
        size = attachment.file_size or 0
        if size > MAX_MEDIA_BYTES:
            await message.answer("Размер файла должен быть от 1 байта до 5 МБ.")
            return
        file_id = attachment.file_id
        filename = getattr(attachment, "file_name", None) or (
            "photo.jpg" if message.photo else "voice.ogg" if message.voice else "audio.mp3" if message.audio else "file"
        )
        mime_type = getattr(attachment, "mime_type", None) or MEDIA_TYPES.get(Path(filename).suffix.lower(), "")
        if message.photo or message.voice or message.audio or mime_type.startswith(("image/", "audio/")):
            size = (size + 31) // 32
        attachment_bytes = len(filename.encode("utf-8")) + size
    try:
        history = await hub_chat.history(account.id, preset_id)
    except HubChatError as exc:
        await message.answer(str(exc))
        if exc.status_code == 404:
            await leave_hub_chat(message, state, account)
        return
    prompt_bytes = len(content.encode("utf-8")) + attachment_bytes
    for row in history[-CONTEXT_LIMIT:]:
        prompt_bytes += len((row.content or "").encode("utf-8")) + 16
        for item in row.attachments_json:
            excerpt = (item.get("transcript") or item.get("text") or "")[:240]
            prompt_bytes += len(item["filename"].encode("utf-8")) + len(excerpt.encode("utf-8"))
    estimated = (prompt_bytes + 3) // 4
    if estimated > HUB_CHAT_TOKEN_WARNING:
        warning = await message.answer(translate(HUB_CHAT_PROMPT).format(estimated), reply_markup=inline_menu([
            [("Отправить", "hub_prompt:send"), (CANCEL, "hub_prompt:cancel")],
        ]))
        remember_chat_messages(key, [warning])
        await state.set_data({"preset_id": preset_id, "pending_prompt": {
            "message_id": warning.message_id, "content": content, "file_id": file_id, "filename": filename,
        }})
        await state.set_state(HubInteraction.confirm_prompt)
        return
    await send_hub_prompt(message, bot, state, account, preset_id, content, file_id, filename)


@router.callback_query(F.data.in_({"hub_prompt:send", "hub_prompt:cancel"}))
async def confirm_hub_prompt(callback: CallbackQuery, bot: Bot, state: FSMContext, account: User | None):
    await callback.answer()
    data = await state.get_data()
    pending = data.get("pending_prompt")
    if (account is None or not pending or pending["message_id"] != callback.message.message_id
            or await state.get_state() != HubInteraction.confirm_prompt.state):
        await dismiss_confirmation(callback)
        return
    preset_id = data["preset_id"]
    await state.set_data({"preset_id": preset_id})
    await state.set_state(HubInteraction.chat)
    await dismiss_confirmation(callback)
    if callback.data == "hub_prompt:send":
        await send_hub_prompt(callback.message, bot, state, account, preset_id,
                              pending["content"], pending["file_id"], pending["filename"])


async def send_hub_prompt(message, bot, state, account, preset_id, content, file_id, filename):
    key = project_chat_key(message, None, "hub", preset_id)
    try:
        attachment_ids = []
        if file_id is not None:
            try:
                stream = await bot.download(file_id)
            except (TelegramAPIError, OSError, TimeoutError) as exc:
                raise HubChatError(422, "Не удалось загрузить вложение.") from exc
            if stream is None:
                raise HubChatError(422, "Не удалось загрузить вложение.")
            with stream:
                upload = await hub_chat.upload(account.id, preset_id, filename, stream.read(MAX_MEDIA_BYTES + 1))
            attachment_ids.append(UUID(upload["attachment_id"]))
        async with typing_action(bot, message.chat.id):
            reply = await hub_chat.send(account.id, preset_id, content, attachment_ids, generate_files=True)
    except HubChatError as exc:
        await message.answer(str(exc))
        if exc.status_code == 404 and str(exc) == "Пресет не найден.":
            await leave_hub_chat(message, state, account)
        return
    if reply.content:
        remember_chat_messages(key, await answer_formatted(message, reply.content))
    remember_chat_messages(key, await answer_chat_files(message, account.id, reply.attachments_json))


async def answer_chat_files(message, user_id, attachments):
    sent = []
    for attachment in attachments:
        metadata, data = await asyncio.to_thread(chat_files.read_file, user_id, UUID(attachment["attachment_id"]))
        sent.append(await message.answer_document(BufferedInputFile(data, metadata["filename"])))
    return sent


async def delete_chat_messages(message, ids):
    for index in range(0, len(ids), 100):
        with suppress(TelegramAPIError):
            await message.bot.delete_messages(message.chat.id, ids[index:index + 100])


@router.callback_query(HubInteraction.chat, F.data.regexp(r"^hub_(clear|reset):[0-9]+$"))
async def clear_hub_chat(callback: CallbackQuery, state: FSMContext, account: User | None):
    data = await state.get_data()
    await callback.answer()
    action, preset_id = callback.data.split(":")
    if account is None or data.get("preset_id") != int(preset_id):
        return
    if await consume_confirmation(callback, state) is None:
        return
    if action == "hub_reset":
        try:
            await hub_chat.reset(account.id, int(preset_id))
        except HubChatError as exc:
            await callback.message.answer(str(exc))
            return
    key = project_chat_key(callback.message, None, "hub", int(preset_id))
    await delete_chat_messages(callback.message, [*take_chat_messages(key), callback.message.message_id])
    await callback.message.answer("Сессия сброшена." if action == "hub_reset" else "История чата очищена.")


@router.callback_query(F.data == "hub")
async def hub(callback: CallbackQuery, state: FSMContext, account: User | None):
    await callback.answer()
    if account is not None:
        await leave_project(callback.message, state, account)
        await show_library_menu(callback.message, state, ModelLibrary.menu)


@router.callback_query(F.data.startswith("hub_project:"))
async def project_hub(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    project = await owned_project(session, account, int(callback.data.split(":")[1]))
    await callback.answer()
    if project is not None:
        await select_project(callback.message, state, account, project.id)
        await show_agents(callback.message, project, session)


@router.callback_query(F.data.startswith("hub_connect:"))
async def project_connect_model(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    project = await owned_project(session, account, int(callback.data.split(":")[1]))
    await callback.answer()
    if project is not None:
        if not team_can_edit(project):
            await refresh_project_menu(callback, project, session)
            return
        await select_project(callback.message, state, account, project.id)
        await start_model_picker(callback.message, state, session, account, "models", "project")


@router.callback_query(F.data.startswith("hub_choose:"))
async def hub_choose_project(callback: CallbackQuery, session: AsyncSession, account: User | None):
    preset_id = int(callback.data.split(":")[1])
    await callback.answer()
    if account is None:
        return
    projects = list(await session.scalars(select(Project).where(Project.owner_id == account.id, Project.deleted_at.is_(None)).order_by(Project.id)))
    rows = [[(project.name, f"hub_import:{project.id}:{preset_id}")]
            for project in projects if team_can_edit(project)]
    await callback.message.answer("Выберите проект." if rows else "Для утверждённых проектов откройте команду.",
                                  reply_markup=inline_menu(rows) if rows else None)


@router.callback_query(F.data.startswith("hub_import:"))
async def hub_import(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    _, project_id, preset_id, *slot = callback.data.split(":")
    project = await owned_project(session, account, int(project_id))
    await callback.answer()
    if project is None:
        return
    if slot:
        recovery = await team_recovery(project, session)
        if not any(str(item.slot) == slot[0] and any(str(model.id) == preset_id for model in item.models)
                   for item in recovery.slots):
            await refresh_project_menu(callback, project, session)
            return
    elif not team_can_edit(project):
        await refresh_project_menu(callback, project, session)
        return
    try:
        await import_presets(HubImport(preset_ids=[int(preset_id)], slot=int(slot[0]) if slot else None),
                             project, session)
    except HTTPException as exc:
        await answer_error(callback.message, exc)
        await refresh_project_menu(callback, project, session)
        return
    await select_project(callback.message, state, account, project.id)
    await callback.message.answer("Модель добавлена в проект.")
    await show_project_menu(callback.message, project, session)
    if slot:
        await show_agents(callback.message, project, session)
    if project.team_editable and project.status != "draft":
        await confirm_plan(callback.message, state, project, session)


@router.callback_query(F.data.startswith("hub_delete:"))
async def hub_delete(callback: CallbackQuery, session: AsyncSession, account: User | None):
    await callback.answer()
    if account is None:
        return
    try:
        await delete_preset(int(callback.data.split(":")[1]), account)
    except HTTPException:
        await callback.message.answer("Модель не найдена.")
        return
    await callback.message.answer("Модель удалена.")


@router.callback_query((F.data == "hub_new") | F.data.startswith("hub_new:"))
async def hub_new(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    await callback.answer()
    if account is None:
        return
    _, _, project_id = callback.data.partition(":")
    if project_id:
        project = await owned_project(session, account, int(project_id))
        if project is None:
            return
        if not team_can_edit(project):
            await refresh_project_menu(callback, project, session)
            return
        await select_project(callback.message, state, account, project.id)
    else:
        await leave_project(callback.message, state, account)
    await start_hub_model(callback.message, state)


async def start_hub_model(message, state):
    await state.set_state(HubSetup.name)
    await message.answer("Введите имя модели.", reply_markup=cancel_keyboard())


@router.message(HubSetup.name)
async def hub_name(message: Message, state: FSMContext):
    name = (message.text or "").strip()
    if not 2 <= len(name) <= 100 or "\n" in name or "\r" in name:
        await message.answer("Введите имя длиной от 2 до 100 символов в одной строке.")
        return
    await state.update_data(hub_name=name)
    await state.set_state(HubSetup.role)
    await message.answer("Выберите специализацию модели.", reply_markup=role_keyboard("hub_role"))


@router.callback_query(HubSetup.role, F.data.startswith("hub_role:"))
async def choose_hub_role(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    role = callback.data.split(":")[1]
    if role not in ROLE_LABELS:
        return
    await state.update_data(agent_role_type=role)
    await state.set_state(HubSetup.adapter)
    labels = MODEL_API_LABELS if role == "image_gen" else MODEL_CONNECTION_LABELS
    choices = [[(label, f"hub_adapter:{provider}")] for provider, label in labels.items()]
    await callback.message.answer("Выберите тип подключения.", reply_markup=inline_menu(
        choices + [[("Отмена", "cancel")]],
    ))


@router.callback_query(HubSetup.adapter, F.data.in_({f"hub_adapter:{kind}" for kind in MODEL_CONNECTION_LABELS}))
async def hub_adapter(callback: CallbackQuery, state: FSMContext):
    adapter = callback.data.split(":")[1]
    await callback.answer()
    if adapter in MODEL_CLI_COMMANDS and (await state.get_data())["agent_role_type"] == "image_gen":
        return
    await state.update_data(hub_adapter=adapter)
    if adapter in MODEL_API_LABELS:
        await state.set_state(HubSetup.base_url)
        hint = NATIVE_PROVIDERS.get(adapter)
        await callback.message.answer(
            f"Введите Base URL, например {hint[0]}" if hint else "Введите Base URL с http:// или https://.",
        )
    else:
        await state.set_state(HubSetup.model)
        await callback.message.answer("Введите идентификатор модели.")


@router.message(HubSetup.base_url)
async def hub_url(message: Message, state: FSMContext):
    url = (message.text or "").strip()
    try:
        PresetCreate(name="Проверка", adapter_type="api",
                     config_json={"model": "probe", "base_url": url, "api_key": "probe"}).agent_settings()
    except HTTPException:
        await message.answer("Введите корректный Base URL с http:// или https://.")
        return
    await state.update_data(hub_url=url)
    await state.set_state(HubSetup.api_key)
    await message.answer("Введите API Key.")


@router.message(HubSetup.api_key)
async def hub_key(message: Message, state: FSMContext):
    key = (message.text or "").strip()
    if not key:
        await message.answer("Введите API Key текстом.")
        return
    await state.update_data(hub_key=key)
    await state.set_state(HubSetup.model)
    hint = NATIVE_PROVIDERS.get((await state.get_data())["hub_adapter"])
    await message.answer(f"Введите идентификатор модели, например {hint[1]}" if hint else "Введите идентификатор модели.")


@router.message(HubSetup.model)
async def hub_model(message: Message, state: FSMContext, session: AsyncSession, account: User | None):
    if account is None:
        await state.clear()
        return
    data = await state.get_data()
    model = (message.text or "").strip()
    config = {"model": model, "base_url": data.get("hub_url"), "api_key": data.get("hub_key")}
    adapter = data["hub_adapter"]
    if adapter == "codex":
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,254}", model):
            await message.answer("Введите идентификатор модели Codex без пробелов.")
            return
        config.update(
            command_template=f"codex exec --json --sandbox workspace-write --model {model} -",
            question_command=f"codex exec --json --skip-git-repo-check --sandbox read-only --model {model} -",
        )
    elif adapter in MODEL_CLI_COMMANDS:
        config["command_template"] = MODEL_CLI_COMMANDS[adapter][1]
    try:
        preset = PresetCreate(name=data["hub_name"], adapter_type=data["hub_adapter"],
                              agent_role_type=data["agent_role_type"], config_json=config)
        await create_preset(preset, session, account)
    except ValidationError:
        await message.answer("Введите идентификатор модели длиной до 255 символов.")
        return
    except HTTPException as exc:
        if exc.detail == IMAGE_MODEL_UNSUPPORTED:
            await state.set_state(HubSetup.role)
            await message.answer(IMAGE_MODEL_UNSUPPORTED, reply_markup=role_keyboard("hub_role"))
            return
        detail = "Проверьте настройки подключения и начните добавление заново."
        if isinstance(exc.detail, str) and (
            exc.detail == IMAGE_MODEL_CHECK_FAILED or is_provider_error_message(exc.detail)
        ):
            detail = exc.detail
        await message.answer(detail, reply_markup=cancel_keyboard())
        return
    project = await owned_project(session, account, data.get("project_id"))
    if project is None:
        await show_library_menu(message, state, ModelLibrary.models, "Модель добавлена.")
        return
    await state.set_state(None)
    await state.set_data({"project_id": project.id})
    await show_hub(message, session, account, project)


@router.message(StateFilter(None))
async def fallback_message(message: Message, state: FSMContext, session: AsyncSession, account: User | None):
    if account is None:
        await show_welcome(message)
        return
    project = await owned_project(session, account, (await state.get_data()).get("project_id"))
    if project is not None and (message.text or message.voice or message.audio or message.photo or message.document):
        if project.status == "draft":
            await state.set_state(ProjectSetup.spec_buffer)
            await spec_item(message, message.bot, state, session, account)
        else:
            await state.set_state(AgentInteraction.question)
            await agent_chat_question(message, message.bot, state, session, account)
    elif message.text is not None:
        await send_help_link(message, HELP_HINT)


@router.callback_query()
async def stale_callback(callback: CallbackQuery, state: FSMContext, session: AsyncSession, account: User | None):
    await callback.answer()
    # Old project buttons included the project ID as their second field.
    data = (callback.data or "").split(":")
    project_id = (int(data[1]) if len(data) > 1 and data[1].isdigit() and data[0] in {
        "agent_list", "agent_chat", "team_target", "plan_feedback", "confirm_previous", "confirm_rebuild",
    } else (await state.get_data()).get("project_id"))
    project = await owned_project(session, account, project_id)
    if project is not None:
        await refresh_project_menu(callback, project, session)
    else:
        await dismiss_confirmation(callback)

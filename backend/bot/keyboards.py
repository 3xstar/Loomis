from hashlib import sha256
from pathlib import Path

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup


from backend.services.team_recovery import roster_locked

from .i18n import ACCOUNT_ROWS, CANCEL, GUEST_ROWS, status_label, translate


def reply_keyboard(rows) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=label) for label in row] for row in rows],
        resize_keyboard=True,
        is_persistent=True,
    )


PROJECT_ROWS = (
    ("Общий чат", "Действия проекта"),
    ("Все проекты",),
)
PROJECT_BUTTONS = {
    translate(label, language): label
    for row in PROJECT_ROWS for label in row for language in ("ru", "en")
}


def project_reply_keyboard() -> ReplyKeyboardMarkup:
    return reply_keyboard(PROJECT_ROWS)


def inline_menu(rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=data) for label, data in row] for row in rows
    ])


def project_mode_keyboard() -> InlineKeyboardMarkup:
    return inline_menu([
        [("Создать для ПК", "project_mode:desktop")],
        [("Разработка на мобильном устройстве", "project_mode:mobile")],
        [("Отмена", "cancel")],
    ])


REVISION_HINT = "Сборка завершена. Напишите задачу в общий чат проекта, если нужны правки или доработка."
ROLLBACK_LABEL = "Откатиться до предыдущего коммита"


def pause_keyboard(project_id: int) -> InlineKeyboardMarkup:
    return inline_menu([[("Пауза", f"project_action:{project_id}:pause")]])


def main_menu(signed_in: bool, language: str | None = None) -> ReplyKeyboardMarkup:
    rows = ACCOUNT_ROWS if signed_in else GUEST_ROWS
    return reply_keyboard([[translate(label, language) for label in row] for row in rows])


def profile_keyboard(github_linked: bool, email_linked: bool) -> InlineKeyboardMarkup:
    return inline_menu([
        [("Изменить логин", "profile:new_username")],
        [("Изменить пароль", "profile:new_password")],
        [("Отвязать Email", "profile:email_unlink") if email_linked else ("Привязать Email", "profile:email")],
        [("Отвязать GitHub", "profile:unlink") if github_linked else ("Привязать GitHub", "profile:github")],
        [("Назад", "profile:back")],
    ])


def desktop_auth_menu() -> InlineKeyboardMarkup:
    return inline_menu([
        [("Войти", "auth:login")],
        [("Зарегистрироваться", "auth:register")],
        [("Отмена", "cancel")],
    ])


def recovery_keyboard() -> InlineKeyboardMarkup:
    return inline_menu([
        [("Через Email", "reset:method:email")],
        [("Через GitHub", "reset:method:github")],
        [("Через Telegram", "reset:method:telegram")],
        [("Отмена", "cancel")],
    ])


def telegram_login_keyboard(code: str, *, existing: bool = True) -> InlineKeyboardMarkup:
    rows = [[("Подтвердить вход в Desktop", f"approve:{code}")]]
    if not existing:
        rows.append([("Войти", "auth:login")])
    rows.append([("Отклонить", f"reject:{code}")])
    return inline_menu(rows)


def cancel_keyboard() -> ReplyKeyboardMarkup:
    return reply_keyboard(((translate(CANCEL),),))


def spec_keyboard(project_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Фрагменты ТЗ", callback_data=f"spec_items:{project_id}:0")],
        [InlineKeyboardButton(text="Собрать ТЗ проекта", callback_data=f"build_spec:{project_id}")],
        [InlineKeyboardButton(text="Отменить проект", callback_data=f"cancel_project:{project_id}")],
    ])


def projects_keyboard(projects) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=f"{p.name} · {status_label(p.status)}", callback_data=f"project:{p.id}")]
            for p in projects]
    rows.append([InlineKeyboardButton(text="Создать проект", callback_data="new_project")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


PROJECT_ACTIONS = {
    "planning": {"council": "Составить план"},
    "ready_to_plan": {"council": "Составить план"},
    "awaiting_approval": {"approve": "Утвердить план и запустить"},
    "council": {"pause": "Пауза"},
    "running": {"pause": "Пауза", "rollback": ROLLBACK_LABEL},
    "finalizing": {"pause": "Пауза", "rollback": ROLLBACK_LABEL},
    "paused": {"resume": "Продолжить с места остановки", "rollback": ROLLBACK_LABEL},
    "blocked": {"resume": "Продолжить с места остановки"},
    "interrupted": {"resume": "Продолжить с места остановки"},
    "error": {"resume": "Продолжить с места остановки"},
    "review_pending": {"confirm_completion": "Подтвердить завершение", "rollback": ROLLBACK_LABEL},
    "completed": {"rollback": ROLLBACK_LABEL},
}
WORKSPACE_CONTROLS = {"council", "approve", "resume", "rollback"}


def team_can_edit(project):
    return project.status in {"draft", "planning", "ready_to_plan", "council", "awaiting_approval"} and not roster_locked(project)


def can_push(project):
    return project.status == "completed" and project.auto_push_mode == "manual_finish" and bool(project.git_repo_url)


def action_available(project, action, *, workspace_missing=False, missing_slots=False):
    return (
        action in PROJECT_ACTIONS.get(project.status, {})
        and not (workspace_missing and action in WORKSPACE_CONTROLS)
        and not (missing_slots and action in {"approve", "resume"})
    )


def approval_token(project):
    # Telegram limits callback_data to 64 bytes, including the project id.
    version = f"{project.plan_digest}:{project.agents_revision}"
    return sha256(version.encode()).hexdigest()[:20]


def project_keyboard(project, *, workspace_missing=False, missing_slots=False) -> InlineKeyboardMarkup:
    project_id = project.id
    rows = []
    if project.status == "draft":
        rows.append([("Материалы ТЗ", f"open_buffer:{project_id}")])
    else:
        rows.append([("Общий чат", f"team_chat:{project_id}")])
        if project.plan_content:
            rows.append([("Посмотреть план", f"project_panel:{project_id}:plan")])
    for action, label in PROJECT_ACTIONS.get(project.status, {}).items():
        if action_available(project, action, workspace_missing=workspace_missing, missing_slots=missing_slots):
            version = f":{approval_token(project)}" if action == "approve" and project.plan_digest else ""
            rows.append([(label, f"project_action:{project_id}:{action}{version}")])
    rows.append([("Агенты проекта", f"hub_project:{project_id}")])
    if team_can_edit(project):
        rows.append([("Добавить ИИ", f"hub_connect:{project_id}")])
    elif missing_slots:
        rows.append([("Восстановить слот команды", f"recover_team:{project_id}")])
    rows.append([("Перепроверить окружение", f"project_panel:{project_id}:preflight")])
    if workspace_missing:
        rows.append([("Привязать папку проекта", f"project_panel:{project_id}:bind"),
                     ("Проверить папку проекта", f"project_panel:{project_id}:workspace")])
    else:
        rows.append([("История коммитов", f"project_panel:{project_id}:commits")])
        if can_push(project):
            rows.append([("Push в GitHub", f"project_panel:{project_id}:push")])
    if project.delivery_mode == "mobile" and project.status in {"review_pending", "completed"}:
        rows.append([("Отправить архив", f"mobile_result:{project_id}")])
    auto_commit = getattr(project, "auto_commit", True)
    return inline_menu(rows + [
        [("Автокоммит: Вкл" if auto_commit else "Автокоммит: Выкл",
          f"project_panel:{project_id}:auto_commit:{int(not auto_commit)}")],
        [("Настройки проекта", f"project_panel:{project_id}:settings"),
         ("Статистика", f"project_panel:{project_id}:stats")],
        [("Посмотреть ТЗ проекта", f"view_spec:{project_id}")],
        [("Удалить проект", f"delete_project:{project_id}")],
        [("Мои проекты", "projects")],
    ])


async def project_notification_keyboard(project_id, *, snapshot=None):
    from backend.api.projects import team_recovery
    from backend.database.db import async_session_factory
    from backend.database.models import Project

    async with async_session_factory() as session:
        project = snapshot or await session.get(Project, project_id)
        if project is None or project.deleted_at is not None:
            return None
        recovery = await team_recovery(project, session)
        missing = not project.workspace_path or not Path(project.workspace_path).is_dir()
        return project_keyboard(project, workspace_missing=missing, missing_slots=bool(recovery.slots))

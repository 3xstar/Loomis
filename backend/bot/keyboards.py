from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup


from .i18n import ACCOUNT_ROWS, CANCEL, GUEST_ROWS, status_label, translate


def reply_keyboard(rows) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=label) for label in row] for row in rows],
        resize_keyboard=True,
        is_persistent=True,
    )


PROJECT_ROWS = (
    ("Общий чат ИИ", "Личный чат с ИИ"),
    ("Агенты проекта", "Обсуждение плана"),
    ("Старт / Пауза", "Настройки проекта"),
    ("Статистика", "Все проекты"),
    ("История коммитов", "Push в Git"),
    ("Очистить чат",),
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


def review_keyboard(project_id: int) -> InlineKeyboardMarkup:
    return inline_menu([
        [("Подтвердить завершение", f"project_action:{project_id}:confirm_completion")],
        [(ROLLBACK_LABEL, f"project_action:{project_id}:rollback")],
    ])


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


def project_keyboard(project) -> InlineKeyboardMarkup:
    project_id = project.id
    rows = []
    if project.status == "review_pending":
        rows.extend(review_keyboard(project_id).inline_keyboard)
    if project.status == "draft":
        rows.append([InlineKeyboardButton(text="Открыть материалы ТЗ", callback_data=f"open_buffer:{project_id}")])
    else:
        rows.extend([
            [InlineKeyboardButton(text="Чат с агентом", callback_data=f"agent_list:{project_id}"),
             InlineKeyboardButton(text="Общий чат", callback_data=f"team_chat:{project_id}")],
        ])
        actions = {
            "planning": [("Составить план", "council")],
            "ready_to_plan": [("Составить план", "council")],
            "awaiting_approval": [("Утвердить план и запустить", "approve")],
            "council": [("Пауза", "pause")],
            "running": [("Пауза", "pause")],
            "finalizing": [("Пауза", "pause")],
            "paused": [("Возобновить", "resume"), ("Откатить шаг", "rollback")],
            "blocked": [("Возобновить", "resume")],
            "interrupted": [("Возобновить", "resume")],
            "error": [("Возобновить", "resume")],
            "completed": [(ROLLBACK_LABEL, "rollback")],
        }
        for label, action in actions.get(project.status, []):
            rows.append([InlineKeyboardButton(text=label, callback_data=f"project_action:{project_id}:{action}")])
    if project.delivery_mode == "mobile" and project.status in {"review_pending", "completed"}:
        rows.append([InlineKeyboardButton(text="Отправить архив", callback_data=f"mobile_result:{project_id}")])
    rows.append([
        InlineKeyboardButton(text="Агенты проекта", callback_data=f"hub_project:{project_id}"),
        InlineKeyboardButton(text="Подключить ИИ", callback_data=f"hub_connect:{project_id}"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows + [
        [InlineKeyboardButton(text="Посмотреть ТЗ проекта", callback_data=f"view_spec:{project_id}")],
        [InlineKeyboardButton(text="Удалить проект", callback_data=f"delete_project:{project_id}")],
        [InlineKeyboardButton(text="Мои проекты", callback_data="projects")],
    ])



def agent_chat_keyboard(project_id, agents) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=agent.name, callback_data=f"agent_chat:{project_id}:{agent.id}")]
        for agent in agents
    ] + [[InlineKeyboardButton(text="К проекту", callback_data=f"project:{project_id}")]])

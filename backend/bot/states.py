from aiogram.fsm.state import State, StatesGroup


class ProjectSetup(StatesGroup):
    mode = State()
    name = State()
    workspace = State()
    git = State()
    options = State()
    deadline = State()
    target_commit_count = State()
    spec_buffer = State()
    spec_edit = State()


class AccountSetup(StatesGroup):
    logout = State()
    github_unlink_password = State()
    password_login_code = State()
    sign_in_github = State()
    username = State()
    password = State()
    password_confirm = State()
    new_password = State()
    old_password = State()
    email = State()
    email_code = State()
    recovery_method = State()
    recovery_identifier = State()
    recovery_code = State()
    recovery_wait = State()
    recovery_password = State()


class BotSettings(StatesGroup):
    menu = State()
    general = State()
    language = State()


class ModelLibrary(StatesGroup):
    menu = State()
    models = State()
    presets = State()


class AgentInteraction(StatesGroup):
    role = State()
    configure = State()
    question = State()


class ProjectSettings(StatesGroup):
    workspace = State()
    name = State()
    deadline = State()
    target_commit_count = State()


class HubSetup(StatesGroup):
    role = State()
    name = State()
    adapter = State()
    base_url = State()
    api_key = State()
    model = State()


class HubInteraction(StatesGroup):
    chat = State()
    confirm_prompt = State()


class ModelGroupSetup(StatesGroup):
    name = State()
    members = State()

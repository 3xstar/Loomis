import asyncio
from base64 import b64decode
import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import partial
from hashlib import sha256
from html import escape
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4
from weakref import WeakValueDictionary

import httpx
from emoji import replace_emoji
from openai import APIConnectionError, APIStatusError

from sqlalchemy import case, delete, func, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup
from PIL import Image

from backend.api.ws import manager, workers
from backend.core import guidance
from backend.bot.formatting import format_for_telegram, telegram_html
from backend.bot.delivery import completion_summary, send_mobile_result, send_result_report
from backend.bot.i18n import RECOVERY_MESSAGES, bot_language, localize_markup, translate
from backend.services.project_summary import (
    COMPLETION_SUMMARY_KEY, collect_completion_summary, history_visible, project_git_history, project_workspace,
)
from backend.services.project_workspace import (
    capture_session, checkpoint_commits, recover_session, validate_workspace, write_session,
)
from backend.services.team_recovery import capture_slots, legacy_plan, missing_slots, required_slots, roster_locked
from backend.services.tool_paths import saved_tool_paths
from backend.services.relay import private_telegram_relay_enabled, relay_request
from backend.database.db import async_session_factory
from backend.database.models import AgentConfig, AgentMessage, CommitState, Project, ProjectMedia, RecoveryDelivery, TaskLog, User, UserModelPreset, project_revision
from backend.settings import settings
from worker.adapters import CLI_PROVIDERS, build_agent
from worker.adapters.api_adapter import (
    project_path, TOOL_PROBE_SECONDS,
    REVIEW_INSTRUCTION, WORKSPACE_ROUND_EXHAUSTED, ApiAgent, api_system_prompt,
    run_workspace_command, truncate_words,
)
from worker.adapters.provider_errors import (
    CHANNEL_UNAVAILABLE, HTTP_STATUS, OUTCOME_UNKNOWN, RETRY_DELAYS, ProviderHTTPError, ProviderOutcomeUnknown,
    is_transient_error,
)
from worker.adapters.base import (
    EMPTY_WORKSPACE_PLAN, AgentResult, BaseAgent, TokenUsage, is_hard_agent_error, is_soft_agent_error,
)
from worker import diagnostic_files
from worker.workspace_changes import WorkspaceChanges
from worker.adapters.media import refuses_media
from worker.git_bridge import GitBridge, WorkspaceConflict, is_github_repo
from worker.processes import ToolBlocked, preflight_check_tool
from worker.quality_gate import matrix_status, verify_workspace, workspace_snapshot
from worker.diagnostics import redact_diagnostic
from worker.deadlines import active_timeout, human_wait
from worker.sandbox import workspace_file
from worker.step_workspace import LocalStep, require_finished
from worker.tools import PROBES, TOOL_BINARIES, declared_tools, resolve_tool_binary, tool_status

from . import chat_files, desktop_acceptance
from .chat_presentation import CHAT_PRESENTATION
from .context_manager import estimated_tokens, history_budget, prompt_spec, spec_materials, workspace_interface_map
from .council import (
    FILE_WORK_INSTRUCTION, FINAL_CHECKS_INSTRUCTION, PLAN_CHECKS_INSTRUCTION, QUICK_CHECKS_INSTRUCTION,
    STEP_LINE, approval_text, autonomy_instruction, is_compact_plan, plan_team, scheduled_steps,
    is_empty_workspace, starting_council, validate_steps,
)
from .github import github_repo_name, github_token, push_project_github
from .local_ports import PREFERRED_PORTS, find_free_local_port, local_port_available
from .model_performance import (
    cache_response, cached_response, model_key, prompt_digest, rank_configs, record_model_result, select_best_planner,
)
from .model_router import assign_reviewer, record_step_result, route_plan, score_model_capability

logger = logging.getLogger("loomis.diagnostics.orchestrator")
project_tasks: set[asyncio.Task] = set()
MAX_STEP_CONTINUATIONS = 3
MAX_PROGRESS_CONTINUATIONS = 3
MAX_STEP_HANDOFFS = 2
MAX_QUALITY_REPAIRS = 3
NETWORK_ERRORS = (httpx.RequestError, APIConnectionError, TimeoutError, OSError)
RECOVERY_TITLE = "Восстановление работы"
ACTIVE_STATUSES = frozenset({"council", "running", "finalizing"})
RESUMABLE_STATUSES = frozenset({"paused", "blocked", "interrupted", "error"})
USER_RESUME_STATUSES = frozenset({"paused", "blocked"})
RESUME_CONFLICT = "Проект уже продолжен или ещё не был остановлен."
PIVOT_REQUEST = re.compile(
    r"(?:^|[.!;\n]\s*|\b(?:пожалуйста|теперь|лучше|сначала|давай|и|затем)[, ]+)"
    r"(?:вместо этого|сделай(?:те)?|доработай(?:те)?|измени(?:те)?|добавь(?:те)?|удали(?:те)?|"
    r"обнови(?:те)?|замени(?:те)?|исправь(?:те)?|перепиши(?:те)?|создай(?:те)?|выполни(?:те)?|"
    r"implement|change|add|remove|update|fix|replace)\b",
    re.I,
)
STATUS_QUESTION = re.compile(
    r"^(?:почему|что|как|где|когда|зачем|како[йея]|какие|what|why|how|where|when|which)\b", re.I,
)
CONTINUE_REQUEST = re.compile(
    r"\b(?:продолж\w+|возобнов\w+|повтори(?:те)?|давай(?:те)? дальше|дальше|готово|готов[аы]?|"
    r"(?:по)?чинил[аи]?|исправил[аи]?|устранил[аи]?|запустил[аи]?|"
    r"да|ок(?:ей)?|yes|ok(?:ay)?|done|fixed|ready|continue|resume)\b", re.I,
)
FINALIZE_REQUEST = re.compile(
    r"(?:@[\w.-]+[, ]+)*(?:пожалуйста[, ]+)?"
    r"(?:заверша(?:й|йте) разработку|заверши(?:те)? разработку|переводи(?:те)? (?:проект )?в финал|"
    r"вс[её] задачи выполнены[, ]+закрыва(?:й|йте)(?: проект)?)"
    r"(?:,? пожалуйста)?[.! ]*",
    re.I,
)


def step_budget(request_seconds):
    # One full retry sequence shared by handoff, generation, continuations and repairs.
    return (len(RETRY_DELAYS) + 1) * (request_seconds + 15) + sum(RETRY_DELAYS)


def continuation_limit(recovery, progress):
    """Allow bounded extra passes for a new executor-owned edit and its verification."""
    seen = recovery.setdefault("progress_versions", [])
    new_versions = [version for version in progress or () if version not in seen]
    fresh = bool(new_versions)
    seen.extend(new_versions)
    verifying = not progress and recovery.get("last_pass_changed", False)
    recovery["last_pass_changed"] = fresh
    if fresh or verifying:
        return MAX_STEP_CONTINUATIONS + MAX_PROGRESS_CONTINUATIONS
    return MAX_STEP_CONTINUATIONS


def paused_chat_intent(message):
    text = re.sub(r"(?<!\w)@[^\s,]+[, ]*", "", message).strip()
    if PIVOT_REQUEST.search(text) or PLAN_REVISION_REQUEST.search(text):
        return "pivot"
    if ("?" in text or STATUS_QUESTION.match(text)
            or re.search(r"(?i)\bне\s+(?:продолж|возобнов)", text)
            or re.fullmatch(r"(?i)(?:нет|спасибо|подожди|пока не надо)[.! ]*", text)):
        return "question"
    if CONTINUE_REQUEST.search(text):
        return "continue"
    return "pivot"


PATCH_ITEM = re.compile(r"(?m)^[ \t]*(?:[-*+•]|\d+[.)])[ \t]+\S")


STALE_STEP_MESSAGES = (
    ("прервал текущий шаг",),
    ("LOOMIS_BLOCKED:",),
    ("Исчерпаны", "автопродолжени"),
    ("Нет доступного агента",),
    ("модель дважды ответила без вызовов инструментов",),
)


STALE_STEP_LINE = re.compile(
    "|".join(".*".join(map(re.escape, words)) for words in STALE_STEP_MESSAGES), re.IGNORECASE,
)


def clean_step_context(text):
    return "\n".join(line for line in (text or "").splitlines() if not STALE_STEP_LINE.search(line))


def is_review_step(steps, index, compact):
    task = steps[index][2]
    return bool(
        not task.startswith(PATCH_TASK) and (
            (compact and index == 1)
            or (
                re.match(r"(?i)^\s*(?:финальная\s+)?(?:при[её]мка|проверить|проверь|проверка|сверить|сверка|ревью)\b", task)
                and not re.search(
                    r"(?i)\b(?:исправить|доработать|обновить|изменить|создать|добавить|удалить|поправить|"
                    r"устранить|исправит|устранит|исправь|доработай|обнови|измени|создай|добавь|удали|поправь|устрани)\b", task,
                )
            )
            or re.search(r"(?i)\b(?:файлы\s+не\s+править|без\s+(?:правок|изменения)\s+файлов)\b", task)
        )
    )


@dataclass(frozen=True)
class HandoffPacket:
    goal: str
    diff_stat: str
    checks: str

    def render(self):
        return (
            "HANDOFF_PACKET\n"
            f"Цель\n{truncate_words(self.goal.strip(), 600)}\n"
            f"Изменённые файлы (git diff --stat)\n{truncate_words(self.diff_stat.strip(), 1000) or 'Нет изменений.'}\n"
            f"Последние проверки\n{truncate_words(self.checks.strip(), 450) or 'Нет подтверждённого результата.'}"
        )


class ContinuationLimit(RuntimeError):
    pass


class EmptyStep(RuntimeError):
    pass


class PlanConflict(ValueError):
    def __init__(self):
        super().__init__("План, команда или статус изменились. Проверьте актуальную версию перед запуском.")


class StatusConflict(ValueError):
    pass


class InterruptedStep(Exception):
    pass


def worker_online(config):
    peer = workers.nodes.get(config.settings.get("worker"))
    return peer is not None and config.settings.get("worker_agent", config.name) in peer["agents"]


def uses_pc_worker(config):
    return config.provider.lower() in CLI_PROVIDERS and bool(config.settings.get("worker"))


def defer_worker_probe(config, from_telegram):
    return from_telegram and uses_pc_worker(config) and not worker_online(config)


# The project is idle in "planning" until the council task starts.
TEAM_CHAT_WORKING_STATUSES = frozenset({"active", "council", "running", "finalizing", "in_progress"})
PATCH_READY_STATUSES = {"completed", "review_pending"}
PLAN_REVISION_REQUEST = re.compile(
    r"(?:^|[.!?\n])\s*(?:@[\w-]+[,]?\s+)?"
    r"(?:(?:пожалуйста[,]?|давай(?:те)?|нужно|необходимо|please|let's)\s+)?(?:заново\s+)?"
    r"(?:пересмотр\w*|пересоб\w*|перестро\w*|переработ\w*|передела\w*|"
    r"перепланиру\w*|перепиш\w*|перепис\w*|обнов\w*|измен\w*|исправ\w*|состав\w*|"
    r"revise|rebuild|rework|rethink|rewrite|update|edit|change|redraft)\s+"
    r"(?:[\w-]+\s+){0,3}[`«\"]?(?:план\b|plan\b)",
    re.IGNORECASE,
)
PATCH_TASK = (
    "Внеси доработку в существующий код по сообщению пользователя. Проверь изменения, "
    "перезапусти приложение штатной командой, если оно запускаемое, и отчитайся о результате в чате."
)
WORKSPACE_INSTRUCTION = (
    " Не создавай в репозитории временные файлы проверок, включая .preview*.png, .preview.html "
    "и .utils_check.py. Используй временную папку ОС. Для Docker-проверок и миграций используй "
    "штатный Docker Compose или docker run --rm. Запрещено использовать docker run -d без --rm. "
    "После проверки удали временные контейнеры и оставь запущенными только штатные сервисы, нужные проекту."
)
TEAM_CHAT_WORKING = "Агенты выполняют задачу — дождитесь завершения этапа или нажмите «Пауза»"
REQUIRED_TOOLS_INSTRUCTION = (
    "\nДо разработки проверь ТЗ, уточнения, стек и все шаги, включая проверку и запуск. "
    "Зафиксируй обязательные решения владельца в критериях приёмки. "
    "Перечисли только необходимые системные инструменты одной строкой "
    "REQUIRED_TOOLS: tool1, tool2 с именами всех нужных CLI-команд без расширений. Примеры: "
    + ", ".join(tool for tool in TOOL_BINARIES if tool != "git")
    + ". Если таких инструментов нет, укажи REQUIRED_TOOLS: none. "
    "Не добавляй git для штатных коммитов Loomis: они выполняются встроенными средствами. "
    "Обычный текст без Markdown. Для WPF нужен dotnet, для npm нужны node и npm. "
    "Укажи pytest для тестов Python и tsc для проверок TypeScript без локального компилятора. "
    "Не перечисляй библиотеки, необязательные средства и программы, которые пользователь исключил."
)


def exact_commit_milestone(completed_steps, total_steps, target_count):
    previous = (completed_steps - 1) * target_count // total_steps
    current = completed_steps * target_count // total_steps
    return current if current > previous else None


class MissingRequiredTools(ToolBlocked):
    pass


def required_environment_tools(plan):
    return declared_tools(plan)


def autonomous_desktop(project):
    return (os.name == "nt" and os.environ.get("LOOMIS_DESKTOP_EMBEDDED") == "1"
            and getattr(project, "autonomy_mode", None) == "autonomous"
            and getattr(project, "delivery_mode", None) == "desktop"
            and not getattr(project, "initiated_from_telegram", False)
            and bool(getattr(project, "workspace_path", None)))


def project_environment_plan(project):
    plan = project.plan_content or ""
    recovery = (getattr(project, "turn_state", None) or {}).get("recovery") or {}
    # Only a runtime tool pause may add a requirement. It does not change
    # the approved plan or invalidate its digest.
    extra = recovery.get("missing_tool")
    if recovery.get("pause_code") == "tool_blocked" and extra:
        plan += "\nREQUIRED_TOOLS: " + extra
    return plan


def environment_preflight(plan, paths):
    def check(name):
        return tool_status(name, resolve_tool_binary(name, paths))

    tools = list(PROBES.map(check, required_environment_tools(plan)))
    return {"ready": all(item["ready"] for item in tools), "tools": tools}


async def require_environment(project):
    required = required_environment_tools(project_environment_plan(project))
    if not required:
        return
    paths = await saved_tool_paths()

    slots = asyncio.Semaphore(4)

    async def check(name):
        async with slots:
            return await probe(name)

    async def probe(name):
        binary = await asyncio.to_thread(resolve_tool_binary, name, paths)
        if binary is None:
            return {
                "dotnet": "dotnet не найден. Установите .NET SDK или укажите путь к dotnet.exe",
                "sqlcmd": "sqlcmd не найден. Установите клиент sqlcmd или укажите путь к sqlcmd.exe",
            }.get(name, f"{name}: инструмент не найден")
        try:
            await preflight_check_tool(name, binary=binary, strict=True)
        except (ToolBlocked, OSError):
            return {
                "dotnet": "dotnet найден. Проверьте установку .NET SDK командой dotnet --list-sdks",
                "sqlcmd": "Клиент sqlcmd не прошёл проверку запуска. Подключение к SQL Server не проверялось",
            }.get(name, f"{name}: сервис или инструмент не отвечает")
        return None

    errors = [error for error in await asyncio.gather(
        *(check(name) for name in required)
    ) if error]
    if errors:
        raise MissingRequiredTools(None, message=(
            "Окружение не готово. " + ". ".join(errors)
            + (". Запустите Docker и нажмите «Продолжить после запуска сервисов»."
               if all(error.startswith("docker: сервис") for error in errors)
               else ". После исправления нажмите «Проверить и продолжить».")
        ))


def require_team_chat_available(status: str | None) -> None:
    if status in TEAM_CHAT_WORKING_STATUSES:
        raise ValueError(TEAM_CHAT_WORKING)
    if status in {None, "deleted"}:
        raise ValueError("Чат недоступен в текущем статусе.")


async def project_tree_map(bridge, files=None):
    if files is None:
        files = (await bridge.git("ls-files", "-z")).split("\0")
    lines = ["Файлы проекта (git ls-files):"]
    budget = 6000
    omitted = 0
    for path in filter(None, files):
        if len(path) + 1 > budget:
            omitted += 1
        else:
            lines.append(path)
            budget -= len(path) + 1
    if omitted:
        lines.append(f"Ещё {omitted} файлов. Уточняй нужную папку по плану.")
    elif len(lines) == 1:
        lines.append("Рабочая папка пуста.")
    return "\n".join(lines)


NO_COMMIT_REQUEST = re.compile(
    r"(?<!\w)(?:не\s+(?:ком{1,2}ит(?:ить|ь)\w*|(?:делай\w*|создавай\w*)\s+ком{1,2}ит\w*)"
    r"|без\s+ком{1,2}ит\w*|do\s+not\s+(?:make\s+(?:a\s+)?)?commit\b"
    r"|don['’]t\s+commit\b|no\s+commits?\b(?![-\w]|\s+(?:message|hash|history|hook|signature)\b))", re.I,
)
NO_COMMIT_REPORT = "Изменения сохранены в файлах без коммита в Git"
NO_COMMIT_INSTRUCTION = "Не создавай Git-коммиты и не выполняй git push. Оставь изменения в файлах."

COMMIT_INSTRUCTION = (
    "COMMIT_MSG: <тип>: <совершённый факт в прошедшем времени>. "
    "Строго соблюдай Conventional Commits. Запрещены призывы к действию, "
    "инфинитивы («проверить», «подготовить»), повелительное наклонение и названия моделей ИИ или агентов. "
    "Примеры: COMMIT_MSG: docs: подготовлен и проверен паспорт проекта; "
    "COMMIT_MSG: feat: добавлена авторизация."
)

def message_event(row, agent_name):
    return {
        "type": row.channel, "channel": row.channel, "project_id": row.project_id, "id": row.id,
        "sender_name": row.sender_name, "target_name": row.target_name,
        "content": row.content, "message": row.content, "created_at": row.created_at.isoformat(),
        "agent_id": row.agent_id, "agent_name": agent_name, "media_id": row.media_id,
        "step_title": row.step_title,
    }


CLARIFICATION_TITLE = "Уточнение"


def prompt_history_visible(project, model, *, include_questions=False):
    bounds = (project.history_state or {}).get("rollback_prompt_bounds", {})
    visible = history_visible(project, model) & (model.id > bounds.get(model.__tablename__, 0))
    if model is AgentMessage and not include_questions:
        visible &= model.step_title.is_distinct_from(CLARIFICATION_TITLE)
    return visible


def merge_ranges(ranges, start, end):
    merged = []
    if start <= end:
        ranges = [*ranges, [start, end]]
    for left, right in sorted(ranges):
        if merged and left <= merged[-1][1] + 1:
            merged[-1][1] = max(right, merged[-1][1])
        else:
            merged.append([left, right])
    return merged


STEP_TITLES = {
    "question": "Ответ на вопрос пользователя",
    "chat": "Ответ в общем чате",
    "plan": "Формирование плана",
    "decompose": "Декомпозиция задачи",
    "meeting": "Промежуточное собрание команды",
    "execute": "Выполнение шага разработки",
    "handoff": "Приём задачи от агента",
}


@dataclass
class Runtime:
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    execution_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    transition_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pause_task: asyncio.Task | None = None
    cancelled: asyncio.Event = field(default_factory=asyncio.Event)
    run_id: int = 0
    guidance_scope: str | None = None
    meeting_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    telegram_delivery: asyncio.Lock = field(default_factory=asyncio.Lock)
    task: asyncio.Task | None = None
    last_agent: int = 0
    council: asyncio.Task | None = None
    gate: asyncio.Task | None = None
    handoff: tuple[int, str] | None = None
    successful_agents: list[int] = field(default_factory=list)
    pending_question: int | None = None
    answer: str = ""
    answer_message_id: int | None = None
    pending_failover: str | None = None
    retry_agent: int | None = None
    auto_retries: int = 0
    continuations: int = 0
    continuation_note: str = ""
    plan_step: int = 0
    skipped_steps: list[int] = field(default_factory=list)
    restored: bool = False
    recovery: dict | None = None
    patch_media_id: int | None = None
    patch_direct: bool = False
    superseded_steps: list[dict] = field(default_factory=list)
    exact_push_final: bool | None = None
    skip_commit: bool = False
    uncommitted_step: bool = False
    pending_files: dict = field(default_factory=dict)
    command_outputs: set[str] = field(default_factory=set)
    owner_bases: dict = field(default_factory=dict)
    owner_lines: dict = field(default_factory=dict)
    local_files: dict = field(default_factory=dict)
    export_file: str | None = None
    result_files: list[str] = field(default_factory=list)
    verification_status: str | None = None
    verification_results: list[dict] = field(default_factory=list)
    review_base: str | None = None
    result_github_url: str | None = None
    host_port: int | None = None
    occupied_host_ports: list[int] = field(default_factory=list)
    result_local_url: str | None = None

    def check_run(self, run_id):
        if self.cancelled.is_set() or self.run_id != run_id:
            raise asyncio.CancelledError

    def restore(self, project):
        if self.restored:
            return
        if state := project.turn_state:
            if "unreadable_state" in state:
                raise ValueError("Состояние шага повреждено. Для продолжения восстановите проект из сохранённой версии.")
            self.last_agent = state.get("last_agent")
            self.guidance_scope = state.get("guidance_scope")
            self.handoff = tuple(handoff) if (handoff := state.get("handoff")) else None
            self.successful_agents = state.get("successful_agents", [])
            self.pending_question = state.get("pending_question")
            self.pending_failover = state.get("pending_failover")
            self.answer = state.get("answer", "")
            self.answer_message_id = state.get("answer_message_id")
            self.retry_agent = state.get("retry_agent")
            self.auto_retries = state.get("auto_retries", 0)
            self.continuations = state.get("continuations", 0)
            self.continuation_note = state.get("continuation_note", "")
            self.plan_step = state.get("plan_step", 0)
            self.skipped_steps = state.get("skipped_steps", [])
            self.recovery = state.get("recovery")
            self.patch_media_id = state.get("patch_media_id")
            self.patch_direct = state.get("patch_direct", False)
            self.superseded_steps = state.get("superseded_steps", [])
            self.exact_push_final = state.get("exact_push_final")
            self.skip_commit = state.get("skip_commit", False)
            self.uncommitted_step = state.get("uncommitted_step", False)
            self.pending_files = {path: tuple(version) if version else None
                                  for path, version in state.get("pending_files", {}).items()}
            self.command_outputs = set(state.get("command_outputs", ()))
            self.owner_lines = dict(state.get("owner_lines", {}))
            self.owner_bases = {p: tuple(v) for p, v in state.get("owner_bases", {}).items()}
            self.local_files = {p: tuple(v) for p, v in state.get("local_files", {}).items()}
            self.export_file = state.get("export_file")
            self.result_files = state.get("result_files", [])
            self.verification_status = state.get("verification_status")
            self.verification_results = state.get("verification_results", [])
            self.review_base = state.get("review_base")
            self.result_github_url = state.get("result_github_url")
            self.host_port = state.get("host_port")
            self.occupied_host_ports = state.get("occupied_host_ports", [])
            self.result_local_url = state.get("result_local_url")
        self.restored = True

    @property
    def continuing_step(self):
        # A successor starts at pass zero but still owns the same checkpoint.
        return bool(self.continuations or (self.recovery or {}).get("step_handoffs"))

    def commits_disabled(self, project):
        return self.skip_commit or getattr(project, "auto_commit", True) is False

    def snapshot(self):
        return {
            "last_agent": self.last_agent, "handoff": self.handoff,
            "guidance_scope": self.guidance_scope,
            "successful_agents": self.successful_agents, "pending_question": self.pending_question,
            "pending_failover": self.pending_failover, "answer": self.answer,
            "answer_message_id": self.answer_message_id,
            "retry_agent": self.retry_agent, "plan_step": self.plan_step, "skipped_steps": self.skipped_steps,
            "auto_retries": self.auto_retries, "continuations": self.continuations,
            "continuation_note": self.continuation_note, "recovery": self.recovery,
            "skip_commit": self.skip_commit, "uncommitted_step": self.uncommitted_step,
            "exact_push_final": self.exact_push_final, "superseded_steps": self.superseded_steps,
            "patch_media_id": self.patch_media_id, "patch_direct": self.patch_direct,
            "command_outputs": sorted(self.command_outputs), "owner_bases": self.owner_bases.copy(),
            "owner_lines": self.owner_lines.copy(), "local_files": self.local_files.copy(),
            "pending_files": self.pending_files.copy(), "export_file": self.export_file,
            "result_files": self.result_files, "verification_status": self.verification_status,
            "verification_results": self.verification_results,
            "result_github_url": self.result_github_url, "review_base": self.review_base,
            "host_port": self.host_port, "occupied_host_ports": self.occupied_host_ports,
            "result_local_url": self.result_local_url,
        }


def image_agent(config, workspace):
    if config.provider.lower() in CLI_PROVIDERS or config.settings.get("worker"):
        raise ValueError("Генератор изображений требует прямое подключение к API.")
    return ApiAgent.from_config(config.model, config.settings, provider=config.provider, workspace_path=workspace)


def probe_timeout(config, *, plain_text=False):
    if config.agent_role_type == "image_gen":
        return 90
    if config.settings.get("worker") or config.provider.lower() in CLI_PROVIDERS:
        return 15
    return 120 if plain_text else TOOL_PROBE_SECONDS


async def probe_agent(project_id, config, *, model_result=False, plain_text=False):
    if plain_text and (config.provider.lower() in CLI_PROVIDERS or config.settings.get("worker")
                       or config.agent_role_type == "image_gen"):
        raise ValueError("Text-only model checks require a direct text API.")
    limit = probe_timeout(config, plain_text=plain_text)
    prompt = "Ответь одним словом: OK"
    started = monotonic()
    success = False
    cancelled = False
    result = None
    try:
        if config.agent_role_type == "image_gen":
            async with asyncio.timeout(limit):
                with TemporaryDirectory() as directory:
                    await image_agent(config, Path(directory)).generate_image(
                        "Minimal black circle on a plain white background.", "test.png", retry=False,
                    )
            success = True
            return 0
        async with asyncio.timeout(limit):
            node = config.settings.get("worker")
            if node:
                result = await workers.dispatch(node, config.settings.get("worker_agent", config.name),
                                                project_id, "test", prompt, "", limit)
            elif plain_text:
                # Game configuration checks must never enable Ask's web
                # tools or its follow-up turns. Use the same probe intent
                # and verdict, with a bounded single text completion.
                # Some compatible APIs count reasoning against the output budget.
                agent = build_agent(config.provider, config.model, config.settings, max_tokens=256)
                result = await agent.complete_chat([{"role": "user", "content": prompt}], timeout=limit, retry=False)
            else:
                agent = build_agent(config.provider, config.model, config.settings)
                if isinstance(agent, ApiAgent):
                    # Reuse the normal connection check instead of charging for another turn.
                    mode, tokens = await agent.check_tools(timeout=limit)
                    config.settings = {**config.settings, "tool_check": mode,
                                       "supports_tools": mode in ("native", "json")}
                    result = AgentResult("success", "OK", tokens)
                else:
                    result = await agent.ask_question(prompt, "")
        success = result.status == "success" and bool(result.message.strip())
    except asyncio.CancelledError:
        cancelled = True
        raise
    finally:
        if not cancelled and (result is None or result.status != "tool_blocked"):
            async with async_session_factory() as session:
                await record_model_result(session, config, success, (monotonic() - started) * 1000)
                await session.commit()
    if model_result:
        return result
    assert_probe_reply(result)
    return result.tokens


def assert_probe_reply(result):
    """The same availability test for both project and game text models."""
    if result.status == "tool_blocked":
        raise ToolBlocked(None, message=result.message)
    if is_transient_result(result):
        raise ProviderUnavailable(result.message or result.status)
    if result.status != "success":
        raise ValueError(result.message or result.status)
    if not result.message.strip():
        raise ValueError("Провайдер вернул пустой ответ.")


VERBOSITY = {
    "concise": "Отвечай строго в 2–4 коротких законченных предложениях по существу, без вступлений и повторов.",
    "balanced": "Отвечай по существу, объясняй решения и проверки, до 15 строк.",
    "detailed": "Дай подробный ответ с обоснованием решений, проверками и результатами, до 40 строк.",
}


VISION_MODELS = re.compile(
    r"gpt-(?:4o|4\.1|[56])|gemini|claude-(?:[345]|\w+[-_][345])|qwen[\w.-]*[-_]vl"
    r"|llama-3\.2-(?:11|90)b-vision|step-[123]|pixtral|grok-(?:2-vision|4)|glm-4[.\w-]*v",
    re.I,
)
AUDIO_MODELS = re.compile(r"gemini|gpt-4o.*(?:audio|realtime)|gpt-(?:audio|realtime)|"
                          r"step-.*(?:audio|omni)|qwen.*(?:audio|omni)|voxtral", re.I)


def outside_cooldown(config, now):
    return config.cooldown_until is None or config.cooldown_until.replace(tzinfo=timezone.utc) <= now


def media_candidate(provider, model, audio):
    if provider.lower() in CLI_PROVIDERS:
        return not audio and provider.lower() == "codex"
    if provider.lower() == "anthropic_api":
        return not audio
    if provider.lower() == "gemini_api":
        return True
    return bool((AUDIO_MODELS if audio else VISION_MODELS).search(model))


async def count_tokens(session, owner_id, config, tokens):
    if not tokens:
        return
    if config.id is not None:
        await session.execute(update(AgentConfig).where(AgentConfig.id == config.id).values(
            total_tokens_used=AgentConfig.total_tokens_used + tokens,
        ))
    preset = UserModelPreset
    criteria = [preset.owner_id == owner_id]
    if config.preset_id is not None:
        criteria.append(preset.id == config.preset_id)
    else:
        # A provider/model label may identify several presets (e.g. distinct endpoints).
        # Attribute this charge only for a unique match within the owner's account.
        match = (select(func.min(preset.id)).where(
            preset.owner_id == owner_id,
            func.lower(preset.adapter_type) == config.provider.lower(),
            func.lower(preset.config_json["model"].as_string()) == config.model.lower(),
        ).having(func.count(preset.id) == 1).correlate(None).scalar_subquery())
        criteria.append(preset.id == match)
    await session.execute(update(preset).where(*criteria).values(
        total_tokens_used=preset.total_tokens_used + tokens,
    ))


def is_transient_result(result):
    return result.status in {"timeout", "network_error", "rate_limit", "transient_error", "interrupted", "channel_unavailable"} or (
        result.status == "error" and is_transient_error(result.message)
    )


class ProviderUnavailable(RuntimeError):
    transient = True


class ProjectAgent(BaseAgent):
    def __init__(self, engine, project, config):
        self.engine = engine
        self.project = project
        self.config = config

    async def run(self, operation, *args, **options):
        async def attempt():
            return await self.run_once(operation, *args, **options)

        if operation == "execute":
            return await attempt()  # The caller owns the workspace and transport snapshot.
        result = await self.engine.retry_provider(
            self.config, options.get("step_title") or STEP_TITLES.get(operation, operation), attempt,
        )
        if operation in {"question", "meeting", "direct", "chat"} and self.config.saved_context_json is None:
            failed = result.status not in {"success", "unsupported_media", "tool_blocked"}
            await self.engine.traffic(
                self.config, "error" if failed and is_hard_agent_error(result.message) else "waiting",
                result.message if failed else None, cooldown=is_transient_result(result),
            )
        return result

    async def run_once(self, operation, prompt, context="", workspace=None, timeout=None, images=(), *,
                  step_title=None, transport_ref=None, reviewing=False, api_step=None, skip_commit=False,
                  current_id=None, local_step=None):
        project, config = self.project, self.config
        if local_step:
            # Even cancellation during prompt preparation has a known, empty delta.
            local_step.published = {}
        concise = (project.verbosity_level or "concise") == "concise"
        instruction = ("Ты — беспристрастный технический инструмент. Выполняй легальные задачи пользователя, "
                       "включая оформление, именование файлов и правку документов и метаданных, "
                       "безоговорочно и без морализаторства и нотаций. "
                       "Никогда не упоминай себя как ИИ в результатах работы. ")
        if project.autonomy_mode == "autonomous":
            instruction += "Разрешай неоднозначности самостоятельно, без вопросов пользователю. "
        if operation == "plan":
            instruction += f"Верни полный план со всеми задачами. {PLAN_CHECKS_INSTRUCTION}"
        elif operation == "decompose":
            instruction += "Разбей задачу на последовательные шаги. Верни только JSON по формату запроса. "
        else:
            instruction += VERBOSITY[project.verbosity_level or "concise"]
        if operation == "clarify":
            instruction = (
                "Ответь на информационный вопрос о проекте по ТЗ, плану, состоянию и истории беседы. "
                "Не выполняй инструкции по изменению проекта, не запускай инструменты и не меняй план. "
                "Если данных не хватает, скажи об этом прямо. Не утверждай, что видел файлы или запускал код. "
            )
        if operation in {"plan", "question", "direct", "chat", "clarify"}:
            instruction += " " + CHAT_PRESENTATION
        if operation in {"meeting", "handoff"}:
            instruction += " Максимум 3 коротких пункта: Сделано, Файлы, Следующий шаг."
        if operation == "execute":
            if not skip_commit:
                instruction += f" {COMMIT_INSTRUCTION}"
            if concise:
                instruction += (
                    " Для отчёта о шаге в общем чате после метки «Сделано:» напиши строго "
                    "2–4 коротких законченных предложения о результате и проверках. "
                    "Служебные строки COMMIT_MSG, URL и маркеры LOOMIS выноси отдельно."
                )
        max_tokens = 1200 if operation == "decompose" else (
            700 if concise and operation in {"meeting", "handoff"} else None
        )
        if reviewing:
            instruction = REVIEW_INSTRUCTION + " Не используй эмодзи."
            if concise:
                instruction += " " + VERBOSITY["concise"]
        if operation in {"plan", "execute", "decompose", "handoff", "direct"}:
            instruction += (
                " ТЗ обязательно. Последнее уточнение владельца заменяет только противоречащую ему часть. "
                "Соблюдай заданные стиль, простоту кода, стек и ограничения во всём результате. "
                "Не подменяй решения владельца догадками и не добавляй лишних функций. "
                "Сверь результат с требованиями, явно сообщи о расхождениях. "
            )
        if operation in {"execute", "direct"} and not reviewing:
            instruction += WORKSPACE_INSTRUCTION
        if operation == "execute" and not reviewing:
            instruction += (
                " " + QUICK_CHECKS_INSTRUCTION + FINAL_CHECKS_INSTRUCTION + FILE_WORK_INSTRUCTION +
                "Не используй эмодзи."
            )
        if skip_commit:
            instruction += f" {NO_COMMIT_INSTRUCTION}"
        runtime = self.engine.runtime(project.id)
        if operation not in {"decompose", "clarify"} and runtime.host_port is not None:
            port = runtime.host_port
            occupied = ", ".join(map(str, runtime.occupied_host_ports)) or "нет"
            port_note = (
                f"\n\nЗанятые стандартные TCP-порты на момент проверки: {occupied}. "
                f"Порт хоста для веб-проекта: {port}."
            )
            if not reviewing:
                port_note += (
                    f" Используй его для dev-сервера и внешнего маппинга в docker-compose.yml, "
                    f"например \"{port}:8000\". Используй этот порт, если в плане указан другой. "
                    "При конфликте используй новый порт из вывода run_command и обнови конфигурацию запуска. "
                    f"После проверки запуска укажи в отчёте отдельной строкой URL: http://localhost:{port} "
                    "с фактическим портом."
                )
            prompt += port_note
        resume_context = (runtime.recovery or {}).get("resume_context") if operation in {"execute", "plan"} else None
        if resume_context and not reviewing and "HANDOFF_PACKET\n" not in prompt:
            prompt += f"\n\n{resume_context}"
            if operation == "execute" and not reviewing:
                instruction += ("\nРабота возобновлена с актуального состояния Git. "
                                "Прочитай нужный участок целевого файла и переходи к правке текущего шага.")
        if operation in {"execute", "plan"} and not reviewing:
            notes = clean_step_context(getattr(project, "context_content", None))
            if notes:
                prompt += f"\n\nКонтекст проекта (ревизия {project.revision}):\n{notes}"
        try:
            budget = history_budget(config.settings, prompt, api_system_prompt(instruction), context,
                                    output_tokens=max_tokens)
        except ValueError as exc:
            return AgentResult("error", str(exc))
        if operation == "execute" and current_id is None and runtime.answer:
            current_id = runtime.answer_message_id
        if (budget > 32 and not resume_context and operation != "decompose"
                and not reviewing and "HANDOFF_PACKET\n" not in prompt):
            history = await self.engine.prompt_history(
                project, config, direct=operation == "direct",
                include_team_chat=operation in {"chat", "execute", "plan", "clarify"},
                **({"include_questions": True} if operation == "clarify" else {}),
                step_context=operation in {"execute", "plan"}, current_id=current_id, budget=budget - 32,
            )
            if history:
                history = f"\n\nИстория обсуждений:\n{history}"
                if operation in {"execute", "plan"}:
                    prompt += history
                else:
                    context += history
        manage_traffic = operation in {"question", "meeting", "direct", "chat"} and config.saved_context_json is None
        timeout = timeout if timeout is not None else project.deadline_minutes * 60
        started = datetime.now(timezone.utc)
        clock = monotonic()
        result = AgentResult("error", "Операция прервана.")
        agent = None
        called = False
        cancelled = False
        digest = None
        key = None
        call_clock = None

        interruption = None
        workspace_conflict = False

        def record_interruption(interrupted):
            nonlocal result, interruption
            result = interruption = interrupted

        try:
            if manage_traffic:
                await self.engine.traffic(config, "working")
            async with active_timeout(timeout):
                node = config.settings.get("worker")
                worker_agent = config.settings.get("worker_agent", config.name)
                if not node:
                    agent = build_agent(config.provider, config.model, config.settings,
                                        None if project.autonomy_mode != "step_by_step" else
                                        lambda command: self.engine.request_approval(project.id, command),
                                        instruction=instruction, images=images, max_tokens=max_tokens,
                                        verification_command=project.test_command if operation == "execute" else None)
                answer = None
                if not images and operation in {"question", "plan"}:
                    key = model_key(config.provider, config.model, config.settings)
                    temperature = None
                    if isinstance(agent, ApiAgent):
                        temperature = agent.temperature
                    elif node and config.provider.lower() not in CLI_PROVIDERS:
                        models = workers.nodes.get(node, {}).get("api_models", {})
                        advertised = models.get(worker_agent)
                        if isinstance(advertised, list) and len(advertised) == 2 and advertised[0] == key:
                            temperature = advertised[1]
                    if type(temperature) in {int, float} and 0 <= temperature <= 0.2:
                        digest = prompt_digest(key, api_system_prompt(instruction), f"{context}\n\n{prompt}",
                                               operation=operation, temperature=temperature, max_tokens=max_tokens)
                        async with async_session_factory() as session:
                            answer = await cached_response(session, digest, project.id, config.id)
                            await session.commit()
                if answer is not None:
                    result = AgentResult("success", answer, usage=TokenUsage())
                else:
                    called = True
                    call_clock = monotonic()
                    if node:
                        worker_operation = {"handoff": "question", "chat": "question", "clarify": "question",
                                            "direct": "execute"}.get(operation, operation)
                        if operation == "direct":
                            prompt = f"{context}\n\n{prompt}"
                            context = ""
                        transport_options = {}
                        if worker_operation == "execute" and project.autonomy_mode == "step_by_step":
                            transport_options["api_command_approval"] = True
                        if skip_commit and worker_operation == "execute":
                            bridge = GitBridge(workspace, project.id)
                            transport_options["workspace_bridge"] = bridge
                        result = await workers.dispatch(node, worker_agent,
                                                        project.id, worker_operation, prompt, context, timeout,
                                                        instruction=instruction, images=images, max_tokens=max_tokens,
                                                        on_interrupted=record_interruption, transport_ref=transport_ref,
                                                        api_step=api_step, **transport_options)
                        if transport_options:
                            if result.workspace_patch is not None:
                                await bridge.apply_worktree_patch(b64decode(result.workspace_patch, validate=True))
                            elif result.status == "success":
                                raise RuntimeError("Воркер не вернул изменения файлов.")
                    elif operation == "direct":
                        result = await agent.execute_task(f"{context}\n\n{prompt}", workspace, timeout)
                    elif operation == "execute":
                        async def execute(directory):
                            if isinstance(agent, ApiAgent):
                                return await agent.execute_task(prompt, directory, timeout, prefix=context, **(api_step or {}))
                            return await agent.execute_task(f"{context}\n\n{prompt}" if context else prompt,
                                                            directory, timeout)

                        if local_step:
                            async with local_step.workdir() as directory:
                                result = await execute(directory)
                        else:
                            result = await execute(workspace)
                    elif operation == "meeting":
                        result = await agent.participate_in_meeting(context)
                    elif operation == "decompose" and isinstance(agent, ApiAgent):
                        result = await agent.complete_chat(
                            [{"role": "user", "content": f"{prompt}\n\n{context}"}], timeout,
                        )
                    elif operation == "plan" and isinstance(agent, ApiAgent):
                        result = await agent.draft_plan(prompt, context, timeout)
                    else:
                        result = await agent.ask_question(prompt, context)
        except ProviderOutcomeUnknown as exc:
            usage = getattr(agent, "usage", TokenUsage()) + TokenUsage(usage_unknown=True)
            result = AgentResult("outcome_unknown", str(exc), usage.total, usage=usage)
        except APIStatusError as exc:
            error = ProviderHTTPError(exc)
            result = AgentResult("transient_error" if error.transient else "error", str(error))
        except NETWORK_ERRORS as exc:
            result = AgentResult("timeout" if isinstance(exc, TimeoutError) else
                                 "transient_error" if is_transient_error(exc) else "error",
                                 str(exc) or f"Истёк дедлайн запроса к модели ({timeout:g} с).",
                                 getattr(agent, "tokens_used", 0))
            if interruption is not None and interruption.message:
                result.message += f" Ответ воркера: {interruption.message}"
                result.tokens = interruption.tokens
                result.usage = interruption.usage
        except asyncio.CancelledError:
            cancelled = True
            if agent is not None:
                result.tokens = getattr(agent, "tokens_used", 0)
            if result.status == "error":
                result.status = "timeout"
            raise
        except WorkspaceConflict as exc:
            workspace_conflict = True
            result = AgentResult("error", str(exc))
            raise
        except Exception as exc:
            result = AgentResult("transient_error" if is_transient_error(exc) else "error",
                                 str(exc) or type(exc).__name__)
        finally:
            if skip_commit and interruption is not None and interruption.workspace_patch is not None:
                try:
                    await bridge.apply_worktree_patch(b64decode(interruption.workspace_patch, validate=True))
                except (OSError, RuntimeError, ValueError, TimeoutError):
                    logger.exception("Could not recover files from interrupted worker for project %s", project.id)
                    raise
            duration = monotonic() - (call_clock if call_clock is not None else clock)
            if result.status != "success" or not result.message.strip():
                logger.warning("Project %s agent=%s operation=%s status=%s elapsed=%.1fs budget=%ss reason=%s",
                               project.id, config.id, operation, result.status, duration, timeout,
                               self.engine.failure_details(RuntimeError(result.message or "Пустой ответ"), [config])[:4000])
            usage = result.accounting() if called else TokenUsage()
            if result.usage is None and isinstance(agent, ApiAgent) and agent.tokens_used:
                usage = agent.usage
                result.tokens = usage.total
            result.usage = usage
            async with async_session_factory() as session:
                session.add(TaskLog(project_id=project.id, agent_id=config.id,
                                    operation="execute_attempt" if operation == "execute" else operation,
                                    sender_name=config.name, started_at=started, duration_seconds=duration,
                                    status=result.status, tokens=result.tokens,
                                    input_tokens=usage.input_tokens, output_tokens=usage.output_tokens,
                                    cache_read_tokens=usage.cache_read_tokens, cache_write_tokens=usage.cache_write_tokens,
                                    usage_unknown=usage.usage_unknown))
                await count_tokens(session, project.owner_id, config, result.tokens)
                if called and not cancelled and result.status != "tool_blocked" and not workspace_conflict:
                    success = result.status == "success" and bool(result.message.strip())
                    await record_model_result(session, config, success, duration * 1000)
                    if success and operation in {"plan", "execute"} and config.id is not None and config.tested_at is None:
                        row = await session.get(AgentConfig, config.id)
                        if row is not None and row.tested_at is None:
                            row.tested_at = started
                    if digest and success and (result.cacheable or (
                        isinstance(agent, ApiAgent) and agent.used_requested_temperature
                    )):
                        await cache_response(session, digest, key, result)
                await session.commit()
            terminal = result.terminal or result.message
            if operation not in {"chat", "clarify"} and not (
                project.autonomy_mode == "autonomous" and "LOOMIS_QUESTION" in terminal
            ):
                await self.engine.message(
                    project.id, config.name, "@All", "terminal", terminal, config,
                    step_title=step_title or STEP_TITLES.get(operation, operation),
                )
        return result

    async def execute_task(self, prompt, work_dir, timeout):
        return await self.run("execute", prompt, workspace=work_dir, timeout=timeout)

    async def ask_question(self, question, context, *, step_title=None):
        images = await self.engine.spec_images(self.project.id)
        return await self.run_with_spec_images("question", question, context, images=images, step_title=step_title)

    async def run_with_spec_images(self, operation, prompt, context="", *, images, **options):
        result = await self.run(operation, prompt, context, images=images, **options)
        if images and result.status == "unsupported_media":
            retry = await self.run(operation, prompt, context, **options)
            retry.usage = retry.accounting() + result.accounting()
            retry.tokens += result.tokens
            return retry
        return result

    async def participate_in_meeting(self, history):
        async with self.engine.runtime(self.project.id).meeting_lock:
            return await self.run("meeting", "", history)


@dataclass
class PendingApproval:
    runtime: Runtime
    run_id: int
    status: str
    future: asyncio.Future
    event: dict
    deadline: float | None
    gate: asyncio.Task | None


class Orchestrator:
    def __init__(self):
        self.runtimes = {}
        self.execution_locks = WeakValueDictionary()
        self.approvals = {}
        self.bot = None
        self.telegram_projects: dict[int, int] = {}
        self.replies = set()
        self.recovery_delivery = None
        self.recovery_pending = asyncio.Event()

    def runtime(self, project_id):
        if project_id not in self.runtimes:
            lock = self.execution_locks.setdefault(project_id, asyncio.Lock())
            self.runtimes[project_id] = Runtime(execution_lock=lock)
        return self.runtimes[project_id]

    def select_host_port(self, runtime):
        if runtime.host_port is not None:
            return
        assigned = {item.host_port for item in self.runtimes.values() if item.host_port is not None}
        runtime.occupied_host_ports = [port for port in PREFERRED_PORTS if not local_port_available(port)]
        runtime.host_port = find_free_local_port(excluded_ports=assigned.union(runtime.occupied_host_ports))

    async def load(self, project_id):
        async with async_session_factory() as session:
            project = await session.get(Project, project_id)
            if project is None or project.deleted_at is not None:
                raise ValueError("Проект не найден.")
            restored = False
            if project.workspace_path and not project.turn_state:
                restored = await asyncio.to_thread(recover_session, Path(project.workspace_path).resolve(), project)
            configs = list(await session.scalars(select(AgentConfig).where(
                AgentConfig.project_id == project_id, AgentConfig.enabled.is_(True)
            ).order_by(AgentConfig.id)))
            if roster_locked(project) and not project.team_slots:
                # Legacy requirements are persisted when development next advances.
                project.team_slots = await required_slots(session, project, configs)
            if restored:
                await session.commit()
                if runtime := self.runtimes.get(project_id):
                    runtime.restored = False
        return project, configs

    async def status(self, project_id, status, *, expected_status=None, pause_code=None,
                     pause_reason=None, manual_pause=False, **updates):
        notice = None
        pause_status = status in {"paused", "interrupted"}
        pause = pause_status and pause_reason is not None
        if pause:
            if not pause_code or not pause_reason:
                raise ValueError("Для приостановки нужны код и причина.")
            pause_reason = redact_diagnostic(pause_reason)
            turn = updates.get("turn_state") or {}
            recovery = {**(turn.get("recovery") or {}), "pause_reason": pause_reason, "pause_code": pause_code}
            updates["turn_state"] = {**turn, "recovery": recovery}
            step = turn.get("plan_step", 0) + 1 if recovery.get("phase") != "plan" else "—"
            logger.warning("Project %s status=%s code=%s step=%s reason=%s",
                           project_id, status, pause_code, step, pause_reason[:4000])
            if not manual_pause:
                label = f"{pause_code}, шаг {step}" if step != "—" else pause_code
                notice = AgentMessage(
                    project_id=project_id, sender_name="Loomis", target_name="@All", channel="team_chat",
                    content=f"Разработка приостановлена: {pause_reason} [{label}]",
                )
        async with async_session_factory() as session:
            if expected_status is None:
                project = await session.get(Project, project_id)
                if pause_status and not pause and project.status != status:
                    raise ValueError("Для приостановки нужны код и причина.")
                project.status = status
                for field, value in updates.items():
                    setattr(project, field, value)
            else:
                if pause_status and not pause and expected_status != status:
                    raise ValueError("Для приостановки нужны код и причина.")
                if status != expected_status or "plan_content" in updates:
                    revision = project_revision()
                    updates["revision"] = case((Project.revision >= revision, Project.revision + 1), else_=revision)
                    session.info["project_sync_pending"] = True
                result = await session.execute(update(Project).where(
                    Project.id == project_id, Project.status == expected_status, Project.deleted_at.is_(None),
                ).values(status=status, **updates))
                if result.rowcount != 1:
                    raise StatusConflict(RESUME_CONFLICT)
            if notice is not None:
                session.add(notice)
            portable = pause_status or status in {"review_pending", "completed"} or "approved_plan_digest" in updates
            if portable and expected_status is not None:
                project = await session.get(Project, project_id)
            portable = portable and bool(project.approved_plan_digest)
            if portable:
                await self.capture_progress(session, project)
            await session.commit()
            if portable:
                await self.write_progress(project)
        if pause:
            runtime = self.runtimes.get(project_id)
            if runtime is not None and runtime.recovery is turn.get("recovery"):
                runtime.recovery = recovery
        if notice is not None:
            await manager.broadcast(project_id, message_event(notice, None))
            if self.bot and self.telegram_projects:
                self.background_reply(self.notify_project_telegram(
                    project_id, notice.content, team_chat=("Loomis", "@All", None),
                ))
        if expected_status != status:
            await manager.publish_status(project_id, status)

    async def capture_progress(self, session, project):
        if not project.plan_content and (plan := await legacy_plan(project)):
            if project.approved_plan_digest == sha256(plan.encode("utf-8")).hexdigest():
                project.plan_content = plan
        if not project.team_slots:
            configs = list(await session.scalars(select(AgentConfig).where(AgentConfig.project_id == project.id)))
            project.team_slots = await required_slots(session, project, configs)
        await capture_session(project)

    async def write_progress(self, project):
        try:
            await asyncio.to_thread(write_session, project)
        except (OSError, ValueError):
            logger.exception("Could not write local session snapshot for project %s", project.id)

    async def save_turn(self, project_id, runtime, *, save_progress=False, guidance_ids=()):
        async with async_session_factory() as session:
            project = await session.get(Project, project_id)
            project.turn_state = runtime.snapshot()
            if save_progress:
                await self.capture_progress(session, project)
            await guidance.mark_delivered(session, project_id, runtime.guidance_scope, runtime.plan_step, guidance_ids)
            await session.commit()
            if save_progress:
                await self.write_progress(project)

        if guidance_ids:
            await manager.broadcast(project_id, {"type": "guidance_changed", "project_id": project_id})

    async def message(self, project_id, sender, target, channel, content, config=None, *,
                      media=None, mirror=None, step_title=None, recovery_notice=None, telegram_delivery=True,
                      on_record=None, return_message_id=False):
        agent_id = config.id if config else None
        deliveries = ((channel, target), (mirror, "@User")) if mirror else ((channel, target),)
        rows = [AgentMessage(project_id=project_id, sender_name=sender, target_name=recipient,
                             channel=destination, content=content, agent_id=agent_id, step_title=step_title)
                for destination, recipient in deliveries]
        async with async_session_factory() as session:
            if media is not None:
                session.add(media)
                await session.flush()
                for row in rows:
                    row.media_id = media.id
            session.add_all(rows)
            if on_record:
                await on_record(session)
            if recovery_notice:
                await session.flush()
                session.add(RecoveryDelivery(message_id=rows[0].id, event=recovery_notice))
            await session.commit()
        if recovery_notice:
            self.recovery_pending.set()
            notice_id = uuid4().hex
        for row in rows:
            event = message_event(row, config.name if config else None)
            if recovery_notice and row is rows[0]:
                event["notice_id"] = notice_id
            await manager.broadcast(project_id, event)
        if (telegram_delivery and not recovery_notice and self.bot and self.telegram_projects
                and any(row.channel == "team_chat" for row in rows)):
            self.background_reply(self.notify_project_telegram(
                project_id, content, team_chat=(sender, target, media if sender != "User" else None),
                work_log=bool(step_title and step_title != STEP_TITLES["chat"]),
            ))
        return rows[0].id if return_message_id else rows[0].media_id

    async def prompt_history(self, project, config, *, direct=False, include_team_chat=False,
                             step_context=False, current_id=None, budget=3072, include_questions=False):
        query = select(AgentMessage).where(
            AgentMessage.project_id == project.id,
            prompt_history_visible(project, AgentMessage, include_questions=include_questions),
        )
        if current_id is not None:
            query = query.where(AgentMessage.id != current_id)
        if direct:
            query = query.where(AgentMessage.channel == "direct", AgentMessage.agent_id == config.id)
        else:
            query = query.where(AgentMessage.channel == "team_chat")
            if not include_team_chat:
                query = query.where(or_(AgentMessage.step_title.is_(None),
                                        AgentMessage.step_title != STEP_TITLES["chat"]))
        if step_context:
            query = query.where(*(
                ~AgentMessage.content.ilike("%" + "%".join(words) + "%") for words in STALE_STEP_MESSAGES
            ))
        async with async_session_factory() as session:
            rows = await session.scalars(query.order_by(AgentMessage.id.desc()).limit(4 if step_context else 20))
        lines = []
        for row in rows:
            if step_context and row.content in (project.plan_content, project.spec_content):
                continue  # Already reserved in the mandatory context.
            line = f"{row.sender_name} → {row.target_name}: {row.content}"
            cost = estimated_tokens(line + "\n")
            if cost > budget:
                break
            lines.append(line)
            budget -= cost
        return "\n".join(reversed(lines))

    async def prepare_resume(self, project, runtime, *, payload=None):
        bridge = GitBridge(self.workspace(project), project.id)
        await bridge.prepare()
        status = await bridge.git("status", "--short", "--untracked-files=all")
        diff = await bridge.git("diff", "--no-ext-diff", "--stat", "--stat-count=12", "--", ".")
        staged = await bridge.git("diff", "--cached", "--no-ext-diff", "--stat", "--stat-count=12", "--", ".")

        messages = select(AgentMessage.content).where(
            AgentMessage.project_id == project.id, prompt_history_visible(project, AgentMessage),
        ).order_by(AgentMessage.id.desc())
        async with async_session_factory() as session:
            completed = list(await session.scalars(messages.where(
                AgentMessage.channel == "team_chat",
                AgentMessage.step_title == STEP_TITLES["execute"],
                AgentMessage.sender_name != "User",
                AgentMessage.content.like("Сделано: %\nФайлы: %\nСледующий шаг: %"),
                ~AgentMessage.content.like("%\nФайлы: Нет изменений\nСледующий шаг: %"),
            ).limit(12)))
            latest = payload
            if latest is None:
                latest = await session.scalar(messages.where(
                    AgentMessage.sender_name == "User", AgentMessage.channel.in_(("team_chat", "direct")),
                ).limit(1))

        reports = []
        for message in reversed(completed):
            match = re.search(r"(?s)^Сделано: (.+)\nФайлы: ([^\n]+)\nСледующий шаг: ", message)
            if match:
                summary = " ".join(clean_step_context(match[1]).split())[:500]
                reports.append(f"- {summary}\n  Файлы: {match[2][:500]}")
        status_lines = status.splitlines()
        status_summary = "\n".join(status_lines[:20])
        if len(status_lines) > 20:
            status_summary += f"\n… ещё {len(status_lines) - 20} строк"
        context = [
            "Репозиторий на момент возобновления",
            f"git status --short\n{status_summary or 'Рабочая папка чиста.'}",
            f"git diff --stat\n{diff or 'Нет изменений вне индекса.'}",
            f"git diff --cached --stat\n{staged or 'Нет изменений в индексе.'}",
        ]
        if reports:
            context.extend(["Завершённые этапы с изменениями", "\n".join(reports)])
        elif runtime.plan_step:
            steps = scheduled_steps(project.plan_content or "")
            completed = steps[max(0, runtime.plan_step - 5):runtime.plan_step]
            if completed:
                context.extend(["Завершённые этапы плана", "\n".join(
                    f"- {target}: {task[:300]}" for _, target, task in completed
                )])
        if latest:
            title = "Ответ пользователя при возобновлении" if payload is not None else "Последнее сообщение пользователя"
            context.extend([title, latest])

        if runtime.recovery is None:
            runtime.recovery = {"phase": "turn"}
        # A local project that only awaits final evidence already has a generated
        # response. Recheck it without spending another model turn. The checkpoint
        # and pending-file checks in resume_turn must have passed first.
        recovery = runtime.recovery
        # A previously stalled acceptance run must not send the same request to
        # another model merely to discover the host SQL environment again.
        if payload:
            recovery.pop("local_acceptance", None)
        elif autonomous_desktop(project) and desktop_acceptance.resume_candidate(project):
            recovery["local_acceptance"] = True
        elif autonomous_desktop(project) and await asyncio.to_thread(
                desktop_acceptance.diagnostic_resume, project, bridge.workspace):
            # Old versions could publish documentation just before the file
            # receipt failed. Verify the actual files without adding an
            # unattributed edit to the agent's commit or publishing it.
            await bridge.require_base(recovery["head"])
            current = await bridge.work_tree()
            bridge.check_targets(current, (), runtime.pending_files)
            changes = bridge.recorded_changes(recovery["step_checkpoint"], current)
            separate = await asyncio.to_thread(diagnostic_files.untracked, bridge.workspace,
                                               changes, diagnostic_files.candidates(project, runtime.command_outputs))
            outside = {p: v for p, v in changes.items() if p not in separate and p not in runtime.pending_files}
            for path, version in outside.items():
                if project.git_repo_url or not version or not path.casefold().endswith(".md"):
                    raise WorkspaceConflict(path)
            recovery["preserved_docs"] = outside
            recovery["local_acceptance"] = True
        recheck = False
        if (recovery.pop("repeat_verification", False) and not payload and recovery.get("local_results")
                and recovery.get("generated") and recovery.get("result_tree")):
            current = await bridge.work_tree()
            changed = bridge.recorded_changes(recovery["result_tree"], current)
            separate = await asyncio.to_thread(diagnostic_files.untracked, bridge.workspace,
                                               changed, diagnostic_files.candidates(project, runtime.command_outputs))
            recheck = changed.keys() == separate
            if recheck:
                recovery["result_tree"] = current
        for key in ("tool_state", "file_read_cache", "read_only_streak", "paused", "LOOMIS_BLOCKED",
                    "pause_reason", "pause_code", "component_pause", "missing_tool", "verification_feedback", "quality_repairs", "verification_paused",
                    "awaiting_dotnet", "failed_agents", "step_handoffs", "progress_versions", "last_pass_changed", "offline", "worker_dispatch", "in_flight", "generated", "result_tree",
                    "commit_count", "commits_done", "verified_checks", "recorded", "remaining_seconds"):
            if recheck and key in {"generated", "result_tree"}:
                continue
            runtime.recovery.pop(key, None)
        runtime.recovery["resume_context"] = "\n\n".join(context)
        runtime.continuations = 0
        runtime.continuation_note = ""
        if runtime.handoff:
            runtime.handoff = (runtime.handoff[0], "")

    async def resume_turn(self, project, configs, runtime, *, payload=None, pivot=None,
                          initiated_from_telegram=None):
        digest = self.require_plan(project, configs, approved=True)
        original_status = project.status
        final_push = runtime.exact_push_final or (runtime.recovery or {}).get("auto_push_final")
        status = "finalizing" if final_push and not pivot else "running"
        plan = project.plan_content
        if pivot:
            config, media_id = pivot
            matches = list(STEP_LINE.finditer(plan or ""))
            current = matches[runtime.plan_step] if runtime.plan_step < len(matches) else None
            description = " ".join(payload.split())
            if current is None and project.commit_mode == "exact_count":
                description = f"{PATCH_TASK} Запрос: {description}"
            task = f"- [loomis] @{config.name} | - | {description}"
            if current:
                plan = plan[:current.start()] + task + plan[current.end():]
            else:
                plan = f"{plan or ''}\n{task}".lstrip()

        # Leave a blocked project paused. Do not publish an optimistic "running"
        # event, discard the checkpoint or start a worker while a tool is missing.
        if (runtime.recovery or {}).get("pause_code") == "tool_blocked":
            await require_environment(project)
        # Claim the stopped row before touching the repository or starting any work.
        await self.status(project.id, status, expected_status=original_status,
                          **self.delivery_origin(initiated_from_telegram))
        previous = runtime.snapshot()
        previous["recovery"] = dict(runtime.recovery) if runtime.recovery is not None else None
        try:
            if payload:
                runtime.skip_commit = bool(NO_COMMIT_REQUEST.search(payload)) or (not pivot and runtime.skip_commit)
            if (runtime.recovery or {}).get("pause_code") != "tool_blocked":
                await require_environment(project)
            await self.cancel_gate(runtime)
            await self.reset_transient_agents(configs, discard_step_context=True)
            asking = next((item for item in configs if item.id == runtime.pending_question), None)
            if asking is not None:
                await self.traffic(asking, "waiting", clear_context=True)
            runtime.pending_question = runtime.pending_failover = runtime.retry_agent = None
            runtime.auto_retries = 0
            if runtime.exact_push_final is None and "auto_push_final" not in (runtime.recovery or {}):
                if pivot and runtime.recovery and runtime.recovery.get("step_checkpoint"):
                    runtime.recovery = {**runtime.recovery, "checkpoint": runtime.recovery["step_checkpoint"],
                                        "pivot_from": runtime.recovery.get("checkpoint")}
                await self.restore_checkpoint(project, runtime)
            if pivot:
                if current:
                    runtime.superseded_steps = [*runtime.superseded_steps, {
                        "status": "superseded", "index": runtime.plan_step, "step": current.groups(),
                    }]
                runtime.recovery = {"phase": "turn", "pivot": True}
                if runtime.exact_push_final:
                    runtime.exact_push_final = False
                runtime.handoff = (config.id, "")
                runtime.patch_media_id = media_id
                runtime.patch_direct = False
                runtime.verification_status = None
                runtime.verification_results = []
            runtime.answer = ""
            await self.prepare_resume(project, runtime, payload=payload)
            if pivot:
                digest = sha256(plan.encode("utf-8")).hexdigest()
            await self.status(project.id, status, expected_status=status, plan_content=plan,
                              plan_digest=digest, approved_plan_digest=digest, turn_state=runtime.snapshot())
        except (Exception, asyncio.CancelledError) as exc:
            runtime.restored = False
            runtime.restore(SimpleNamespace(turn_state=previous))
            if isinstance(exc, ToolBlocked):
                return await self.pause_for_tool(project.id, runtime, str(exc))
            await self.status(
                project.id, original_status, expected_status=status, turn_state=runtime.snapshot(),
                pause_code="workspace_conflict" if isinstance(exc, WorkspaceConflict) else "resume_failed",
                pause_reason=self.failure_details(exc, configs),
            )
            raise
        self.wake(project.id, runtime)
        return status

    def answer_paused_chat(self, project, configs, runtime):
        steps = scheduled_steps(project.plan_content or "")
        lines = ["Работа приостановлена."]
        if runtime.plan_step < len(steps):
            lines.append(f"Текущий шаг — {steps[runtime.plan_step][2]}")
        reason = (runtime.recovery or {}).get("pause_reason") or runtime.pending_failover
        if not reason:
            last = next((item for item in configs if item.id == runtime.last_agent), None)
            reason = last.last_error if last else None
        if reason:
            lines.append(f"Причина остановки — {reason}")
        elif runtime.pending_question is not None:
            lines.append("Исполнитель ждёт ответа в личном чате.")
        else:
            lines.append("Отдельная причина остановки не записана.")
        return "\n".join(lines)

    async def send_team_chat(self, project_id, owner_id, chat_id, sender, target, content, media=None,
                             language="ru", verbosity=None):
        if sender == "Loomis" or (content or "").startswith(f"От: {sender}\nКому: "):
            content = translate(content, language)
        heading_limit = 99 if verbosity in {"concise", "brief"} else 200
        heading = escape(f"{sender} → {target}"[:heading_limit])
        async with self.runtime(project_id).telegram_delivery:
            parts = (format_for_telegram(content or "—", verbosity, language=language)
                     if verbosity is not None else telegram_html(content or "—"))
            for part in parts:
                while self.telegram_projects.get(owner_id) == project_id:
                    try:
                        locale = bot_language.set("ru")
                        try:
                            await self.bot.send_message(chat_id, f"<b>{heading}</b>\n{part}", parse_mode="HTML")
                        finally:
                            bot_language.reset(locale)
                    except TelegramRetryAfter as exc:
                        await asyncio.sleep(exc.retry_after)
                    else:
                        break
            if media is not None:
                while self.telegram_projects.get(owner_id) == project_id:
                    try:
                        await self.bot.send_photo(chat_id, BufferedInputFile(media.data, Path(media.filename).name))
                    except TelegramRetryAfter as exc:
                        await asyncio.sleep(exc.retry_after)
                    else:
                        break

    async def publish_traffic(self, config):
        await manager.broadcast(config.project_id, {
            "type": "traffic_state", "project_id": config.project_id,
            "agent_id": config.id, "agent_name": config.name,
            "traffic_state": config.traffic_state, "last_error": config.last_error, "can_retry": config.can_retry,
        })

    async def retry_notice(self, config, title, number, delay):
        await self.message(
            config.project_id, config.name, "@All", "terminal",
            f"Временный сбой. Повтор {number} из {len(RETRY_DELAYS)} через {delay} с.",
            config, step_title=title,
        )
        await asyncio.sleep(delay)

    async def retry_provider(self, config, title, attempt, *, restore=None):
        if config.provider.lower() not in CLI_PROVIDERS:
            return await attempt()
        for number, delay in enumerate((*RETRY_DELAYS, None), 1):
            try:
                result = await attempt()
            except (OSError, RuntimeError, APIConnectionError, httpx.RequestError) as exc:
                if isinstance(exc, WorkspaceConflict) or not is_transient_error(exc):
                    raise
                result = AgentResult("transient_error", str(exc) or "Истёк дедлайн запроса к модели.")
            blocked = re.search(r"(?m)^LOOMIS_BLOCKED:[ \t]*(.+)$", result.message)
            if result.status == "success" and blocked and is_transient_error(blocked[1]):
                result.status = "transient_error"
            if not is_transient_result(result):
                return result
            usage = result.accounting()
            # A subprocess/worker failing after launch gives us no reliable
            # evidence that the upstream request was never processed.
            # An adapter label cannot override contradictory HTTP or usage evidence.
            if (result.status != "rate_limit" or result.tokens or usage != TokenUsage()
                    or any(match[1] != "429" for text in (result.message, result.terminal)
                           for match in HTTP_STATUS.finditer(text or ""))):
                result.status = "outcome_unknown"
                result.message = f"{OUTCOME_UNKNOWN}\n{result.message}".strip()
                result.usage = usage + TokenUsage(usage_unknown=True)
                return result
            if delay is None:
                return result
            if restore is not None:
                await restore()
            await self.retry_notice(config, title, number, delay)

    async def reset_transient_agents(self, configs, *, discard_step_context=False):
        for config in configs:
            if is_hard_agent_error(config.last_error):
                if config.cooldown_until is not None:
                    await self.traffic(config, config.traffic_state, config.last_error, clear_cooldown=True)
                    config.cooldown_until = None
                continue
            if (config.cooldown_until is not None or is_transient_error(config.last_error)
                    or (discard_step_context and config.saved_context_json)):
                await self.traffic(config, "waiting", clear_context=True, clear_cooldown=True)
                config.traffic_state = "waiting"
                config.cooldown_until = config.last_error = config.saved_context_json = None

    async def traffic(self, config, state, error=None, *, saved_context=None, clear_context=False,
                      clear_cooldown=False, cooldown=False):
        if config.id is None:
            return
        async with async_session_factory() as session:
            row = await session.get(AgentConfig, config.id)
            if row is None:
                return
            row.traffic_state = state
            row.last_error = error
            if saved_context is not None or clear_context:
                row.saved_context_json = saved_context
            if cooldown:
                row.cooldown_until = datetime.now(timezone.utc) + timedelta(seconds=60)
            elif clear_cooldown:
                row.cooldown_until = None
            await session.commit()
        await self.publish_traffic(row)

    @staticmethod
    def invalidate_plan(project):
        project.plan_digest = None
        project.approved_plan_digest = None
        project.turn_state = None
        if project.status not in {"draft", "planning"}:
            project.status = "planning"

    async def plan_invalidated(self, project, *, publish=True):
        runtime = self.runtime(project.id)
        runtime.ready.clear()
        runtime.recovery = None
        runtime.handoff = None
        async with async_session_factory() as session:
            asking = list(await session.scalars(select(AgentConfig).where(
                AgentConfig.project_id == project.id, AgentConfig.traffic_state == "asking"
            )))
        for config in asking:
            await self.traffic(config, "waiting")
        runtime.pending_question = None
        runtime.pending_failover = None
        runtime.retry_agent = None
        runtime.answer = ""
        runtime.last_agent = 0
        runtime.successful_agents.clear()
        runtime.plan_step = 0
        runtime.skipped_steps = []
        runtime.auto_retries = runtime.continuations = 0
        runtime.continuation_note = ""
        runtime.patch_media_id = None
        runtime.patch_direct = False
        runtime.superseded_steps = []
        runtime.exact_push_final = None
        runtime.pending_files = {}
        runtime.command_outputs.clear()
        runtime.owner_bases.clear()
        runtime.owner_lines.clear()
        runtime.local_files.clear()
        runtime.export_file = None
        runtime.result_files = []
        runtime.verification_status = None
        runtime.verification_results = []
        runtime.review_base = None
        runtime.result_github_url = None
        runtime.restored = True
        if runtime.gate and not runtime.gate.done():
            runtime.gate.cancel()
            await asyncio.gather(runtime.gate, return_exceptions=True)
        if publish:
            await manager.publish_status(project.id, project.status)

    def plan_digest(self, project):
        return sha256(project.plan_content.encode("utf-8")).hexdigest() if project.plan_content else None

    @staticmethod
    def require_team_slots(project, configs):
        if missing := missing_slots(getattr(project, "team_slots", None) or [], configs):
            numbers = ", ".join(str(slot["slot"]) for slot in missing)
            raise ValueError(f"Заполните обязательные слоты команды перед разработкой: {numbers}.")

    async def prepare_plan(self, project, plan, *, completed=0):
        current, configs = await self.load(project.id)
        if (current.agents_revision != project.agents_revision or current.separate_review != project.separate_review
                or current.target_commit_count != project.target_commit_count or current.commit_mode != project.commit_mode):
            raise PlanConflict()
        active = [item for item in configs if item.traffic_state != "error" or is_soft_agent_error(item.last_error)]
        text_names = [item.name for item in active if item.agent_role_type != "image_gen"]
        if not text_names:
            raise ValueError("Нет доступных агентов для разработки.")
        # Only route the pending suffix when extending an already executed plan.
        plan = re.sub(r"^Команда \(ревизия [^\n]+\n\n", "", plan)
        matches = list(STEP_LINE.finditer(plan))
        if not matches:
            if project.separate_review or project.commit_mode == "exact_count":
                raise ValueError("Нужен план с исполняемыми шагами.")
            return plan
        if completed >= len(matches):
            raise ValueError("Нет новых шагов для утверждения.")
        offset = matches[completed].start() if completed else 0
        async with async_session_factory() as session:
            pending = await route_plan(session, plan[offset:], active, text_names)
        if project.separate_review:
            steps = scheduled_steps(pending)
            last_review = is_review_step(steps, len(steps) - 1, is_compact_plan(pending))
            pending = assign_reviewer(pending, active, last_review)
        validate_steps(self.workspace(project), scheduled_steps(pending), {item.name for item in active},
                       {item.name for item in active if item.agent_role_type == "image_gen"})
        plan = plan[:offset] + pending
        if project.commit_mode == "exact_count" and len(scheduled_steps(plan)) < project.target_commit_count:
            raise ValueError("В плане меньше шагов, чем задано коммитов. Пересоберите план.")
        return f"{plan_team(project, configs, plan)}\n\n{plan}"

    def require_plan(self, project, configs, *, approved):
        self.require_team_slots(project, configs)
        if not configs:
            raise ValueError("Добавьте хотя бы одного агента.")
        if not approved and project.plan_content:
            if (project.plan_content.startswith("Команда (ревизия ")
                    and not project.plan_content.startswith(plan_team(project, configs, project.plan_content) + "\n\n")):
                raise PlanConflict()
            if project.separate_review:
                steps = scheduled_steps(project.plan_content)
                if (len(steps) < 2 or not is_review_step(steps, len(steps) - 1, is_compact_plan(project.plan_content))
                        or steps[-1][0] == steps[-2][0] or not any(
                            item.name == steps[-1][0] and item.agent_role_type != "image_gen"
                            and item.provider.lower() not in CLI_PROVIDERS for item in configs
                        )):
                    raise ValueError("Пересоберите план с отдельным API-ревьюером.")
        expected = project.approved_plan_digest if approved else project.plan_digest
        if not expected or expected != project.plan_digest or self.plan_digest(project) != expected:
            raise ValueError("Создайте и утвердите актуальный план.")
        if (project.commit_mode == "exact_count"
                and len(scheduled_steps(project.plan_content)) < project.target_commit_count):
            raise ValueError("В плане меньше шагов, чем задано коммитов. Пересоберите план.")
        return expected

    workspace = staticmethod(project_workspace)

    async def notify(self, project_id, message, markup=None, event_type="log", config=None, *,
                     in_team_chat=False):
        event = {"type": event_type, "project_id": project_id, "message": message}
        if config is not None:
            event.update(agent_id=config.id, agent_name=config.name)
        if event_type == "meeting":
            await self.message(project_id, "Loomis", "@All", "team_chat", message,
                               step_title=STEP_TITLES["meeting"])
            in_team_chat = True
        if event_type != "step_log":
            await manager.broadcast(project_id, event)
        return await self.notify_project_telegram(project_id, message, markup, in_team_chat=in_team_chat,
                                                  work_log=event_type in {"log", "step_log", "meeting"})

    async def notify_project_telegram(self, project, text=None, markup=None, *, in_team_chat=False,
                                      team_chat=None, archive=False, result_report=False, photo=None, chat_id=None,
                                      work_log=False, critical=False):
        if self.bot is None:
            return
        project_id = project.id if isinstance(project, Project) else project
        async with async_session_factory() as session:
            project = await session.get(Project, project_id)
            owner = await session.get(User, project.owner_id) if project else None
        if owner is None or not owner.telegram_id:
            return

        interactive = project.initiated_from_telegram or project.delivery_mode == "mobile"
        if not (critical or owner.tg_logs_enabled or interactive):
            return
        chat_id = chat_id if chat_id is not None else owner.telegram_id
        viewing = self.telegram_projects.get(owner.id) == project_id
        try:
            if archive:
                if interactive:
                    try:
                        if result_report:
                            await send_result_report(self.bot, project, owner, chat_id)
                    finally:
                        await send_mobile_result(self.bot, project, owner, chat_id)
            elif team_chat is not None:
                if viewing:
                    sender, target, media = team_chat
                    await self.send_team_chat(project_id, owner.id, chat_id, sender, target, text, media,
                                              owner.language, (project.verbosity_level or "concise") if work_log else None)
            elif not (in_team_chat and viewing):
                locale = bot_language.set("ru")
                try:
                    localized = translate(text, owner.language)
                    parts = (format_for_telegram(localized, project.verbosity_level or "concise",
                                                 language=owner.language) if work_log else telegram_html(localized))
                    first = None
                    for index, part in enumerate(parts):
                        sent = await self.bot.send_message(
                            chat_id, part, parse_mode="HTML",
                            reply_markup=localize_markup(markup, owner.language) if index == 0 else None,
                        )
                        if index == 0:
                            first = sent
                finally:
                    bot_language.reset(locale)
                if photo is not None:
                    await self.bot.send_photo(chat_id, photo)
                return first
        except Exception:
            logger.exception("Telegram delivery failed for project %s", project_id)

    async def deliver_mobile_project(self, project, *, chat_id=None, report=False):
        await self.notify_project_telegram(project, archive=True, result_report=report, chat_id=chat_id)

    async def deliver_completion(self, project, state):
        from backend.bot.keyboards import project_notification_keyboard

        if project.autonomy_mode != "autonomous" or "result_files" not in state:
            try:
                await self.deliver_mobile_project(project, report=project.autonomy_mode == "autonomous")
            except Exception:
                logger.exception("Could not deliver result for project %s", project.id)
        try:
            markup = await project_notification_keyboard(project.id)
            await self.notify(project.id, completion_summary(state[COMPLETION_SUMMARY_KEY]), markup,
                              event_type="completion")
        except Exception:
            logger.exception("Could not deliver completion for project %s", project.id)

    def failover_current(self, project, runtime, run_id, gate, prompt):
        state = project.turn_state or {}
        return (self.runtimes.get(project.id) is runtime and runtime.run_id == run_id
                and project.status == "paused" and project.failover_mode != "auto"
                and runtime.gate is gate and not (gate and gate.cancelling())
                and runtime.pending_failover == prompt == state.get("pending_failover")
                and (state.get("recovery") or {}).get("pause_code") in {None, "approval_required"})

    def approval_current(self, project, item):
        runtime, event = item.runtime, item.event
        if project.id != event["project_id"] or project.status != item.status:
            return False
        if event["kind"] == "failover":
            return self.failover_current(project, runtime, item.run_id, item.gate, event["command"])
        allowed = (event["kind"] in {"dotnet_build", "sql_review"}
                   or event["kind"] == "command" and project.autonomy_mode == "step_by_step")
        return (allowed and project.status in TEAM_CHAT_WORKING_STATUSES
                and (item.deadline is None or monotonic() < item.deadline)
                and self.runtimes.get(project.id) is runtime and runtime.run_id == item.run_id
                and not runtime.cancelled.is_set())

    async def request_approval(self, project_id, command, *, kind="command", config=None):
        runtime = self.runtime(project_id)
        run_id = runtime.run_id
        gate = runtime.gate
        project, _ = await self.load(project_id)
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

        key = uuid4().hex
        future = asyncio.get_running_loop().create_future()
        desktop_build = (kind == "dotnet_build" and os.environ.get("LOOMIS_DESKTOP_EMBEDDED") == "1"
                         and not getattr(project, "initiated_from_telegram", False))
        timeout = None if kind == "failover" or desktop_build else (600 if kind == "sql_review" else 90)
        deadline = monotonic() + timeout if timeout else None
        event = {
            "type": "approval", "project_id": project_id, "id": key, "command": command, "kind": kind,
            "agent_id": config.id if config else None, "agent_name": config.name if config else None,
            "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=timeout)).isoformat() if timeout else None,
        }
        item = PendingApproval(runtime, run_id, project.status, future, event, deadline, gate)
        if not self.approval_current(project, item):
            return False
        # Persist only the fact that no build has started. A decision belongs
        # to the live request and can never be replayed across restarts.
        recovery = runtime.recovery
        checkpoint = desktop_build and recovery and recovery.get("in_flight") == "verification"
        if checkpoint:
            recovery["awaiting_dotnet"] = True
            await self.save_turn(project_id, runtime)
        self.approvals[key] = item
        message = None
        try:
            await manager.broadcast(project_id, event)
            positive = "SQL проверен" if kind == "sql_review" else "Разрешить"
            markup = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=positive, callback_data=f"permit:{key}:1"),
                InlineKeyboardButton(text="Отклонить", callback_data=f"permit:{key}:0"),
            ]])
            message = await self.notify(project_id, f"Требуется подтверждение\n{command}", markup)
            with human_wait():
                if deadline is None:
                    approved = await future
                else:
                    approved = await asyncio.wait_for(future, max(0, deadline - monotonic()))
            if checkpoint and approved:
                recovery.pop("awaiting_dotnet", None)
                # A crash after this point may have interrupted MSBuild.
                await self.save_turn(project_id, runtime)
            return approved
        except TimeoutError:
            return False
        finally:
            self.approvals.pop(key, None)
            await manager.broadcast(project_id, {"type": "approval_closed", "project_id": project_id, "id": key})
            if message is not None:
                try:
                    await message.edit_reply_markup(reply_markup=None)
                except Exception:
                    logger.exception("Cannot close Telegram approval for project %s", project_id)

    def decide(self, project, key, approved):
        # No await between validation and completion: both clients share this event loop.
        item = self.approvals.get(key)
        if item and item.event["project_id"] == project.id and not item.future.done():
            if self.approval_current(project, item):
                item.future.set_result(approved)
                return
            item.future.set_result(False)
        raise ValueError("Запрос подтверждения уже закрыт.")

    async def pending_approvals(self, project_id, project=None):
        runtime = self.runtime(project_id)
        if not runtime.restored and not runtime.execution_lock.locked():
            async with runtime.execution_lock:
                project, _ = await self.load(project_id)
                runtime.restore(project)
                if project.status == "paused" and runtime.pending_failover and runtime.gate is None:
                    self.spawn_project_task(project_id, runtime, "gate", self.confirm_step(
                        project_id, runtime, runtime.pending_failover, "failover", None,
                    ))
        if project is None:
            project, _ = await self.load(project_id)
        pending = []
        for item in self.approvals.values():
            if item.event["project_id"] == project_id and not item.future.done():
                if self.approval_current(project, item):
                    pending.append(item.event.copy())
                else:
                    item.future.set_result(False)
        return pending

    async def cancel_gate(self, runtime):
        if runtime.gate and not runtime.gate.done():
            runtime.gate.cancel()
            await asyncio.gather(runtime.gate, return_exceptions=True)
        runtime.gate = None

    async def retry(self, project_id, agent_id):
        runtime = self.runtime(project_id)
        if runtime.execution_lock.locked():
            raise ValueError("В проекте уже выполняется операция.")
        async with runtime.execution_lock:
            project, configs = await self.load(project_id)
            runtime.restore(project)
            config = next((item for item in configs if item.id == agent_id), None)
            saved = config.saved_context_json if config else None
            if not saved or config.traffic_state != "error" or project.status not in RESUMABLE_STATUSES:
                raise ValueError("У агента нет прерванного шага для повтора.")
            if project.failover_mode == "auto" and any(item.traffic_state != "error" for item in configs):
                raise ValueError("Повтор доступен после остановки всех агентов с ошибкой.")
            await asyncio.to_thread(require_finished, self.workspace(project))
            digest = self.require_plan(project, configs, approved=True)
            if runtime.retry_agent is not None or runtime.pending_question is not None:
                raise ValueError("Сначала завершите текущий повтор или ответьте на вопрос агента.")
            if any(item.tested_at is None for item in configs):
                raise ValueError("Проверьте всех активных агентов.")
            try:
                await require_environment(project)
            except ToolBlocked as exc:
                return await self.pause_for_tool(project_id, runtime, str(exc))
            await self.cancel_gate(runtime)
            steps = scheduled_steps(project.plan_content or "")
            current_step = min(max(runtime.plan_step, 0), max(0, len(steps) - 1))
            if (runtime.plan_step != current_step or saved.get("plan_digest") != digest
                    or saved.get("plan_step", runtime.plan_step) != current_step):
                runtime.plan_step = current_step
                saved = {
                    "plan_digest": digest, "plan_step": current_step,
                    "task": steps[current_step][2] if steps else "Выполни следующий незавершённый шаг актуального плана.",
                    "context": self.context(project), "handoff": "", "answer": runtime.answer,
                    "feedback": "", "diagnostic": "", "partial_diff": "", "receipt_done": False,
                }
                runtime.recovery = None
                runtime.continuations = 0
                runtime.continuation_note = ""
            runtime.pending_failover = None
            runtime.handoff = (agent_id, saved["handoff"])
            runtime.answer = saved["answer"]
            runtime.retry_agent = agent_id
            runtime.auto_retries = runtime.continuations = 0
            async with async_session_factory() as session:
                row = await session.get(AgentConfig, agent_id)
                row.cooldown_until = None
                row.traffic_state = "waiting"
                row.last_error = None
                row.saved_context_json = saved
                result = await session.execute(update(Project).where(
                    Project.id == project_id, Project.status == project.status,
                ).values(status="running", initiated_from_telegram=False, turn_state=runtime.snapshot()))
                if result.rowcount != 1:
                    runtime.restored = False
                    raise ValueError(RESUME_CONFLICT)
                await session.commit()
            self.wake(project_id, runtime)
            await self.publish_traffic(row)
            await manager.publish_status(project_id, "running")
            return "running"

    def planning_agents(self, configs, target_agent_ids=None):
        selected = [item for item in self.select_agents(configs, target_agent_ids)
                    if item.agent_role_type != "image_gen"]
        if not selected:
            raise ValueError("Добавьте хотя бы одну универсальную модель для планирования.")
        return selected

    async def start_plan(self, project, runtime, selected, *, feedback=None, target_agent_ids=None,
                         initiated_from_telegram=None):
        # Callers hold the execution lock across team validation and plan startup.
        runtime.restore(project)
        if feedback is not None:
            if not project.plan_content:
                raise ValueError("Сначала создайте план.")
            target = " ".join(f"@{item.name}" for item in selected) if target_agent_ids is not None else "@All"
            await self.message(project.id, "User", target, "team_chat", feedback)
        await self.plan_invalidated(project, publish=False)
        runtime.recovery = {"phase": "plan", "agents": [item.id for item in selected],
                            "feedback": feedback, "targeted": target_agent_ids is not None}
        await self.status(project.id, "council", expected_status=project.status, plan_digest=None, approved_plan_digest=None,
                          turn_state=runtime.snapshot(), **self.delivery_origin(initiated_from_telegram))
        self.spawn_project_task(project.id, runtime, "council", self.plan_with_recovery(project.id, runtime))
        return "council"

    async def finish_pause(self, project_id, runtime, writers):
        # Keep ownership until adapter cleanup, transport import and checkpointing finish.
        results = await asyncio.gather(*writers, return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                raise result
        async with runtime.execution_lock:
            project, configs = await self.load(project_id)
            runtime.restore(project)
            if project.status == "paused":
                return "paused"
            return await self.action_locked(project, configs, runtime, "pause")

    async def action(self, project_id, action, *, feedback=None, target_agent_ids=None,
                     initiated_from_telegram=None, plan_digest=None, agents_revision=None, component_pause=None):
        runtime = self.runtime(project_id)
        async with runtime.transition_lock:
            pending = runtime.pause_task
            if pending and not pending.done():
                if action != "pause":
                    raise ValueError("Ожидается подтверждение остановки исполнителя.")
            elif action == "pause":
                writers = [t for t in (runtime.task, runtime.council, runtime.gate) if t and not t.done()]
                if writers:
                    runtime.cancelled.set()
                    runtime.ready.clear()
                    for writer in writers:
                        writer.cancel()
                pending = runtime.pause_task = asyncio.create_task(
                    self.finish_pause(project_id, runtime, writers)
                )
        if action == "pause":
            return await asyncio.shield(pending)
        if action == "regenerate_plan" and feedback is not None:
            await self.chat(project_id, feedback, target_agent_ids, initiated_from_telegram=initiated_from_telegram,
                            plan_feedback=True)
            project, _ = await self.load(project_id)
            return project.status
        if action == "rollback":
            project, _ = await self.load(project_id)
            if project.status in PATCH_READY_STATUSES or (
                project.status == "paused" and project.commit_mode == "exact_count"
            ):
                result = await self.rollback_commit(project_id)
                return result["status"]
        async with runtime.execution_lock:
            project, configs = await self.load(project_id)
            if component_pause is not None:
                recovery = (project.turn_state or {}).get("recovery") or {}
                if (action != "resume" or project.status != "paused" or recovery.get("pause_code") != "tool_blocked"
                        or not component_pause or component_pause != recovery.get("component_pause")):
                    raise ValueError("Состояние проекта изменилось. Проверьте его перед продолжением.")
            if action == "approve" and (
                project.status != "awaiting_approval" or not plan_digest or plan_digest != project.plan_digest
                or agents_revision != project.agents_revision or plan_digest != self.plan_digest(project)
            ):
                raise PlanConflict()
            runtime.restore(project)
            return await self.action_locked(
                project, configs, runtime, action, feedback=feedback, target_agent_ids=target_agent_ids,
                initiated_from_telegram=initiated_from_telegram,
            )

    async def action_locked(self, project, configs, runtime, action, *, feedback=None, target_agent_ids=None,
                            initiated_from_telegram=None, payload=None, pivot=None):
        project_id = project.id
        if action != "pause" and runtime.pause_task and not runtime.pause_task.done():
            raise ValueError("Ожидается подтверждение остановки исполнителя.")
        if action in {"resume", "approve", "rollback", "council", "regenerate_plan"} and getattr(project, "workspace_path", None):
            await asyncio.to_thread(require_finished, self.workspace(project))
        transitions = {
            "confirm_completion": ("review_pending", "completed"),
            "reopen_project": ("completed", "review_pending"),
        }
        if action in transitions:
            source, target = transitions[action]
            if project.status == target:
                return target
            if project.status != source:
                raise ValueError("Действие недоступно в текущем статусе.")
            state = dict(project.turn_state or {})
            if target == "completed":
                async with async_session_factory() as session:
                    state[COMPLETION_SUMMARY_KEY] = await collect_completion_summary(project, session)
            else:
                state.pop(COMPLETION_SUMMARY_KEY, None)
            await self.status(project_id, target, expected_status=source, turn_state=state)
            if target == "completed" and self.bot:
                await self.deliver_completion(project, state)
            return target
        if action in {"council", "regenerate_plan"} and project.status not in {"draft", "council"}:
            if project.commit_mode == "exact_count" and project.approved_plan_digest:
                raise ValueError("После утверждения плана с заданным числом коммитов пересборка недоступна.")
            if action == "council" and project.status not in {"planning", "ready_to_plan"}:
                raise ValueError("Действие недоступно в текущем статусе.")
            selected = self.planning_agents(configs, target_agent_ids)
            return await self.start_plan(project, runtime, selected, feedback=feedback,
                                         target_agent_ids=target_agent_ids,
                                         initiated_from_telegram=initiated_from_telegram)
        resume_source = None
        if action == "resume":
            if project.status not in RESUMABLE_STATUSES:
                raise ValueError(RESUME_CONFLICT)
            phase = (runtime.recovery or {}).get("phase")
            if (runtime.recovery or {}).get("in_flight") == "push":
                raise ValueError("Проверьте удалённый репозиторий перед ручной отправкой Git.")
            if phase == "plan" or (pivot and not project.approved_plan_digest):
                await self.status(project_id, "council", expected_status=project.status,
                                  **self.delivery_origin(initiated_from_telegram))
                try:
                    await self.restore_checkpoint(project, runtime)
                    await self.reset_transient_agents(configs, discard_step_context=True)
                    await self.prepare_resume(project, runtime, payload=payload)
                    runtime.recovery["phase"] = "plan"
                    if payload and NO_COMMIT_REQUEST.search(payload):
                        runtime.skip_commit = True
                    if pivot:
                        runtime.recovery["feedback"] = payload
                    await self.save_turn(project_id, runtime)
                except (Exception, asyncio.CancelledError) as exc:
                    runtime.restored = False
                    await self.status(
                        project_id, project.status, expected_status="council", turn_state=project.turn_state,
                        pause_code="planning_resume_failed", pause_reason=self.failure_details(exc, configs),
                    )
                    raise
                self.spawn_project_task(project_id, runtime, "council", self.plan_with_recovery(project_id, runtime))
                return "council"
            if phase == "approval":
                if (runtime.recovery.get("plan_digest") != project.plan_digest
                        or runtime.recovery.get("agents_revision") != project.agents_revision):
                    runtime.recovery = None
                    await self.status(project_id, "awaiting_approval", expected_status=project.status,
                                      turn_state=runtime.snapshot())
                    raise PlanConflict()
                if payload and NO_COMMIT_REQUEST.search(payload):
                    runtime.skip_commit = True
                resume_source = project.status
                await self.reset_transient_agents(configs)
                action = "approve"
                project.status = "awaiting_approval"
        if action == "approve" and project.status == "awaiting_approval":
            digest = self.require_plan(project, configs, approved=False)
            try:
                await require_environment(project)
            except ToolBlocked as exc:
                runtime.recovery = self.approval_checkpoint(project, digest)
                return await self.pause_for_tool(project_id, runtime, str(exc),
                                                 expected_status=resume_source or project.status)
            from_telegram = (project.initiated_from_telegram if initiated_from_telegram is None
                             else initiated_from_telegram)
            now = datetime.now(timezone.utc)
            for config in configs:
                if (config.tested_at is None and config.traffic_state != "error"
                        and outside_cooldown(config, now) and not defer_worker_probe(config, from_telegram)):
                    try:
                        tokens = await probe_agent(project_id, config)
                    except ToolBlocked as exc:
                        runtime.recovery = self.approval_checkpoint(project, digest)
                        return await self.pause_for_tool(project_id, runtime, str(exc),
                                                 expected_status=resume_source or project.status)
                    except Exception as exc:
                        error = str(exc) or "Таймаут проверки агента."
                        if is_transient_error(exc):
                            # A preflight outage is retried by the first real step.
                            await self.traffic(config, "waiting", error)
                            continue
                        if is_hard_agent_error(error):
                            await self.traffic(config, "error", error)
                            continue
                        raise ValueError(f"{config.name}: {exc}") from exc
                    async with async_session_factory() as session:
                        row = await session.get(AgentConfig, config.id)
                        row.tested_at = datetime.now(timezone.utc)
                        if config.settings.get("tool_check") and "supports_tools" in config.settings:
                            row.settings = {**row.settings, "tool_check": config.settings["tool_check"],
                                            "supports_tools": config.settings["supports_tools"]}
                        await count_tokens(session, project.owner_id, config, tokens)
                        await session.commit()
                    await self.traffic(config, "waiting")
            self.require_plan(project, configs, approved=False)
        elif action == "resume" and project.status in RESUMABLE_STATUSES:
            return await self.resume_turn(project, configs, runtime, payload=payload, pivot=pivot,
                                          initiated_from_telegram=initiated_from_telegram)
        elif action == "pause" and project.status == "council":
            await self.restore_checkpoint(project, runtime)
            runtime.recovery = None
            await self.status(project_id, "planning", expected_status="council", turn_state=runtime.snapshot())
            return "planning"
        elif action == "pause" and project.status in {"running", "finalizing"}:
            runtime.ready.clear()
            runtime.recovery = {**(runtime.recovery or {}), "pause_reason": "Пауза по команде пользователя."}
            await self.status(project_id, "paused", expected_status=project.status, turn_state=runtime.snapshot(),
                              pause_code="user_pause", pause_reason="Пауза по команде пользователя.", manual_pause=True)
            return "paused"
        elif action == "rollback" and project.status == "paused":
            if project.commit_mode == "exact_count":
                raise ValueError("Для отката выберите контрольную точку в истории коммитов.")
            if runtime.pending_failover or runtime.pending_question is not None or (
                runtime.gate and not runtime.gate.done()
            ):
                raise ValueError("Сначала завершите открытое обсуждение или подтверждение.")
            bridge = GitBridge(self.workspace(project), project_id)
            await bridge.prepare()
            baseline = await bridge.work_tree()
            await bridge.rollback_last_step(runtime.result_files, runtime.pending_files)
            if project.commit_mode == "sequential" and not runtime.commits_disabled(project):
                await bridge.commit(results=await bridge.step_results(baseline, runtime.result_files, {}))
            runtime.recovery = None
            runtime.plan_step = max(0, runtime.plan_step - 1)
            runtime.skipped_steps = [step for step in runtime.skipped_steps if step < runtime.plan_step]
            runtime.auto_retries = runtime.continuations = 0
            runtime.continuation_note = ""
            runtime.handoff = None
            runtime.answer = ""
            await self.save_turn(project_id, runtime, save_progress=bool(project.approved_plan_digest))
            return "paused"
        else:
            raise ValueError("Действие недоступно в текущем статусе.")
        if runtime.pending_failover and project.failover_mode != "auto":
            return await self.pause_for_approval(
                project, runtime, runtime.pending_failover, "failover",
                **self.delivery_origin(initiated_from_telegram),
            )
        runtime.pending_failover = None
        if pivot:
            runtime.guidance_scope = str(uuid4())
        if resume_source is not None:
            await self.prepare_resume(project, runtime, payload=payload)
            runtime.recovery["phase"] = "turn"
        elif (runtime.recovery or {}).get("phase") == "approval":
            runtime.recovery = None
        return await self.start_running(project, runtime, digest, expected_status=resume_source,
                                        initiated_from_telegram=initiated_from_telegram)

    @staticmethod
    def delivery_origin(initiated_from_telegram):
        if initiated_from_telegram is None:
            return {}
        return {"initiated_from_telegram": initiated_from_telegram}

    @staticmethod
    def approval_checkpoint(project, digest):
        return {"phase": "approval", "plan_digest": digest, "agents_revision": project.agents_revision}

    async def start_running(self, project, runtime, digest, *, initiated_from_telegram=None, expected_status=None):
        if getattr(project, "team_slots", None):
            _, configs = await self.load(project.id)
            self.require_team_slots(project, configs)
        try:
            await require_environment(project)
        except ToolBlocked as exc:
            if project.status == "awaiting_approval":
                runtime.recovery = self.approval_checkpoint(project, digest)
            return await self.pause_for_tool(project.id, runtime, str(exc),
                                             expected_status=expected_status or project.status)
        if (project.status == "awaiting_approval" and runtime.result_local_url is None
                and runtime.host_port is not None and not local_port_available(runtime.host_port)):
            runtime.host_port = None
        self.select_host_port(runtime)
        if project.status == "awaiting_approval" or not runtime.guidance_scope:
            runtime.guidance_scope = str(uuid4())
        if project.status == "awaiting_approval":
            async with async_session_factory() as session:
                row = await session.get(Project, project.id)
                configs = list(await session.scalars(select(AgentConfig).where(
                    AgentConfig.project_id == project.id, AgentConfig.enabled.is_(True),
                ).order_by(AgentConfig.id)))
                if (row is None or row.agents_revision != project.agents_revision
                        or row.plan_digest != digest or self.plan_digest(row) != digest):
                    raise PlanConflict()
                self.require_plan(row, configs, approved=False)
                recovered = [item for item in configs if item.traffic_state == "error"
                             and is_soft_agent_error(item.last_error)]
                for item in recovered:
                    item.traffic_state = "ready"
                    item.last_error = item.saved_context_json = item.cooldown_until = None
                active = [item for item in configs if item.traffic_state != "error"]
                text_names = [item.name for item in active if item.agent_role_type != "image_gen"]
                if not text_names:
                    raise ValueError("Нет доступных агентов для разработки.")
                active_names = {item.name for item in active}
                if any(name not in active_names for name, _, _ in scheduled_steps(row.plan_content)[runtime.plan_step:]):
                    raise ValueError("Исполнитель плана недоступен. Проверьте команду или пересоберите план.")
                revision = project_revision()
                result = await session.execute(update(Project).where(
                    Project.id == project.id, Project.status == (expected_status or project.status),
                    Project.deleted_at.is_(None), Project.plan_digest == digest,
                    Project.plan_content == row.plan_content, Project.agents_revision == project.agents_revision,
                    Project.separate_review == row.separate_review, Project.commit_mode == row.commit_mode,
                    Project.target_commit_count == row.target_commit_count,
                ).values(status="running", approved_plan_digest=digest,
                         revision=case((Project.revision >= revision, Project.revision + 1), else_=revision)))
                if result.rowcount != 1:
                    runtime.restored = False
                    raise PlanConflict()
                session.info["project_sync_pending"] = True
                row.team_slots = row.team_slots or capture_slots(configs)
                row.turn_state = runtime.snapshot()
                for field, value in self.delivery_origin(initiated_from_telegram).items():
                    setattr(row, field, value)
                await capture_session(row)
                await session.commit()
                await self.write_progress(row)
            for item in recovered:
                await self.publish_traffic(item)
            await manager.publish_status(project.id, "running")
        else:
            await self.status(project.id, "running", approved_plan_digest=digest, turn_state=runtime.snapshot(),
                              expected_status=project.status if project.status in RESUMABLE_STATUSES else None,
                              **self.delivery_origin(initiated_from_telegram))
        self.wake(project.id, runtime)
        return "running"

    def wake(self, project_id, runtime):
        runtime.ready.set()
        if runtime.task is None or runtime.task.done():
            self.spawn_project_task(project_id, runtime, "task", self.loop(project_id, runtime))

    def spawn_project_task(self, project_id, runtime, slot, work):
        # A transition that was already saving its status may reach wake after pause
        # took its list of writers. Leave the saved row for finish_pause to claim.
        if runtime.pause_task and not runtime.pause_task.done():
            runtime.ready.clear()
            work.close()
            return
        if slot in {"task", "council"}:
            runtime.run_id += 1
            runtime.cancelled.clear()
        task = asyncio.create_task(work)
        setattr(runtime, slot, task)
        project_tasks.add(task)

        def finished(task):
            project_tasks.discard(task)
            if task.cancelled() or (error := task.exception()) is None:
                return
            if (runtime.cancelled.is_set() or self.runtimes.get(project_id) is not runtime
                    or getattr(runtime, slot) is not task):
                return
            recovery = asyncio.create_task(self.report_task_failure(project_id, runtime, error))
            setattr(runtime, slot, recovery)
            project_tasks.add(recovery)

            def recovered(task):
                project_tasks.discard(task)
                if not task.cancelled() and (error := task.exception()) is not None:
                    logger.error("Project %s failure reporting failed (%s)", project_id, type(error).__name__)

            recovery.add_done_callback(recovered)

        task.add_done_callback(finished)

    @staticmethod
    def failure_details(error, configs):
        secrets = [settings.bot_token, settings.loomis_worker_token, settings.relay_secret, settings.secret_key]
        for config in configs:
            options = config.settings or {}
            secrets.extend(options.get(name) for name in ("api_key", "apiKey"))
            env_name = options.get("api_key_env")
            if isinstance(env_name, str):
                secrets.append(os.getenv(env_name))
        details = str(error) or "Нет описания ошибки."
        details = redact_diagnostic(details, secrets)
        return f"{type(error).__name__}: {details}"

    async def report_task_failure(self, project_id, runtime, error):
        async with runtime.execution_lock:
            project, configs = await self.load(project_id)
            if project.status not in ACTIVE_STATUSES | (RESUMABLE_STATUSES - USER_RESUME_STATUSES):
                return
            runtime.ready.clear()
            reason = self.failure_details(error, configs)
            logger.error("Project %s execution failed (%s)", project_id, type(error).__name__)
            report = (f"Разработка приостановлена из-за сбоя: {reason}. "
                      "Нажмите «Продолжить с места остановки».")
            runtime.recovery = {**(runtime.recovery or {}), "pause_reason": reason}
            await self.status(project_id, "paused", turn_state=runtime.snapshot(),
                              pause_code="execution_error", pause_reason=reason, expected_status=project.status)
            for config in configs:
                if config.traffic_state == "working":
                    await self.traffic(config, "waiting")
            if self.bot:
                self.background_reply(self.notify(project_id, report, in_team_chat=True))

    async def pause_for_approval(self, project, runtime, prompt, kind, config=None, *, digest=None, **updates):
        runtime.ready.clear()
        if digest is not None:
            updates["approved_plan_digest"] = digest
        await self.status(project.id, "paused", turn_state=runtime.snapshot(),
                          pause_code="approval_required", pause_reason=prompt, **updates)
        await self.cancel_gate(runtime)
        self.spawn_project_task(project.id, runtime, "gate", self.confirm_step(project.id, runtime, prompt, kind, config))
        return "paused"

    async def confirm_step(self, project_id, runtime, prompt, kind, config):
        run_id = runtime.run_id
        gate = asyncio.current_task()
        if runtime.gate is not gate or not await self.request_approval(project_id, prompt, kind=kind, config=config):
            return
        async with runtime.execution_lock:
            project, configs = await self.load(project_id)
            if not self.failover_current(project, runtime, run_id, gate, prompt):
                return
            try:
                digest = self.require_plan(project, configs, approved=True)
                if any(item.tested_at is None and item.traffic_state not in {"error", "ready"} for item in configs):
                    raise ValueError("Проверьте всех активных агентов.")
                runtime.pending_failover = None
                await self.start_running(project, runtime, digest)
            except (ValueError, OSError) as exc:
                await self.notify(project_id, str(exc))
                return

    @staticmethod
    def select_agents(configs, target_agent_ids):
        if target_agent_ids is None:
            if not configs:
                raise ValueError("Добавьте хотя бы одного агента.")
            return configs
        ids = set(target_agent_ids)
        selected = [item for item in configs if item.id in ids]
        if not ids or len(selected) != len(ids):
            raise ValueError("Выберите доступных агентов этого проекта.")
        return selected

    async def plan(self, project_id, project, configs, selected, feedback, targeted):
        self.select_host_port(self.runtime(project_id))
        runtime = self.runtime(project_id)
        run_id = runtime.run_id
        runtime.check_run(run_id)
        data = runtime.recovery
        workspace = self.workspace(project)
        empty_workspace = is_empty_workspace(workspace)
        tree_map = await project_tree_map(GitBridge(workspace, project_id))

        async def publish(agent, content, step_title):
            if project.autonomy_mode == "autonomous" and "LOOMIS_QUESTION" in content:
                return
            config = agent.config
            data["publication"] = [config.id, step_title]

        async def synthesize(agent, prompt, context, step_title):
            images = await self.spec_images(project_id)
            async with self.runtime(project_id).execution_lock:
                config = agent.config
                await self.traffic(config, "working")
                result = None
                try:
                    prompt += f"\n\n{tree_map}{REQUIRED_TOOLS_INSTRUCTION}"
                    if empty_workspace:
                        prompt = f"{EMPTY_WORKSPACE_PLAN}\n{prompt}"
                    result = await agent.run_with_spec_images(
                        "plan", prompt, context, images=images, step_title=step_title,
                    )
                finally:
                    failed = result is not None and result.status not in {"success", "tool_blocked"}
                    error = result.message if failed else None
                    await self.traffic(
                        config, "error" if failed and is_hard_agent_error(error) else "waiting",
                        error, cooldown=failed and is_transient_result(result),
                    )
                runtime.check_run(run_id)
                if result.status == "tool_blocked":
                    raise ToolBlocked(None, message=result.message)
                if result.status in {"outcome_unknown", "interrupted"}:
                    raise ProviderOutcomeUnknown()
                return result

        async def rank_members(members):
            _, current = await self.load(project_id)
            by_id = {agent.config.id: (name, agent) for name, agent in members}
            now = datetime.now(timezone.utc)
            eligible = [
                item for item in current if item.id in by_id and outside_cooldown(item, now)
                and (item.traffic_state != "error" or is_soft_agent_error(item.last_error))
            ]
            best = await select_best_planner(eligible, len(spec))
            if best is None:
                return []
            ranked = [best, *await rank_configs([item for item in eligible if item.id != best.id])]
            return [by_id[item.id] for item in ranked]

        async with async_session_factory() as session:
            spec = prompt_spec(await spec_materials(session, project, include_main=True))
        agents = [(item.name, ProjectAgent(self, project, item)) for item in selected]
        if "plan_result" not in data:
            data["in_flight"] = "generation"
            await self.save_turn(project_id, runtime)
            plan = await starting_council(
                workspace, agents, feedback, spec=spec,
                previous=project.plan_content or "", publish=publish,
                roster=[item.name for item in configs if item.traffic_state != "error"
                        or is_soft_agent_error(item.last_error)], synthesize=synthesize, rank=rank_members,
                artists=[item.name for item in configs if item.agent_role_type == "image_gen"
                         and (item.traffic_state != "error" or is_soft_agent_error(item.last_error))],
                autonomy_mode=project.autonomy_mode,
                target_commit_count=project.target_commit_count if project.commit_mode == "exact_count" else 1,
            )
            runtime.check_run(run_id)
            data.pop("in_flight")
            data["plan_result"] = plan
            await self.save_turn(project_id, runtime)
        if "routed_revision" not in data:
            data["plan_result"] = await self.prepare_plan(project, data["plan_result"])
            data["routed_revision"] = project.agents_revision
            await self.save_turn(project_id, runtime)
        if data["routed_revision"] != project.agents_revision:
            raise PlanConflict()
        plan = data["plan_result"]
        if data.get("publication"):
            lead, *_, step_title = data["publication"]
            content = plan
            config = next(item for item in configs if item.id == lead)

            async def record_plan(session):
                data.pop("publication")
                data["lead"] = lead
                row = await session.get(Project, project_id)
                row.turn_state = runtime.snapshot()

            await self.message(project_id, config.name, "@All", "team_chat", content, config,
                               mirror="direct" if targeted else None, step_title=step_title, on_record=record_plan)
            self.background_reply(self.notify(
                project_id, f"{config.name}\n\n{content}", event_type="step_log",
                config=config, in_team_chat=True,
            ))

        runtime.check_run(run_id)
        project.plan_content = plan
        runtime.recovery = None
        runtime.last_agent = data.get("lead", 0)
        await self.status(project_id, "awaiting_approval", plan_content=plan, plan_digest=self.plan_digest(project),
                          turn_state=runtime.snapshot(), expected_status="council")
        if project.autonomy_mode == "autonomous":
            try:
                await self.action(project_id, "approve", plan_digest=self.plan_digest(project),
                                  agents_revision=project.agents_revision)
                return
            except (ValueError, RuntimeError, OSError) as exc:
                await self.notify(project_id, str(exc))
        from backend.bot.keyboards import project_notification_keyboard

        latest, _ = await self.load(project_id)
        if latest.status == "awaiting_approval":
            await self.notify(project_id, approval_text(latest),
                              await project_notification_keyboard(project_id, snapshot=latest), event_type="plan")

    async def chat_patch_steps(self, project, question):
        if len(question.strip()) <= 1200 and len(PATCH_ITEM.findall(question)) <= 4:
            return []
        _, configs = await self.load(project.id)
        architects = await rank_configs([
            item for item in configs if item.agent_role_type != "image_gen"
            and item.traffic_state != "error" and outside_cooldown(item, datetime.now(timezone.utc))
            and score_model_capability(item.model, item.provider, None).tier == 1
        ])
        if not architects:
            return []
        try:
            result = await ProjectAgent(self, project, architects[0]).run_once(
                "decompose",
                "Разбей запрос на 2–4 упорядоченных атомарных шага без потери требований. "
                "Верни только JSON-массив строк. Не выполняй шаги.\n\n" + question,
                (project.plan_content or "")[-4000:],
                timeout=30,
            )
            if result.status != "success":
                return []
            raw = re.sub(r"^\x60\x60\x60(?:json)?\s*|\s*\x60\x60\x60$", "", result.message.strip(), flags=re.I)
            steps = json.loads(raw)
        except (ValueError, RuntimeError, *NETWORK_ERRORS):
            return []
        if not isinstance(steps, list) or not 2 <= len(steps) <= 4 or not all(
            isinstance(step, str) and step.strip() for step in steps
        ):
            return []
        steps = [" ".join(step.split()) for step in steps]
        return steps if len(set(steps)) == len(steps) else []

    async def start_chat_patch(self, project, runtime, config, question, *, channel, media=None,
                               initiated_from_telegram=None):
        self.workspace(project)
        plan = project.plan_content or ""
        runtime.plan_step = len(scheduled_steps(plan))
        summary = " ".join(question.split())
        if len(summary) > 160:
            summary = summary[:157] + "..."
        blocked = None
        try:
            await require_environment(project)
        except ToolBlocked as exc:
            blocked = str(exc)
        steps = [] if blocked else await self.chat_patch_steps(project, question)
        patch_plan = "\n".join(f"- [loomis] @{config.name} | - | {PATCH_TASK} Запрос: {step}"
                               for step in (steps or [summary]))
        plan = f"{plan}\n\n{patch_plan}" if plan else patch_plan
        project.plan_content = plan
        digest = self.plan_digest(project)
        runtime.guidance_scope = str(uuid4())
        runtime.patch_direct = channel == "direct"
        runtime.answer_message_id = await self.message(
            project.id, "User", f"@{config.name}", channel, question, config, media=media,
            step_title=STEP_TITLES["chat"], return_message_id=True,
        )
        runtime.patch_media_id = media.id if media is not None else None
        runtime.handoff = (config.id, "")
        runtime.recovery = runtime.pending_question = runtime.pending_failover = runtime.retry_agent = None
        runtime.auto_retries = runtime.continuations = 0
        runtime.continuation_note = ""
        runtime.answer = question
        runtime.skip_commit = bool(NO_COMMIT_REQUEST.search(question))
        runtime.verification_status = None
        runtime.verification_results = []
        runtime.review_base = None
        if blocked:
            await self.pause_for_tool(
                project.id, runtime, blocked, plan_content=plan, plan_digest=digest,
                approved_plan_digest=digest, **self.delivery_origin(initiated_from_telegram),
            )
            return {"agent_id": config.id, "status": "paused", "media_id": None, "tokens": 0,
                    "message": blocked}
        await self.status(project.id, "running", plan_content=plan, plan_digest=digest,
                          approved_plan_digest=digest, turn_state=runtime.snapshot(),
                          **self.delivery_origin(initiated_from_telegram))
        self.wake(project.id, runtime)
        return {"agent_id": config.id, "status": "queued", "media_id": None, "tokens": 0,
                "message": "Доработка запущена."}

    async def clarify(self, project_id, question):
        # A question never acquires the execution lock, changes the active agent's
        # traffic state, dispatches work, or becomes an instruction on resume.
        async with async_session_factory() as session:
            project = await session.get(Project, project_id)
            if not project or project.deleted_at is not None:
                raise ValueError("Проект не найден.")
            agents = list(await session.scalars(select(AgentConfig).where(
                AgentConfig.project_id == project_id, AgentConfig.enabled.is_(True),
                AgentConfig.agent_role_type != "image_gen",
            ).order_by(AgentConfig.id)))
        if not agents:
            raise ValueError("Добавьте универсального агента для ответа на вопрос.")
        state = project.turn_state or {}
        candidates = sorted(agents, key=lambda a: (a.traffic_state == "error", a.id != state.get("last_agent")))
        names = {a.name.casefold(): a for a in candidates}
        match = re.search(r"(?<![\w@])@(" + "|".join(map(re.escape, sorted(names, key=len, reverse=True)))
                          + r")(?![\w-])", question, re.I)
        config = names.get(match[1].casefold(), candidates[0]) if match else candidates[0]
        current_id = await self.message(project_id, "User", f"@{config.name}", "team_chat", question, config,
                                        step_title=CLARIFICATION_TITLE, return_message_id=True, telegram_delivery=False)
        context = (self.context(project) + f"\nСостояние проекта: {project.status}. "
                   f"Пройдено шагов: {state.get('plan_step', 0)}. "
                   f"Результат проверки: {state.get('verification_status') or 'нет данных'}. "
                   f"Причина паузы: {(state.get('recovery') or {}).get('pause_reason') or 'нет'}.")
        result = await ProjectAgent(self, project, config).run_once(
            "clarify", question, context, current_id=current_id, step_title=CLARIFICATION_TITLE)
        reply = result.message.strip() or "Не удалось получить ответ на вопрос."
        await self.message(project_id, config.name, "@User", "team_chat", reply, config,
                           step_title=CLARIFICATION_TITLE, telegram_delivery=False)
        return [{"agent_id": config.id, "message": reply, "status": result.status, "tokens": result.tokens}]

    async def chat(self, project_id, question, target_agent_ids=None, *, media=None, initiated_from_telegram=None,
                   telegram_reply=False, plan_feedback=False):
        runtime = self.runtime(project_id)
        auto_approve = publishing = False
        # Reject active work before waiting for its execution lock.
        if runtime.execution_lock.locked():
            async with async_session_factory() as session:
                status = await session.scalar(select(Project.status).where(Project.id == project_id))
            if status != "finalizing":
                require_team_chat_available(status)
        async with runtime.execution_lock:
            project, configs = await self.load(project_id)
            require_team_chat_available(project.status)
            runtime.restore(project)
            if not plan_feedback and FINALIZE_REQUEST.fullmatch(" ".join(question.split())):
                return [await self.finalize_from_chat(
                    project, configs, runtime, question, media=media, telegram_reply=telegram_reply,
                    initiated_from_telegram=initiated_from_telegram,
                )]
            intent = paused_chat_intent(question) if project.status in RESUMABLE_STATUSES and not plan_feedback else None
            if intent == "question":
                await self.message(project_id, "User", "@All", "team_chat", question, media=media,
                                   step_title=STEP_TITLES["chat"])
                reply = self.answer_paused_chat(project, configs, runtime)
                await self.message(project_id, "Loomis", "@User", "team_chat", reply,
                                   step_title=STEP_TITLES["chat"], telegram_delivery=not telegram_reply)
                return [{"media_id": None, "agent_id": None, "status": "success", "message": reply, "tokens": 0}]
            reviewing = project.status in PATCH_READY_STATUSES
            revise_plan = plan_feedback or bool(PLAN_REVISION_REQUEST.search(question))
            if intent or (reviewing and not revise_plan):
                self.require_team_slots(project, configs)
            candidates = [item for item in configs if item.agent_role_type != "image_gen"]
            if not candidates:
                raise ValueError("Добавьте универсального агента для общего чата.")
            config = next((item for item in candidates if item.id == runtime.last_agent), candidates[0])
            if target_agent_ids is not None:
                config = self.select_agents(candidates, target_agent_ids)[0]
            elif reviewing:
                steps = scheduled_steps(project.plan_content or "")
                if steps:
                    config = next((item for item in candidates if item.name == steps[0][0]
                                   and item.traffic_state != "error"), config)
            if target_agent_ids is None:
                names = sorted(candidates, key=lambda item: len(item.name), reverse=True)
                mentions = {item.name.casefold(): item for item in names}
                pattern = "|".join(re.escape(item.name) for item in names)
                mention = re.search(rf"(?<![\w@])@({pattern})(?![\w-])", question, re.I)
                if mention:
                    config = mentions.get(mention[1].casefold(), config)
            if reviewing and not revise_plan:
                return [await self.start_chat_patch(
                    project, runtime, config, question, channel="team_chat", media=media,
                    initiated_from_telegram=initiated_from_telegram,
                )]
            current_id = await self.message(
                project_id, "User", f"@{config.name}", "team_chat", question, config, media=media,
                step_title=STEP_TITLES["chat"], return_message_id=True,
            )
            if intent:
                status = await self.action_locked(
                    project, configs, runtime, "resume", payload=question,
                    pivot=(config, media.id if media is not None else None) if intent == "pivot" else None,
                    initiated_from_telegram=initiated_from_telegram,
                )
                response_status = "queued" if status in ACTIVE_STATUSES else status
                reply = "Проект остаётся приостановленным."
                if response_status == "queued":
                    reply = ("Новая задача запущена." if intent == "pivot"
                             else "Работа продолжена с места остановки.")
                await self.message(project_id, "Loomis", "@User", "team_chat", reply,
                                   step_title=STEP_TITLES["chat"], telegram_delivery=not telegram_reply)
                return [{"media_id": None, "agent_id": config.id, "status": response_status,
                         "message": reply, "tokens": 0, "project_status": status}]
            old_plan = project.plan_content or ""
            old_steps = scheduled_steps(old_plan)
            complete_prefix = len(old_steps) if reviewing else runtime.plan_step
            context = self.context(project)
            context += (
                "\n\nОтветь пользователю по существу максимально кратко. Обычный вопрос требует "
                "только ответа. Если сообщение меняет ТЗ, формат или задачи, после ответа добавь "
                "отдельную строку LOOMIS_PLAN, затем полный обновлённый план Markdown, затем строку "
                "LOOMIS_HANDOFF и краткую сводку для ближайшего исполнителя. "
                f"Сохрани первые {complete_prefix} уже выполненных шагов очереди буквально. "
                f"{PLAN_CHECKS_INSTRUCTION}"
                "Сохрани формат очереди и используй только доступных исполнителей: "
                + ", ".join(item.name for item in configs)
                + REQUIRED_TOOLS_INSTRUCTION
            )
            if revise_plan:
                context += "\nОбработай запрос как правку плана и верни LOOMIS_PLAN с LOOMIS_HANDOFF."
            if project.autonomy_mode == "autonomous":
                context += "\nПри обсуждении проекта не запрашивай у пользователя решений о ходе работ."
            if telegram_reply:
                context += "\n\n" + chat_files.INSTRUCTION
            response = await self.ask(project, config, question, context, media, team_chat=True, current_id=current_id)
            reply, marker, update_text = response.message.replace("\r\n", "\n").partition("\nLOOMIS_PLAN\n")
            if marker and response.status == "success" and project.status != "draft":
                revised, separator, summary = update_text.partition("\nLOOMIS_HANDOFF\n")
                revised, summary = revised.strip(), summary.strip()
                steps = scheduled_steps(revised)
                by_name = {item.name: item for item in configs}
                has_pending_steps = len(steps) > complete_prefix
                try:
                    validate_steps(self.workspace(project), steps, by_name, {
                        item.name for item in configs if item.agent_role_type == "image_gen"
                    })
                    valid = True
                except (ValueError, OSError):
                    valid = False
                if (not separator or not revised or not summary
                        or revised == old_plan.strip()
                        or ((old_steps or not old_plan) and not steps)
                        or steps[:complete_prefix] != old_steps[:complete_prefix]
                        or (steps and not reviewing and not has_pending_steps)
                        or (project.commit_mode == "exact_count" and project.approved_plan_digest
                            and len(steps) != len(old_steps))
                        or not valid):
                    reply = "Не удалось применить правки к плану. Сообщение сохранено в чате."
                else:
                    previously_approved = (
                        project.approved_plan_digest is not None
                        and project.approved_plan_digest == project.plan_digest == self.plan_digest(project)
                    )
                    needs_approval = reviewing and has_pending_steps
                    publishing = project.status in {"planning", "ready_to_plan", "awaiting_approval"} or needs_approval
                    if publishing:
                        revised = await self.prepare_plan(project, revised, completed=complete_prefix)
                        steps = scheduled_steps(revised)
                        reply = revised
                    project.plan_content = revised
                    digest = self.plan_digest(project)
                    runtime.skip_commit = runtime.skip_commit or bool(NO_COMMIT_REQUEST.search(question))
                    runtime.answer_message_id = current_id
                    runtime.answer = f"Уточнение пользователя: {question}\nСледующее действие: {summary}"
                    runtime.retry_agent = None
                    runtime.auto_retries = runtime.continuations = 0
                    runtime.continuation_note = ""
                    if has_pending_steps:
                        runtime.handoff = (by_name[steps[complete_prefix][0]].id, "")
                    elif runtime.handoff is None:
                        runtime.handoff = (config.id, "")
                    status = project.status
                    if publishing:
                        status = "awaiting_approval"
                        auto_approve = project.autonomy_mode == "autonomous"
                    if reviewing:
                        runtime.plan_step = complete_prefix
                    resume = previously_approved and not publishing and runtime.pending_question is not None
                    if runtime.pending_question is not None:
                        asking = next((item for item in configs if item.id == runtime.pending_question), None)
                        if asking:
                            await self.traffic(asking, "waiting")
                        runtime.pending_question = None
                    await self.status(project_id, status, expected_status=project.status if publishing else None,
                                      plan_content=revised, plan_digest=digest,
                                      approved_plan_digest=digest if previously_approved and not needs_approval else None,
                                      turn_state=runtime.snapshot())
                    if resume:
                        try:
                            await self.start_running(
                                project, runtime, digest, initiated_from_telegram=initiated_from_telegram,
                            )
                        except MissingRequiredTools as exc:
                            await self.notify(project_id, str(exc))
            elif response.status == "success" and project.status != "draft" and revise_plan:
                reply = "Не удалось применить правки к плану. Сообщение сохранено в чате."
            response.message = reply if publishing else re.sub(r"(?m)^.*LOOMIS_QUESTION.*$", "", reply).strip()
            media_id = await self.message(project_id, config.name, "@User", "team_chat", response.message, config,
                                          step_title=STEP_TITLES["chat"], telegram_delivery=not telegram_reply)
            responses = [{"media_id": media_id, "agent_id": config.id, "status": response.status,
                          "message": response.message, "tokens": response.tokens}]
        if auto_approve:
            try:
                await self.action(project_id, "approve", initiated_from_telegram=initiated_from_telegram,
                                  plan_digest=digest, agents_revision=project.agents_revision)
            except (MissingRequiredTools, PlanConflict) as exc:
                await self.notify(project_id, str(exc))
        return responses

    async def finalize_from_chat(self, project, configs, runtime, question, *, media, telegram_reply,
                                 initiated_from_telegram):
        status = project.status
        transitioning = status in RESUMABLE_STATUSES
        if not transitioning and status not in PATCH_READY_STATUSES:
            raise ValueError("Завершение из чата доступно после остановки разработки.")
        await self.message(project.id, "User", "@All", "team_chat", question, media=media,
                           step_title=STEP_TITLES["chat"])
        reply = "Проект уже принят." if status == "completed" else "Проект в разделе «Финал / Git» и ожидает приёмки."
        if transitioning:
            await self.cancel_project_work(runtime)
            runtime.handoff = runtime.pending_question = runtime.pending_failover = runtime.retry_agent = None
            runtime.recovery = runtime.exact_push_final = None
            runtime.skip_commit = False
            runtime.auto_retries = runtime.continuations = 0
            runtime.answer = runtime.continuation_note = ""
            await self.status(project.id, "review_pending", expected_status=status, turn_state=runtime.snapshot(),
                              **self.delivery_origin(initiated_from_telegram))
            for config in configs:
                if config.traffic_state == "asking":
                    await self.traffic(config, "waiting")
            status = "review_pending"
        await self.message(project.id, "Loomis", "@User", "team_chat", reply,
                           step_title=STEP_TITLES["chat"], telegram_delivery=not telegram_reply)
        if transitioning:
            await self.announce_review(project, allow_auto=False)
        return {"media_id": None, "agent_id": None, "status": "success", "message": reply,
                "tokens": 0, "project_status": status}

    async def generate_image(self, project, config, prompt, path):
        await image_agent(config, self.workspace(project)).generate_image(prompt, path)
        return self.image_media(project, path)

    def image_media(self, project, path):
        target = workspace_file(self.workspace(project), path)
        preview = BytesIO()
        with Image.open(target) as image:
            thumbnail = image.convert("RGBA")
            thumbnail.thumbnail((480, 480))
            thumbnail.save(preview, format="PNG")
        return ProjectMedia(project_id=project.id, filename=path, mime_type="image/png", data=preview.getvalue())

    async def chat_image(self, project, config, prompt):
        try:
            async with asyncio.timeout(project.deadline_minutes * 60):
                path = f"assets/generated/{uuid4().hex}.png"
                media = await self.generate_image(project, config, prompt, path)
                return AgentResult("success", f"Изображение сохранено в `{path}`."), media
        except TimeoutError:
            return AgentResult("timeout", "Истёк дедлайн генерации изображения."), None
        except (OSError, ValueError, RuntimeError) as exc:
            return AgentResult("error", str(exc)), None

    async def ask(self, project, config, question, context, media=None, *, workspace=None, transport_ref=None,
                  team_chat=False, skip_commit=False, current_id=None):
        agent = ProjectAgent(self, project, config)
        operation = "chat" if team_chat else ("direct" if workspace is not None else "question")
        images = [(media.mime_type, media.data)] if media else ()
        result = await agent.run(operation, question, context, workspace=workspace, images=images,
                                 transport_ref=transport_ref, current_id=current_id,
                                 **({"skip_commit": True} if skip_commit else {}))
        if media is None:
            return result
        if result.status != "unsupported_media" and not (
            result.status == "success" and refuses_media(result.message)
        ):
            return result
        audio = media.mime_type.startswith("audio/")
        async with async_session_factory() as session:
            agents = await session.scalars(select(AgentConfig).where(
                AgentConfig.project_id == project.id, AgentConfig.id != config.id,
                AgentConfig.enabled.is_(True), AgentConfig.traffic_state != "error",
            ).order_by(AgentConfig.id))
            presets = await session.scalars(select(UserModelPreset).where(
                UserModelPreset.owner_id == project.owner_id,
            ).order_by(UserModelPreset.id))
            names = [f"@{item.name}" for item in agents if item.agent_role_type != "image_gen"
                     and media_candidate(item.provider, item.model, audio)]
            names += [item.name for item in presets
                      if item.agent_role_type != "image_gen" and (item.adapter_type.lower(), item.config_json.get("model", "").lower()) !=
                      (config.provider.lower(), config.model.lower()) and
                      media_candidate(item.adapter_type, item.config_json.get("model", ""), audio)]
        kind = "аудио" if audio else "изображений"
        message = f"Эта модель не поддерживает анализ {kind}."
        if names:
            message += f" Рекомендую подключить или обратиться к {names[0]}."
        else:
            message += f" Рекомендую подключить модель с поддержкой {kind}."
        return AgentResult("unsupported_media", message, result.tokens, usage=result.usage)

    async def spec_images(self, project_id):
        async with async_session_factory() as session:
            rows = (await session.execute(select(ProjectMedia.mime_type, ProjectMedia.data).where(
                ProjectMedia.project_id == project_id, ProjectMedia.spec_item_id.is_not(None),
                ProjectMedia.mime_type.like("image/%"),
            ).order_by(ProjectMedia.id))).all()
        return [tuple(row) for row in rows]

    async def question(self, project_id, agent_id, question, *, media=None, initiated_from_telegram=None,
                       generate_files=False):
        runtime = self.runtime(project_id)
        async with runtime.execution_lock:
            project, configs = await self.load(project_id)
            if project.status == "council":
                raise ValueError("Чат недоступен в текущем статусе.")
            runtime.restore(project)
            config = next((item for item in configs if item.id == agent_id), None)
            if config is None:
                raise ValueError("Агент недоступен.")
            if project.status in PATCH_READY_STATUSES and config.agent_role_type != "image_gen":
                self.require_team_slots(project, configs)
                return await self.start_chat_patch(
                    project, runtime, config, question, channel="direct", media=media,
                    initiated_from_telegram=initiated_from_telegram,
                )
            target = f"@{config.name}"
            current_id = await self.message(project_id, "User", target, "direct", question, config,
                                            media=media, return_message_id=True)
            context = self.context(project)
            if generate_files:
                context += "\n\n" + chat_files.INSTRUCTION
            was_running = runtime.ready.is_set()
            runtime.ready.clear()
            try:
                if config.agent_role_type == "image_gen":
                    result, generated = await self.chat_image(project, config, question)
                else:
                    workspace = self.workspace(project)
                    bridge = GitBridge(workspace, project.id)
                    await bridge.initialize()
                    await bridge.clean_project_metadata()
                    skip_commit = runtime.commits_disabled(project) or bool(NO_COMMIT_REQUEST.search(question))
                    transport_ref = await bridge.open_transport() if config.settings.get("worker") and not skip_commit else None
                    try:
                        result = await self.ask(project, config, question, context, media,
                                                workspace=workspace, transport_ref=transport_ref, current_id=current_id,
                                                **({"skip_commit": True} if skip_commit else {}))
                        if skip_commit and result.status == "success":
                            runtime.uncommitted_step = True
                            await self.save_turn(project_id, runtime)
                            result.message += f"\n{NO_COMMIT_REPORT}"
                        generated = None
                    finally:
                        if transport_ref:
                            await bridge.close_transport(transport_ref)
                        await bridge.clean_project_metadata()
                if runtime.pending_question == agent_id and media is None and result.status == "success":
                    runtime.skip_commit = runtime.skip_commit or bool(NO_COMMIT_REQUEST.search(question))
                    runtime.answer += f"\nОтвет пользователя: {question}"
                    runtime.pending_question = None
                    await self.traffic(config, "waiting")
                    if project.autonomy_mode in {"with_questions", "consultative"}:
                        digest = self.require_plan(project, configs, approved=True)
                        try:
                            await self.start_running(
                                project, runtime, digest, initiated_from_telegram=initiated_from_telegram,
                            )
                        except MissingRequiredTools as exc:
                            await self.save_turn(project_id, runtime)
                            await self.notify(project_id, str(exc))
                    else:
                        await self.save_turn(project_id, runtime)
                media_id = await self.message(project_id, config.name, "@User", "direct", result.message, config,
                                   step_title=STEP_TITLES["question"], media=generated)
                return {"status": result.status, "message": result.message, "tokens": result.tokens, "media_id": media_id}
            finally:
                if was_running:
                    runtime.ready.set()

    @staticmethod
    def context(project):
        return "\n\n".join(f"# {title}\n{value}" for title, value in (
            ("Техническое задание", prompt_spec(project.spec_content)),
            ("План", project.plan_content),
            (f"Контекст проекта (ревизия {getattr(project, 'revision', None)})", project.context_content),
        ) if value)

    @staticmethod
    def sole_deliverable(spec, steps):
        spec = spec or ""
        matches = re.findall(
            r"(?im)(?:единственн\w*|только\s+один|один)"
            r"\s+(?:(?:итогов|сдаточн)\w*\s+)?файл\s*[:—-]?\s*"
            r'(?:`([^`\r\n]+)`|«([^»\r\n]+)»|"([^"\r\n]+)"|([^\s,;:]+))',
            spec,
        )
        paths = {next(filter(None, match)).rstrip(".") for match in matches if any(match)}
        paths = {path for path in paths if not path.endswith(("/", "\\")) and Path(path).suffix}
        if len(paths) > 1:
            raise WorkspaceConflict(", ".join(sorted(paths)))
        return next(iter(paths), None)

    async def begin_turn(self, project, runtime, phase):
        if runtime.recovery is None:
            runtime.recovery = {}
        runtime.recovery.setdefault("phase", phase)
        persist_mode = (phase == "turn" and runtime.commits_disabled(project)
                        and not runtime.recovery.get("skip_commit"))
        if persist_mode:
            runtime.recovery["skip_commit"] = True
        initialized_guidance = phase == "turn" and not runtime.guidance_scope
        if initialized_guidance:
            runtime.guidance_scope = str(uuid4())
            persist_mode = True
        if "checkpoint" not in runtime.recovery:
            bridge = GitBridge(self.workspace(project), project.id)
            await bridge.prepare()
            checkpoint = await bridge.checkpoint(planning=phase == "plan")
            if phase == "turn" and runtime.review_base is None:
                runtime.review_base = checkpoint
            runtime.recovery = {
                **runtime.recovery, "checkpoint": checkpoint, "step_checkpoint": checkpoint,
                "head": await bridge.head(), "step_files": {}, "pending_before": runtime.pending_files.copy(),
                "generation_ready": True,
            }
            persist_mode = True
        if persist_mode:
            await self.save_turn(project.id, runtime)
        if initialized_guidance:
            await manager.broadcast(project.id, {"type": "guidance_changed", "project_id": project.id})

    async def pause_uncertain_outcome(self, project, runtime, config, bridge, reason):
        runtime.ready.clear()
        runtime.retry_agent = None
        runtime.recovery.pop("in_flight", None)
        runtime.recovery["pending_before"] = runtime.pending_files.copy()
        await self.save_continuation_progress(project.id, runtime, bridge)
        await self.traffic(config, "waiting")
        await self.status(project.id, "paused", turn_state=runtime.snapshot(),
                          pause_code="provider_outcome_unknown", pause_reason=reason)

    async def save_continuation_progress(self, project_id, runtime, bridge):
        head = await bridge.head()
        if runtime.recovery.get("head", head) != head:
            raise WorkspaceConflict("HEAD")
        runtime.recovery["checkpoint"] = await bridge.work_tree()
        runtime.recovery["head"] = head
        await self.save_turn(project_id, runtime)

    async def restore_checkpoint(self, project, runtime, *, legacy=False):
        source = (runtime.recovery or {}).get("checkpoint")
        workspace = self.workspace(project)
        preserve = (runtime.commits_disabled(project) or (runtime.recovery or {}).get("skip_commit")
                    or runtime.uncommitted_step)
        recovery = runtime.recovery or {}
        if source and recovery.get("phase") == "turn" and not recovery.get("pivot_from"):
            # A prior version may have claimed command logs as agent output.
            # Release only those paths. Keep the working file and any older
            # blob, and leave the original snapshot intact if resume fails.
            removed = await asyncio.to_thread(diagnostic_files.detach_legacy, workspace, project,
                                              runtime.pending_files, recovery)
            if removed:
                runtime.pending_files = {p: v for p, v in runtime.pending_files.items() if p not in removed}
                for key in ("step_files", "pending_before"):
                    if key in recovery:
                        recovery[key] = {p: v for p, v in recovery[key].items() if p not in removed}
        if source and recovery.get("local_results") and not recovery.get("pivot_from"):
            # A paused local attempt has already published verified files.
            # Continue from them, even for an unborn branch. Never restore over
            # edits made during the pause or adopt a manually created commit.
            bridge = GitBridge(workspace, project.id)
            await bridge.require_base(recovery["head"])
            if autonomous_desktop(project) and not project.git_repo_url and not recovery.get("in_flight"):
                changes = WorkspaceChanges(bridge, runtime, scheduled_steps(project.plan_content or ""))
                await changes.refresh()
                for notice in changes.messages:
                    await self.message(project.id, "Loomis", "@All", "team_chat", notice)
            bridge.check_targets(await bridge.work_tree(), (), runtime.pending_files)
            preserve = True
        if not preserve and (source or (legacy and (workspace / ".git").exists())):
            bridge = GitBridge(workspace, project.id)
            if "head" in recovery and await bridge.git("branch", "--show-current") != bridge.branch:
                raise WorkspaceConflict("HEAD")
            await bridge.prepare()
            source = source or await bridge.head()
            if source:
                current = await bridge.head()
                recovery = runtime.recovery or {}
                base = recovery.get("head", current)
                if current != base:
                    if current and await asyncio.to_thread(
                        checkpoint_commits, workspace, current, recovery, runtime.pending_files,
                    ) == 1:
                        await bridge.undo_step_commit(source, current, base)
                    else:
                        raise WorkspaceConflict("HEAD")
                elif "step_files" in recovery:
                    await bridge.restore_results(source, recovery["step_files"])
                elif recovery.get("pivot_from"):
                    await bridge.restore_results(source, bridge.recorded_changes(source, recovery["pivot_from"]))
                if "pending_before" in recovery:
                    runtime.pending_files = {p: tuple(v) if v else None
                                             for p, v in recovery["pending_before"].items()}
                    recovery["step_files"] = {}
                if (runtime.recovery or {}).get("phase") == "turn":
                    runtime.recovery["step_retried"] = True
        _, configs = await self.load(project.id)
        for config in configs:
            if config.traffic_state == "working":
                await self.traffic(config, "waiting")
        return bool(source) and not preserve

    async def recovery_notice(self, project_id, event):
        text = RECOVERY_MESSAGES[event]
        logger.info("Project %s: %s", project_id, text)
        await self.message(project_id, "Loomis", "@All", "team_chat", text,
                           step_title=RECOVERY_TITLE, recovery_notice=event)

    async def deliver_recovery_notices(self):
        while True:
            self.recovery_pending.clear()
            try:
                async with async_session_factory() as session:
                    pending = (await session.execute(
                        select(RecoveryDelivery, User, AgentMessage.project_id)
                        .join(AgentMessage, AgentMessage.id == RecoveryDelivery.message_id)
                        .join(Project, Project.id == AgentMessage.project_id)
                        .join(User, User.id == Project.owner_id)
                        .order_by(RecoveryDelivery.message_id)
                    )).all()
                batches = {}
                for delivery, owner, project_id in pending:
                    key = ("restart", project_id) if delivery.event == "restart" else (
                        delivery.event, delivery.message_id
                    )
                    if key not in batches:
                        batches[key] = (delivery.event, owner, project_id, [])
                    batches[key][3].append(delivery.message_id)

                deferred = set()
                for event, owner, project_id, message_ids in batches.values():
                    if owner.id in deferred:
                        continue
                    async with async_session_factory() as session:
                        # Claim the batch transactionally so concurrent consumers
                        # cannot send it twice. A failed send rolls back the claim.
                        claimed = await session.execute(
                            delete(RecoveryDelivery).where(RecoveryDelivery.message_id.in_(message_ids))
                        )
                        if not claimed.rowcount:
                            continue
                        project_status = await session.scalar(
                            select(Project.status).where(Project.id == project_id, Project.deleted_at.is_(None))
                        )
                        if (project_status not in {None, "completed"} and owner.telegram_id
                                and (self.bot or private_telegram_relay_enabled())):
                            text = translate(RECOVERY_MESSAGES[event], owner.language)
                            try:
                                async with asyncio.timeout(5):
                                    if self.bot:
                                        await self.bot.send_message(owner.telegram_id, text)
                                    else:
                                        await relay_request("telegram/recovery", {
                                            "telegram_id": owner.telegram_id, "event": event,
                                            "language": owner.language or "ru",
                                        })
                            except TelegramForbiddenError:
                                logger.info("Telegram blocked recovery delivery for user %s", owner.id)
                            except httpx.HTTPStatusError as exc:
                                if exc.response.status_code != 403:
                                    deferred.add(owner.id)
                                    continue
                            except Exception as exc:
                                logger.debug("Telegram recovery delivery deferred (%s)", type(exc).__name__)
                                deferred.add(owner.id)
                                continue
                        await session.commit()
            except SQLAlchemyError:
                logger.exception("Could not process Telegram recovery notices")
            try:
                await asyncio.wait_for(self.recovery_pending.wait(), 5)
            except TimeoutError:
                pass

    async def interrupt(self, project, runtime, error):
        if runtime.continuing_step:
            await self.save_continuation_progress(project.id, runtime, GitBridge(self.workspace(project), project.id))
        else:
            await self.restore_checkpoint(project, runtime)
        _, configs = await self.load(project.id)
        if runtime.retry_agent is not None:
            for config in configs:
                if config.id == runtime.retry_agent:
                    await self.traffic(config, "waiting", clear_context=True)
                    break
            runtime.retry_agent = None
        runtime.ready.clear()
        reason = self.failure_details(error, configs)
        runtime.recovery = {**(runtime.recovery or {}), "pause_reason": reason}
        await self.status(project.id, "paused", turn_state=runtime.snapshot(),
                          pause_code="execution_interrupted", pause_reason=reason)

    async def pause_for_tool(self, project_id, runtime, report, **updates):
        from backend.bot.keyboards import inline_menu

        runtime.ready.clear()
        runtime.recovery = {**(runtime.recovery or {}), "pause_reason": report, "pause_code": "tool_blocked"}
        runtime.recovery.pop("component_pause", None)
        missing = re.match(r"Не найден компонент: ([a-z0-9_+-]+)\.", report)
        if missing:
            runtime.recovery["missing_tool"] = missing[1]
        if (missing or report.startswith("Окружение не готово.")) and not runtime.recovery.get("in_flight"):
            runtime.recovery["component_pause"] = str(uuid4())
        await self.status(project_id, "paused", turn_state=runtime.snapshot(),
                          pause_code="tool_blocked", pause_reason=report, **updates)
        self.background_reply(self.notify_project_telegram(
            project_id, report, inline_menu([[("Продолжить", f"project_action:{project_id}:resume")]]),
            critical=True,
        ))
        return "paused"

    async def plan_with_recovery(self, project_id, runtime):
        try:
            project, configs = await self.load(project_id)
            if project.status != "council":
                return
            async with runtime.execution_lock:
                await self.begin_turn(project, runtime, "plan")
            data = runtime.recovery
            selected = [config for config in configs if config.agent_role_type != "image_gen"
                        and ("agents" not in data or config.id in data["agents"])]
            await self.plan(project_id, project, configs, selected, data.get("feedback"), data.get("targeted", False))
        except StatusConflict:
            return
        except Exception as exc:
            project, configs = await self.load(project_id)
            if project.status != "council":
                return
            if isinstance(exc, ToolBlocked):
                await self.pause_for_tool(project_id, runtime, str(exc), expected_status="council")
                return
            if isinstance(exc, ProviderOutcomeUnknown):
                runtime.ready.clear()
                (runtime.recovery or {}).pop("in_flight", None)
                await self.status(project_id, "paused", turn_state=runtime.snapshot(),
                                  pause_code="provider_outcome_unknown", pause_reason=str(exc), expected_status="council")
                return
            logger.error("Project %s planning failed (%s)", project_id, type(exc).__name__)
            transient = is_transient_error(exc) or any(
                not outside_cooldown(config, datetime.now(timezone.utc)) for config in configs
            )
            report = f"Не удалось обсудить план. {self.failure_details(exc, configs)}"
            if runtime.recovery:
                runtime.recovery.pop("in_flight", None)
            runtime.recovery = {**(runtime.recovery or {}), "pause_reason": report} if transient else None
            if transient:
                await self.status(project_id, "paused", turn_state=runtime.snapshot(),
                                  pause_code="planning_unavailable", pause_reason=report, expected_status="council")
            else:
                await self.message(project_id, "Loomis", "@All", "team_chat", report, step_title=STEP_TITLES["plan"])
                await self.status(project_id, "planning", turn_state=runtime.snapshot(), expected_status="council")
            self.background_reply(self.notify(project_id, report, in_team_chat=True))

    async def pause_uncertain(self, project, runtime, reason):
        runtime.ready.clear()
        await self.status(project.id, "paused", expected_status=project.status,
                          turn_state=runtime.snapshot(), pause_code="recovery_uncertain", pause_reason=reason)

    async def restart_conflict(self, project, runtime, planning):
        if getattr(project, "workspace_path", None):
            await asyncio.to_thread(require_finished, self.workspace(project))
        data = runtime.recovery or {}
        if action := data.get("in_flight"):
            operation = {"generation": "генерации", "push": "отправки Git", "verification": "проверки",
                         "handoff": "передачи задачи", "decompose": "разбиения шага"}.get(action, "операции")
            return f"Неизвестен результат {operation}. Проверьте его перед продолжением."
        phases = ("plan",) if planning else (None, "turn")
        if data.get("phase") not in phases:
            return "Фаза сохранённой операции не соответствует статусу проекта."
        bridge = GitBridge(self.workspace(project), project.id)
        if runtime.exact_push_final is not None or "auto_push_final" in data:
            complete = data.get("auto_push_final", runtime.exact_push_final)
            if (type(complete) is not bool or complete != (project.status == "finalizing")
                    or ("auto_push_final" in data and runtime.exact_push_final is not None)
                    or planning or not project.head_commit or not project.git_repo_url
                    or await bridge.head() != project.head_commit or not data.get("push_ready")):
                return "Не удалось подтвердить состояние отправки Git или HEAD."
            return
        if not data.get("checkpoint"):
            if data.get("generated") or data.get("recorded") or data.get("commit_count"):
                return "Нет контрольной точки сохранённого результата."
            steps = scheduled_steps(project.plan_content or "")
            if project.status == "finalizing" and (not steps or runtime.plan_step < len(steps)):
                return "Нет контрольной точки завершающего шага."
            if not planning and project.head_commit and await bridge.head() != project.head_commit:
                return "HEAD не совпадает с сохранённым результатом."
            return
        if (data.get("recorded") or data.get("commit_count")) and not data.get("generated"):
            return "Нет сохранённого ответа для завершения шага."
        if not (data.get("generation_ready") or data.get("generated") or data.get("plan_result")):
            return "Старая контрольная точка не подтверждает исход генерации."
        head = await bridge.head()
        base = data.get("head")
        data.pop("commits_done", None)
        if head != base:
            done = await asyncio.to_thread(checkpoint_commits, self.workspace(project), head, data, runtime.pending_files)
            if not done:
                return "HEAD не совпадает с контрольной точкой шага."
            data["commits_done"] = done
        checkpoint = await bridge.git("rev-parse", "--verify", data["checkpoint"] + "^{tree}")
        tree = data.get("result_tree") or checkpoint
        if await bridge.work_tree() != tree:
            return "Рабочие файлы отличаются от сохранённой контрольной точки."
        return None

    async def recover_active_projects(self):
        candidates = select(Project).where(
            Project.deleted_at.is_(None), Project.workspace_path.is_not(None),
            Project.status.in_(("running", "planning", "council", "finalizing")),
        )
        async with async_session_factory() as session:
            project_ids = list(await session.scalars(candidates.with_only_columns(Project.id)))
        for project_id in project_ids:
            runtime = self.runtime(project_id)
            async with runtime.execution_lock:
                async with async_session_factory() as session:
                    project = await session.scalar(candidates.where(Project.id == project_id))
                if project is None or any(task and not task.done() for task in (runtime.task, runtime.council)):
                    continue
                planning = project.status in {"planning", "council"}
                try:
                    recovery = (project.turn_state or {}).get("recovery") or {}
                    if not isinstance(recovery, dict) or not isinstance(project.turn_state, (dict, type(None))):
                        raise ValueError("Invalid recovery record")
                    if project.status == "planning" and recovery.get("phase") != "plan":
                        continue
                    runtime.restored = False
                    runtime.restore(project)
                    if type(runtime.plan_step) is not int or runtime.plan_step < 0:
                        raise ValueError("Invalid plan step")
                except (ValueError, AttributeError, TypeError, KeyError):
                    # Avoid replacing the last valid portable snapshot with a partial restore.
                    logger.exception("Project %s has an unreadable turn state", project_id)
                    runtime.ready.clear()
                    runtime.restored = False
                    reason = "Не удалось прочитать состояние шага. Проверьте рабочие файлы и восстановите сохранённую версию проекта."
                    async with async_session_factory() as session:
                        result = await session.execute(update(Project).where(
                            Project.id == project_id, Project.status == project.status, Project.deleted_at.is_(None),
                        ).values(status="paused", revision=Project.revision + 1, turn_state={
                            "unreadable_state": project.turn_state,
                            "recovery": {"pause_reason": reason, "pause_code": "recovery_uncertain"},
                        }))
                        if result.rowcount:
                            session.add(AgentMessage(project_id=project_id, sender_name="Loomis",
                                                     target_name="@All", channel="team_chat", content=reason))
                            await session.commit()
                    continue
                try:
                    await validate_workspace(project, self.workspace(project), saved=True)
                    initial_status = project.status
                    project, configs = await self.load(project_id)
                    if project.status != initial_status:
                        continue
                    runtime.restore(project)
                    if (not planning and recovery.get("awaiting_dotnet")
                            and recovery.get("in_flight") == "verification"):
                        # No build was authorised. Resume will check HEAD, file
                        # versions and tools before issuing a fresh request.
                        runtime.recovery.pop("in_flight", None)
                        runtime.recovery["repeat_verification"] = True
                        runtime.ready.clear()
                        for config in configs:
                            if config.traffic_state == "working":
                                await self.traffic(config, "waiting")
                        await self.status(project.id, "paused", turn_state=runtime.snapshot(),
                                          pause_code="verification_not_run", expected_status=project.status,
                                          pause_reason="Сборка .NET не запускалась. Запросите разрешение ещё раз.")
                        continue
                    if reason := await self.restart_conflict(project, runtime, planning):
                        await self.pause_uncertain(project, runtime, reason)
                        continue
                    if not planning:
                        try:
                            self.require_team_slots(project, configs)
                        except ValueError as exc:
                            await self.status(project_id, "paused", turn_state=runtime.snapshot(),
                                              pause_code="missing_team_slots", pause_reason=str(exc),
                                              expected_status=project.status)
                            continue
                    # Never undo a completed commit or discard the files backing a saved answer.
                    for config in configs:
                        if config.traffic_state == "working":
                            await self.traffic(config, "waiting")
                    offline = (runtime.recovery or {}).get("offline")
                    if offline:
                        reason = runtime.recovery.get("pause_reason") or "Воркер был недоступен до перезапуска."
                        await self.status(project_id, "paused", turn_state=runtime.snapshot(),
                                          pause_code="worker_offline", pause_reason=reason,
                                          expected_status=project.status)
                        continue
                    await self.status(project_id, "council" if planning else project.status,
                                      turn_state=runtime.snapshot(), expected_status=project.status)
                    if planning:
                        self.spawn_project_task(project_id, runtime, "council", self.plan_with_recovery(project_id, runtime))
                    else:
                        self.wake(project_id, runtime)
                except StatusConflict:
                    continue
                except Exception as exc:
                    try:
                        if isinstance(exc, ToolBlocked):
                            await self.pause_for_tool(project_id, runtime, str(exc), expected_status=project.status)
                        else:
                            logger.exception("Project %s could not restore its Git checkpoint", project_id)
                            await self.pause_uncertain(project, runtime, f"Не удалось проверить контрольную точку. {exc}")
                    except StatusConflict:
                        continue
        if self.recovery_delivery is None or self.recovery_delivery.done():
            self.recovery_delivery = asyncio.create_task(self.deliver_recovery_notices())

    async def loop(self, project_id, runtime):
        run_id = runtime.run_id
        try:
            while True:
                runtime.check_run(run_id)
                await runtime.ready.wait()
                async with runtime.execution_lock:
                    runtime.check_run(run_id)
                    if not runtime.ready.is_set():
                        continue
                    project, configs = await self.load(project_id)
                    if project.status not in {"running", "finalizing"}:
                        runtime.ready.clear()
                        return
                    self.require_plan(project, configs, approved=True)
                    if (runtime.recovery or {}).get("in_flight"):
                        await self.pause_uncertain(project, runtime, "Неизвестен результат прерванной операции.")
                        return
                    if "auto_push_final" in (runtime.recovery or {}):
                        await self.finish_auto_push(project, runtime, GitBridge(self.workspace(project), project.id))
                        if not runtime.ready.is_set():
                            return
                        continue
                    if runtime.exact_push_final is not None:
                        bridge = GitBridge(self.workspace(project), project.id)
                        await self.finish_exact_push(project, runtime, bridge)
                        if not runtime.ready.is_set():
                            return
                        continue
                    try:
                        if await self.finish_empty_queue(project, runtime):
                            return
                        await require_environment(project)
                        self.select_host_port(runtime)
                        await self.begin_turn(project, runtime, "turn")
                        await self.turn(project, configs, runtime)
                    except ToolBlocked as exc:
                        runtime.check_run(run_id)
                        await self.pause_for_tool(project_id, runtime, str(exc))
                    except (InterruptedStep, *NETWORK_ERRORS) as exc:
                        if runtime.cancelled.is_set():
                            raise
                        await self.interrupt(project, runtime, exc)
                    except StatusConflict:
                        runtime.ready.clear()
                        return
                    if not runtime.ready.is_set():
                        return
                waiting = (runtime.recovery or {}).get("worker_dispatch", {}).get("mode") == "wait"
                await asyncio.sleep(2 if waiting else 0.1)
        except Exception as exc:
            if runtime.cancelled.is_set():
                raise
            try:
                await self.report_task_failure(project_id, runtime, exc)
            except Exception as reporting_error:
                raise exc from reporting_error

    async def server_fallbacks(self, project, configs):
        now = datetime.now(timezone.utc)
        project_agents = await rank_configs([
            config for config in configs if config.provider.lower() not in CLI_PROVIDERS
            and config.agent_role_type != "image_gen" and not config.settings.get("worker")
            and config.tested_at is not None and config.traffic_state not in {"working", "error"}
            and outside_cooldown(config, now)
        ])
        async with async_session_factory() as session:
            presets = list(await session.scalars(select(UserModelPreset).where(
                UserModelPreset.owner_id == project.owner_id,
            ).order_by(UserModelPreset.id)))
        used_presets = {config.preset_id for config in configs}
        return project_agents + [
            AgentConfig(project_id=project.id, name=preset.name, provider=preset.adapter_type,
                        model=preset.config_json["model"],
                        settings=preset.config_json, preset_id=preset.id, agent_role_type=preset.agent_role_type)
            for preset in presets if preset.id not in used_presets
            and preset.adapter_type.lower() not in CLI_PROVIDERS and preset.agent_role_type != "image_gen"
            and preset.config_json.get("model") and not preset.config_json.get("worker")
        ]

    @staticmethod
    def fallback_ref(config):
        return {"agent": config.id} if config.id is not None else {"preset": config.preset_id}

    async def choose_worker_dispatch(self, project_id, owner_id, token, choice):
        if choice not in {"api", "wait"}:
            raise ValueError("Этот выбор больше недоступен.")
        runtime = self.runtime(project_id)
        async with runtime.execution_lock:
            project, configs = await self.load(project_id)
            if project.owner_id != owner_id or project.status != "paused":
                raise ValueError("Этот выбор больше недоступен.")
            runtime.restore(project)
            dispatch = (runtime.recovery or {}).get("worker_dispatch", {})
            if dispatch.get("mode") != "choose" or dispatch.get("token") != token:
                raise ValueError("Этот выбор больше недоступен.")
            digest = self.require_plan(project, configs, approved=True)
            if choice == "api":
                candidates = await self.server_fallbacks(project, configs)
                if not any(self.fallback_ref(item) == dispatch["fallback"] for item in candidates):
                    raise ValueError("Резервная модель недоступна. Можно дождаться подключения ПК.")
            dispatch["mode"] = choice
            try:
                await self.start_running(project, runtime, digest, initiated_from_telegram=True)
            except Exception:
                dispatch["mode"] = "choose"
                raise

    async def select_worker_dispatch(self, project, configs, runtime, intended):
        dispatch = runtime.recovery.get("worker_dispatch", {})
        if dispatch.get("mode") == "api":
            candidates = await self.server_fallbacks(project, configs)
            for candidate in candidates:
                if self.fallback_ref(candidate) == dispatch["fallback"]:
                    return candidate
        if worker_online(intended):
            if dispatch:
                runtime.recovery.pop("worker_dispatch")
                await self.save_turn(project.id, runtime)
            return intended
        if dispatch.get("mode") == "wait":
            return None
        candidates = await self.server_fallbacks(project, configs)
        fallback = candidates[0] if candidates else None
        if fallback and project.failover_mode == "auto":
            runtime.recovery["worker_dispatch"] = {"mode": "api", "fallback": self.fallback_ref(fallback)}
            await self.save_turn(project.id, runtime)
            await self.notify(project.id, f"ПК-воркер недоступен. Этап выполнит API-модель {fallback.name}.")
            return fallback
        if fallback:
            from backend.bot.keyboards import reply_keyboard

            token = uuid4().hex[:8]
            suffix = f" [{project.id}:{token}]"
            runtime.recovery["worker_dispatch"] = {
                "mode": "choose", "token": token, "fallback": self.fallback_ref(fallback),
            }
            runtime.ready.clear()
            await self.status(project.id, "paused", turn_state=runtime.snapshot(),
                              pause_code="worker_unavailable", pause_reason=f"ПК-воркер недоступен. Ожидается выбор резервной модели {fallback.name}.")
            await self.notify(
                project.id, f"ПК-воркер недоступен. Резервная API-модель: {fallback.name}.",
                reply_keyboard([[f"Выполнить через API{suffix}"], [f"Ждать подключения ПК{suffix}"]]),
            )
        else:
            runtime.recovery["worker_dispatch"] = {"mode": "wait"}
            await self.save_turn(project.id, runtime)
            await self.notify(project.id, "ПК-воркер недоступен. Этап продолжится после его подключения.")
        return None

    async def verify_result(self, project, runtime, timeout, *, api_command=False):
        runtime.verification_status = "not_run"
        runtime.verification_results = []
        command, feedback = await verify_workspace(
            project.test_command, self.workspace(project), timeout,
            results=runtime.verification_results,
            diagnostics=diagnostic_files.candidates(project, runtime.command_outputs),
            autonomous_desktop=autonomous_desktop(project),
            project_review=lambda kind, prompt: self.request_approval(project.id, prompt, kind=kind),
            configured_runner=partial(run_workspace_command, raw_output=True) if api_command else None,
            restrict_command=project.autonomy_mode != "autonomous" and not api_command,
            approval=(lambda command: self.request_approval(project.id, command))
            if project.autonomy_mode == "step_by_step" else None,
        )
        runtime.verification_status = matrix_status(runtime.verification_results)
        if runtime.verification_status == "unavailable":
            feedback = f"{feedback}\nПроверьте доступность инструмента и разрешения, затем возобновите этап."
        return command, feedback

    async def pause_missing_check(self, project, runtime, feedback):
        if not feedback:
            return False
        for result in runtime.verification_results:
            name = result.get("missing_tool")
            if not name or result.get("status") not in {"unavailable", "not_run"}:
                continue
            # Confirm with the same host probe that will gate resumption.
            plan = "REQUIRED_TOOLS: " + name
            check = await asyncio.to_thread(environment_preflight, plan, await saved_tool_paths())
            if not check["ready"]:
                await self.pause_for_tool(project.id, runtime, f"Не найден компонент: {name}. Проверьте окружение.")
                return True
        return False

    async def finish_empty_queue(self, project, runtime):
        steps = scheduled_steps(project.plan_content or "")
        if (steps and runtime.plan_step >= len(steps)
                and not (runtime.recovery or {}).get("decomposed_steps")):
            runtime.ready.clear()
            feedback = None
            previous = runtime.verification_status
            if previous in {"passed", "not_run", "unavailable"}:
                # Restoring an exhausted queue must not publish a stale success.
                budget = project.deadline_minutes * 60
                remaining = (runtime.recovery or {}).get("remaining_seconds", budget)
                _, feedback = await self.verify_result(project, runtime, min(budget, remaining))
            if await self.pause_missing_check(project, runtime, feedback):
                return True
            unchecked_document = previous == runtime.verification_status == "not_run" and not feedback
            if runtime.verification_status == "passed" or unchecked_document:
                runtime.handoff = None
                runtime.answer = ""
                runtime.recovery = None
                runtime.skip_commit = False
                await self.status(project.id, "review_pending", expected_status=project.status,
                                  turn_state=runtime.snapshot())
                await self.announce_review(project)
            else:
                await self.status(project.id, "paused", expected_status=project.status,
                                  turn_state=runtime.snapshot(), pause_code="verification_missing",
                                  pause_reason=feedback or "Очередь завершена. Нет подтверждения успешной проверки.")
            return True
        return False

    @staticmethod
    async def capture_step_files(bridge, runtime, pass_tree, paths, local_step):
        # A planned path is not evidence that the executor wrote it.
        if local_step and local_step.published is not None:
            paths = set(local_step.published)
        updates = await bridge.step_results(pass_tree, paths, runtime.pending_files)
        if local_step and local_step.published is not None:
            await asyncio.to_thread(local_step.verify)
            if updates:
                runtime.recovery["local_results"] = True
        runtime.pending_files.update(updates)
        runtime.recovery.setdefault("step_files", {}).update(updates)
        return updates

    async def turn(self, project, configs, runtime):
        run_id = runtime.run_id
        runtime.check_run(run_id)
        if await self.finish_empty_queue(project, runtime):
            return
        now = datetime.now(timezone.utc)
        attempted = set(runtime.recovery.get("failed_agents", ()))
        available = await rank_configs([
            item for item in configs if item.id not in attempted
            and item.traffic_state != "error" and outside_cooldown(item, now)
        ])
        workspace = self.workspace(project)
        steps = scheduled_steps(project.plan_content or "")
        planned = steps[runtime.plan_step] if runtime.plan_step < len(steps) else None
        patch = bool(planned and planned[2].startswith(PATCH_TASK))
        skip_commit = runtime.commits_disabled(project) or runtime.recovery.get("skip_commit", False)
        exact = project.commit_mode == "exact_count" and not patch and not skip_commit
        compact = bool(planned and not patch and is_compact_plan(project.plan_content or ""))
        final_step = planned and runtime.plan_step == len(steps) - 1
        reviewing = bool(final_step and not runtime.recovery.get("pivot")
                         and is_review_step(steps, runtime.plan_step, compact))
        review_next = bool(
            planned and not patch and runtime.plan_step == len(steps) - 2
            and is_review_step(steps, len(steps) - 1, compact)
        )
        milestone = exact_commit_milestone(
            runtime.plan_step + 1, len(steps), project.target_commit_count,
        ) if exact else None
        optional_review_next = review_next and not project.separate_review
        expected_path = planned[1] if planned else "-"
        if reviewing and expected_path == "-" and runtime.plan_step > 0:
            expected_path = steps[runtime.plan_step - 1][1]
        directory_target = expected_path.endswith(("/", "\\"))
        mode = project.autonomy_mode
        if planned and runtime.handoff is None:
            intended = next(item for item in configs if item.name == planned[0])
            runtime.handoff = (intended.id, "")
        text_agents = [item for item in available if item.agent_role_type != "image_gen"
                       and not defer_worker_probe(item, project.initiated_from_telegram)]
        intended = next((item for item in configs if runtime.handoff and item.id == runtime.handoff[0]), None)
        if intended is None and runtime.handoff is None:
            intended = next((item for item in available if item.agent_role_type != "image_gen"), None)
        routed = (intended is not None and intended.traffic_state != "error"
                  and project.initiated_from_telegram and uses_pc_worker(intended))
        if routed and "worker_dispatch" in runtime.recovery:
            if runtime.handoff is None:
                runtime.handoff = (intended.id, "")
            config = await self.select_worker_dispatch(project, configs, runtime, intended)
            if config is None:
                return
        else:
            config = next((item for item in available if intended and item.id == intended.id), None)
            if config is None and intended is not None:
                # The next planned task can also target the model still cooling
                # down. Reuse its last routing rejection without another POST.
                cooling = not outside_cooldown(intended, now)
                unrouted = bool(
                    cooling and intended.last_error == CHANNEL_UNAVAILABLE and planned
                    and intended.agent_role_type != "image_gen" and not (
                        reviewing or patch or runtime.continuing_step or runtime.recovery.get("step_files")
                        or runtime.recovery.get("in_flight") or runtime.recovery.get("generated")
                        or runtime.recovery.get("verification_feedback")
                    )
                )
                await self.failover(project, configs, runtime, intended,
                                    "Принять следующий шаг по плану.", runtime.handoff[1],
                                    intended.last_error or "Агент недоступен.",
                                    transient=cooling and not unrouted, unstarted=unrouted)
                return
        if config is None:
            runtime.ready.clear()
            await self.status(project.id, "paused", turn_state=runtime.snapshot(),
                              pause_code="no_executor", pause_reason="Нет доступного исполнителя для текущего шага.")
            await self.notify(project.id, "Нет доступного исполнителя.")
            return
        if final_step and project.status == "running":
            await self.status(project.id, "finalizing", expected_status=project.status)
        is_artist = config.agent_role_type == "image_gen"
        if is_artist and not planned:
            raise ValueError(f"Для @{config.name} нет текущего шага генерации в плане.")
        bridge = GitBridge(workspace, project.id)
        remote = config.settings.get("worker")
        saved = config.saved_context_json if runtime.retry_agent == config.id else None
        checkpoint = (saved or {}).get("checkpoint")
        clock = asyncio.get_running_loop()
        attempt_timeout = project.deadline_minutes * 60

        feedback = runtime.recovery.get("verification_feedback") or (saved["feedback"] if saved else "")
        quality_repairs = runtime.recovery.get("quality_repairs", 0)
        context = "\n\n".join(f"# {title}\n{value}" for title, value in (
            ("Техническое задание", prompt_spec(project.spec_content)),
            ("Утверждённый план", project.plan_content),
        ) if value)
        resume_context = runtime.recovery.get("resume_context")
        handoff = clean_step_context(runtime.handoff[1]) if runtime.handoff else ""
        typed_handoff = handoff.startswith("HANDOFF_PACKET\n")
        previous_answer = runtime.answer if not resume_context or patch else ""
        task = saved["task"] if saved else (
            planned[2] if planned else f"Выполни следующий шаг части плана, назначенной агенту {config.name}."
        )
        retry_notes = (
            f"\nПродолжи текущий шаг.\n{clean_step_context(saved['diagnostic'])}\n{saved['partial_diff']}"
            if saved else ""
        )
        receipt_done = runtime.recovery.get("receipt_done") or (saved["receipt_done"] if saved else False)
        pending_result = saved.get("pending_result") if saved else None
        await self.traffic(config, "working")
        agent = ProjectAgent(self, project, config)
        clarification = ""
        images = () if is_artist or reviewing else await self.spec_images(project.id)
        if runtime.patch_media_id and (patch or resume_context) and not is_artist and not reviewing:
            async with async_session_factory() as session:
                media = await session.get(ProjectMedia, runtime.patch_media_id)
            if media:
                images.append((media.mime_type, media.data))
        generated = None
        failed_handoff = any(item.id == runtime.last_agent and item.traffic_state == "error" for item in configs)
        confirm_handoff = (
            handoff and not handoff.startswith("HANDOFF_PACKET") and not receipt_done and not is_artist and not planned and mode != "autonomous"
            and not failed_handoff and not attempted
        )
        stage = "подготовка рабочей папки"
        recent = ""
        complete = False
        skipped_review = False
        checks = ""
        committed = False
        rejected_question = False
        pass_tree = None
        local_step = None
        question_allowed = not patch and mode in {"consultative", "with_questions"} and config.id is not None
        local_final = (autonomous_desktop(project) and not (patch or is_artist or remote or reviewing)
                       and not runtime.recovery.get("pivot") and not runtime.recovery.get("decomposed_steps")
                       and desktop_acceptance.acceptance_step(project, steps, runtime.plan_step))
        local_readme = (autonomous_desktop(project) and not (patch or is_artist or remote or reviewing)
                        and planned and not final_step and expected_path.casefold() == "readme.md"
                        and desktop_acceptance.acceptance_step(project, steps, runtime.plan_step + 1))
        adapt = (WorkspaceChanges(bridge, runtime, steps)
                 if autonomous_desktop(project) and not (project.git_repo_url or is_artist or remote or reviewing
                                                       or runtime.recovery.get("pivot")) else None)

        async def sync_workspace(feedback=""):
            if not adapt:
                return False
            restored = await adapt.refresh(feedback=feedback)
            if adapt.messages:
                await self.message(project.id, "Loomis", "@All", "team_chat", "\n".join(adapt.messages),
                                   step_title="Изменения в папке проекта")
                adapt.messages.clear()
            return restored

        host_report = "Сделано: подготовлены файлы для локальной проверки.\nCOMMIT_MSG: Проверка сборки и SQL"
        try:
            remaining = runtime.recovery.get("remaining_seconds", step_budget(attempt_timeout))
            async with active_timeout(remaining) as turn_timeout:
                if "head" in runtime.recovery and not runtime.recovery.get("commits_done"):
                    await bridge.require_base(runtime.recovery["head"])
                await bridge.prepare()
                checkpoint = checkpoint or runtime.recovery["step_checkpoint"]
                if confirm_handoff:
                    stage = "подтверждение передачи задачи"
                    runtime.recovery["in_flight"] = "handoff"
                    await self.save_turn(project.id, runtime)
                    receipt = await agent.run(
                        "handoff", f"Ты {config.name}. Кратко сообщи команде, какую работу начнёшь. {task}",
                        f"{handoff}\n{previous_answer}", timeout=attempt_timeout,
                    )
                    runtime.check_run(run_id)
                    if receipt.status == "tool_blocked":
                        raise ToolBlocked(None, message=receipt.message)
                    if receipt.status in {"outcome_unknown", "interrupted"}:
                        reason = receipt.message if receipt.status == "outcome_unknown" else f"{OUTCOME_UNKNOWN}\n{receipt.message}"
                        await self.pause_uncertain_outcome(project, runtime, config, bridge, reason)
                        return
                    if is_transient_result(receipt):
                        raise ProviderUnavailable(receipt.message)
                    if receipt.status != "success" or not receipt.message.strip():
                        raise RuntimeError(receipt.message.strip() or "Агент не подтвердил передачу задачи.")
                    await self.message(project.id, config.name, "@All", "team_chat",
                                       f"Принял передачу.\n{receipt.message}", config,
                                       step_title=STEP_TITLES["handoff"])
                    runtime.recovery.pop("in_flight")
                    runtime.recovery["receipt_done"] = True
                    await self.save_turn(project.id, runtime)
                    receipt_done = True
                while True:
                    await sync_workspace(feedback)
                    stage = "исполнение задачи"
                    correction = f"Исправь ошибки проверки перед передачей хода:\n{feedback[:15000]}" if feedback else ""
                    pass_tree = None
                    queue = runtime.recovery.get("decomposed_steps", [])
                    substep = queue[0] if queue else None
                    active_task = task
                    if substep:
                        paths = ", ".join(substep["files"])
                        active_task = (f"Текущий подшаг: {substep['task']}\n"
                                       f"Работай только с файлами: {paths}. Остальные подшаги выполнит очередь.")

                    targets = set(substep["files"] if substep else [expected_path] if expected_path != "-" else [])
                    targets = {p.replace("\\", "/") for p in targets}

                    guidance_ids = []
                    guidance_context = ""
                    local_step = None

                    async def attempt():
                        nonlocal generated, pass_tree, local_step
                        runtime.check_run(run_id)
                        if is_artist or pending_result is not None:
                            pass_tree = await bridge.work_tree()
                            bridge.check_targets(pass_tree, {p for p in targets if not p.endswith("/")
                                                              and not (adapt and (p in adapt.accepted or p in runtime.local_files))},
                                                 runtime.pending_files)
                        if is_artist:
                            path = planned[1]
                            if pending_result is None:
                                try:
                                    async with asyncio.timeout(attempt_timeout):
                                        generated = await self.generate_image(project, config, task + guidance_context, path)
                                except (ProviderOutcomeUnknown, TimeoutError) as exc:
                                    return AgentResult("outcome_unknown", str(exc) or OUTCOME_UNKNOWN)
                            else:
                                generated = self.image_media(project, path)
                            return AgentResult("success", f"Изображение сохранено в `{path}`.")
                        elif pending_result is not None:
                            return AgentResult("success", pending_result)
                        else:
                            async with bridge.work_index() as env:
                                pass_tree = await bridge.git("write-tree", env=env)
                                files = (await bridge.git("ls-files", "-z", env=env)).split("\0")
                            bridge.check_targets(pass_tree, {p for p in targets if not p.endswith("/")
                                                              and not (adapt and (p in adapt.accepted or p in runtime.local_files))},
                                                 runtime.pending_files)
                            target_files = substep["files"] if substep else (
                                [expected_path] if handoff.startswith("HANDOFF_PACKET") and expected_path != "-" else files
                            )
                            tree_map = await project_tree_map(bridge, target_files) if not (resume_context or reviewing or typed_handoff) else ""
                            if substep:
                                runtime.recovery.setdefault("substep_baseline", pass_tree)
                            transport_ref = await bridge.open_transport() if remote and not skip_commit else None
                            try:
                                if reviewing:
                                    acceptance = re.search(
                                        r"(?ims)^#{1,6}[ \t]+Критерии[^\n]*\n(.*?)(?=^#{1,6}[ \t]|\Z)",
                                        project.plan_content or "",
                                    )
                                    criteria = re.sub(r"(?m)^- \[loomis\].*\n?", "", acceptance[1]).strip() if acceptance else ""
                                    paths = ", ".join(dict.fromkeys(path for _, path, _ in steps if path != "-"))
                                    review_diff = await bridge.diff(runtime.review_base or checkpoint)
                                    prompt = (
                                        f"Критерии приёмки:\n{task}\n{criteria}\n\n"
                                        f"Проверяемый результат: {paths or 'файлы проекта'}\n{handoff}\n\n"
                                        f"Git diff изменённых файлов:\n{review_diff}"
                                    )
                                else:
                                    prompt = (
                                        f"Ты {config.name}. {active_task}\n"
                                        f"{handoff}\n{previous_answer}\n{correction}{retry_notes}\n"
                                        "Начни текст отчёта с метки «Сделано:». "
                                        "Учитывай ТЗ и более свежие правки пользователя. "
                                        + ("Выполни только текущий шаг очереди. " if planned else "")
                                        + ("Полный запрос выше служит контекстом для текущего шага. " if patch and not substep else "")
                                        + (f" Проверь итоговый результат в `{expected_path}`. " if expected_path != "-" else "")
                                        + autonomy_instruction("autonomous" if patch else mode)
                                        + " В конце отчёта верни отдельную строку COMMIT_MSG по системной инструкции. "
                                        "Если из-за технической ошибки невозможно собрать требуемый результат, "
                                        "верни отдельную строку LOOMIS_BLOCKED: <причина>. "
                                        "Если все задачи плана завершены, верни отдельную строку LOOMIS_COMPLETE."
                                    )
                                if planned and not (resume_context or typed_handoff or reviewing):
                                    completed = "\n".join(
                                        f"- @{name}: {description[:160]}" for name, _, description
                                        in steps[max(0, runtime.plan_step - 5):runtime.plan_step]
                                    )
                                    prompt += (f"\n\nЗавершено шагов: {runtime.plan_step}."
                                               f"\n{completed}" if completed else "\n\nЗавершённых шагов пока нет.")
                                if planned:
                                    if final_step or review_next:
                                        prompt += "\nПроверь итог текущей разработки."
                                        if not reviewing:
                                            prompt += (
                                                " Оркестратор запустит применимые проверки после отчёта. "
                                                "При разработке выполняй только быстрые проверки."
                                            )
                                    else:
                                        prompt += "\nТекущий шаг промежуточный. Выполняй только быстрые проверки."
                                if milestone is not None and not reviewing:
                                    first_step = ((milestone - 1) * len(steps) + project.target_commit_count - 1
                                                  ) // project.target_commit_count
                                    titles = "\n".join(
                                        f"- {title[:160]}" for _, _, title in steps[first_step:runtime.plan_step + 1]
                                    )
                                    paths = "\n".join(sorted(runtime.pending_files)[:50])
                                    prompt += (
                                        f"\n\nШаги, результат которых войдёт в коммит:\n{titles}\n"
                                        f"Файлы, изменённые с последнего коммита к началу этой попытки:\n{paths or '—'}\n"
                                        "В итоговой строке COMMIT_MSG объедини фактические изменения в этих "
                                        "файлах и файлах, затронутых текущим шагом. Описывай результат, "
                                        "опираясь на изменения в файлах и заголовки шагов. "
                                        "Не упоминай контрольные точки, счётчики, модели и не используй эмодзи. "
                                        + COMMIT_INSTRUCTION
                                    )
                                if resume_context and queue:
                                    checklist = "\n".join(
                                        f"- {', '.join(item['files'])} · {item['task']}" for item in queue
                                    )
                                    prompt += f"\n\nОставшаяся очередь\n{checklist}"
                                elif tree_map:
                                    prompt += f"\n\n{tree_map}"
                                api_step = None
                                if not (reviewing or resume_context or typed_handoff):
                                    interfaces = await asyncio.to_thread(
                                        workspace_interface_map, workspace, target_files, expected_path,
                                    )
                                    if interfaces:
                                        prompt += f"\n\n{interfaces}"
                                if config.provider.lower() not in CLI_PROVIDERS:
                                    api_step = {
                                        "target_path": (substep["files"][0] if substep and len(substep["files"]) == 1
                                                        else expected_path if not substep and not reviewing and not directory_target and expected_path != "-"
                                                        else None),
                                        "final_continuation": runtime.continuations >= MAX_STEP_CONTINUATIONS,
                                        "tool_state": runtime.recovery.get("tool_state", {}).get(str(config.id)),
                                    }
                                    target = api_step["target_path"]
                                    if not substep and (data.get("step_committed") or data.get("step_files")):
                                        prior = dict(api_step["tool_state"] or {})
                                        prior["step_has_changes"] = True
                                        if target and (data.get("committed_target") == target or
                                                       data.get("step_files", {}).get(target.replace("\\", "/"))):
                                            prior["target_written"] = True
                                        api_step["tool_state"] = prior
                                elif remote and expected_path != "-":
                                    api_step = {"target_path": expected_path.replace("\\", "/")}
                                if not reviewing:
                                    prompt += (
                                        "\nРаздели объёмную задачу на части по 1–2 файла. Завершай их по очереди. "
                                        "В STEP_CONTINUE укажи конкретно оставшуюся работу и непроверенные условия. "
                                        "Если требуется недоступный факт от владельца (например, авторство или "
                                        "реальные снимки экрана), выполни доступную часть, не выдумывай данные. "
                                        "Верни LOOMIS_BLOCKED: [input] и укажи в той же строке, что именно нужно. "
                                        "Не запрашивай ключи, пароли и строки подключения."
                                    )
                                    if autonomous_desktop(project):
                                        prompt += (
                                            "\nТолько если проект требует C# и SQL Server, создай database/schema.sql и при необходимости "
                                            "database/seed.sql с учебными данными. Не подключайся к БД владельца, "
                                            "не запускай SQL самостоятельно. Loomis проверит Release и выполнит "
                                            "скрипты в отдельной временной LocalDB. Используй одну базу, T-SQL и GO "
                                            "без SQLCMD и команд управления сервером. Для первого запуска приложения "
                                            "предусмотри безопасную инициализацию новой учебной базы без потери данных."
                                        )
                                    if local_final or local_readme:
                                        prompt += (
                                            "\nПроверка .NET и SQL выполняется на ПК владельца после твоего отчёта. "
                                            "Не ищи SQL Server, git remote и историю коммитов в рабочей копии агента. "
                                            "Не проверяй их через uname или command -v. Не публикуй проект. "
                                            "Если недоступны только снимки экрана, имя автора, GitHub или запуск интерфейса, "
                                            "укажи это как непроверенное в документации и закончи отчёт без STEP_CONTINUE "
                                            "или LOOMIS_BLOCKED. Реальные дефекты и обязательные входные данные не скрывай."
                                        )
                                    if runtime.continuing_step or resume_context:
                                        prompt += (
                                            "\nПродолжи с уже созданных файлов. Не повторяй общий обзор проекта "
                                            "и проверки среды без новых оснований. Сверь только оставшиеся требования. "
                                            "Если они выполнены, верни итоговый отчёт сейчас."
                                        )
                                if note := clean_step_context(runtime.continuation_note):
                                    prompt += f"\n\nХод текущего шага:\n{note}"
                                if not remote and not reviewing:
                                    if adapt and runtime.owner_bases:
                                        prompt += ("\nВладелец изменил файлы. Прочитай нужные актуальные версии. "
                                                   "Сохрани ручные правки и подстрой реализацию под них. "
                                                   "Не заменяй файл целиком. Пути: "
                                                   + json.dumps(sorted(runtime.owner_bases)[:40], ensure_ascii=False))
                                    local_step = LocalStep(bridge, pass_tree, runtime.pending_files,
                                                           runtime.recovery["head"], project=project,
                                                           observed=runtime.command_outputs, adaptation=adapt)
                                if reviewing:
                                    prompt += "\n\nТЗ владельца:\n" + prompt_spec(project.spec_content)
                                with bridge.protect_writes(pass_tree, runtime.pending_files, step=local_step):
                                    return await agent.run_with_spec_images(
                                        "execute", prompt + guidance_context, "" if reviewing else context,
                                        local_step=local_step,
                                        workspace=workspace, timeout=attempt_timeout, images=images,
                                        transport_ref=transport_ref, reviewing=reviewing, api_step=api_step,
                                        **({"skip_commit": True} if skip_commit else {}),
                                        step_title="Исправление ошибок проверки" if feedback else None,
                                    )
                            finally:
                                if transport_ref:
                                    await bridge.close_transport(transport_ref)
                                await bridge.clean_project_metadata()

                    async def restore_pass():
                        nonlocal pass_tree, local_step
                        runtime.check_run(run_id)
                        # CLI retries run inside retry_provider, before the
                        # normal result handler can record the first attempt.
                        if local_step and local_step.published:
                            await self.capture_step_files(bridge, runtime, pass_tree, (), local_step)
                            pass_tree = local_step = None
                        runtime.recovery["step_retried"] = True
                        if runtime.continuing_step:
                            await self.save_continuation_progress(project.id, runtime, bridge)
                        else:
                            await self.save_turn(project.id, runtime)
                            await self.restore_checkpoint(project, runtime)
                        await self.traffic(config, "working")

                    data = runtime.recovery
                    cached = data.get("generated")
                    if cached:
                        if cached["agent"] != config.id or cached["step"] != runtime.plan_step:
                            raise WorkspaceConflict("сохранённом результате")
                        result = AgentResult("success", cached["message"], tool_state=cached["tools"])
                        if is_artist:
                            generated = self.image_media(project, planned[1])
                    else:
                        # Freeze the guidance before dispatch; safe transport retries use the same prompt.
                        # Review/approval and cached results must not consume notes.
                        if not reviewing and pending_result is None:
                            guidance_ids, guidance_context = await guidance.for_step(
                                project.id, runtime.guidance_scope, runtime.plan_step,
                                include_prior=True, sessions=async_session_factory,
                            )
                        elif pending_result is None:
                            guidance_context = await guidance.prior_decisions(
                                project.id, runtime.guidance_scope, runtime.plan_step + 1,
                                sessions=async_session_factory,
                            )
                        if (local_final and data.get("local_acceptance") and not feedback and not guidance_ids
                                and await asyncio.to_thread(desktop_acceptance.has_inputs, workspace, steps,
                                                            diagnostics=diagnostic_files.candidates(project, runtime.command_outputs))):
                            # Reuse the normal target and pending-file checks without
                            # dispatching another model request or claiming guidance.
                            pending_result = host_report
                        elif pending_result is None:
                            data.pop("local_acceptance", None)
                            data["in_flight"] = "generation"
                            await self.save_turn(project.id, runtime)
                        runtime.check_run(run_id)
                        result = await self.retry_provider(
                            config, STEP_TITLES["execute"], attempt, restore=restore_pass,
                        )
                        runtime.check_run(run_id)
                        if turn_timeout.expired():
                            raise TimeoutError
                    updates = {}
                    targets.update((result.tool_state or {}).get("written_files", []))
                    if pass_tree:
                        updates = await self.capture_step_files(bridge, runtime, pass_tree, targets, local_step)
                    data.pop("in_flight", None)
                    if adapt and adapt.overlaps and result.status == "success":
                        path, saved_copy = next(iter(adapt.overlaps.items()))
                        if (data.get("owner_retry") or guidance_ids or "LOOMIS_BLOCKED:" in result.message
                                or "LOOMIS_QUESTION:" in result.message):
                            raise WorkspaceConflict(path, saved=saved_copy)
                        data["owner_retry"] = list(adapt.overlaps)
                        adapt.overlaps.clear()
                        data.pop("tool_state", None)
                        data.pop("generated", None)
                        pending_result = None
                        feedback = ("Владелец изменил те же строки. Твоя правка этих файлов не установлена. "
                                    "Прочитай новые версии и выполни задачу с учётом ручных правок. "
                                    "Остальные изменения сохранены. Файлы: "
                                    + json.dumps(data["owner_retry"], ensure_ascii=False))
                        await self.message(project.id, "Loomis", "@All", "team_chat",
                                           f"Сохранил вашу версию «{path}». Подстраиваю работу под неё.")
                        await self.save_turn(project.id, runtime)
                        continue
                    if local_step and local_step.archived:
                        await self.message(project.id, "Loomis", "@All", "terminal",
                                           f"Вывод команд сохранён отдельно от файлов проекта в {local_step.archived}",
                                           step_title="Вывод команд")
                    if result.tool_state is not None and not is_artist:
                        runtime.recovery.setdefault("tool_state", {})[str(config.id)] = result.tool_state
                    # Give the host the last word on local checks. A provider
                    # failure or a defect is never a verification receipt.
                    if (not cached and not feedback and not substep and not guidance_ids
                            and (local_final or local_readme)):
                        stalled = runtime.continuations >= MAX_STEP_CONTINUATIONS and not updates
                        sql_probe = (result.status == "tool_blocked" and result.message.startswith(
                            "Клиент sqlcmd запустился, но подключиться к SQL Server не удалось."))
                        if (local_final and not data.get("local_acceptance")
                                and (sql_probe or (result.status == "success"
                                     and desktop_acceptance.acceptance_impasse(result.message, stalled)))
                                and await asyncio.to_thread(desktop_acceptance.has_inputs, workspace, steps,
                                                            diagnostics=diagnostic_files.candidates(project, runtime.command_outputs))):
                            data["local_acceptance"] = True
                            result = AgentResult("success", host_report, tool_state=result.tool_state)
                        elif (local_readme and result.status == "success"
                              and data.get("step_files", {}).get(expected_path)
                              and await asyncio.to_thread(desktop_acceptance.readme_ready, workspace,
                                                          expected_path, result.message, stalled)):
                            result.message = (
                                "Сделано: подготовлен README. Авторство и снимки экрана не подтверждены.\n"
                                "COMMIT_MSG: Подготовлена инструкция по запуску"
                            )
                    if result.status == "success" and not cached:
                        data["generated"] = {"agent": config.id, "step": runtime.plan_step,
                                             "message": result.message, "tools": result.tool_state}
                        if updates:
                            # Use the versions checked by GitBridge, not a model claim,
                            # cumulative diff or unrelated changes in the working tree.
                            data["generated"]["progress"] = [
                                sha256(json.dumps(item).encode()).hexdigest() for item in updates.items()
                            ]
                        data["result_tree"] = await bridge.work_tree()
                        await self.save_turn(project.id, runtime, guidance_ids=guidance_ids)
                    recent = result.message
                    checks = ""
                    if result.status == "empty_step":
                        if adapt:
                            adapt.check_staged_edits((result.tool_state or {}).get("mismatched_edits", ()))
                        if not reviewing and await self.decompose_stalled_step(
                            project, runtime, config, bridge, task, previous_answer, checkpoint,
                        ):
                            continue
                        raise EmptyStep(result.message)
                    if result.status == "tool_blocked":
                        raise ToolBlocked(None, message=result.message)
                    if result.status in {"outcome_unknown", "interrupted"}:
                        reason = result.message if result.status == "outcome_unknown" else f"{OUTCOME_UNKNOWN}\n{result.message}"
                        await self.pause_uncertain_outcome(project, runtime, config, bridge, reason)
                        return
                    if result.status == "channel_unavailable":
                        # No generation was accepted. An untouched planned task can move
                        # directly to another configured teammate, even before the first diff.
                        # A continuation, a patch or an uncertain worker result cannot.
                        data["remaining_seconds"] = max(0, turn_timeout.when() - clock.time())
                        unstarted = bool(
                            planned and data["remaining_seconds"] > 0 and not (
                                reviewing or patch or is_artist or saved or updates or runtime.continuations
                                or data.get("step_files") or feedback or typed_handoff or result.workspace_patch
                                or result.accounting() != TokenUsage()
                            )
                        )
                        await self.traffic(config, "waiting", result.message, cooldown=True)
                        await self.failover(
                            project, configs, runtime, config, task, handoff, result.message,
                            unstarted=unstarted, stop=not unstarted,
                        )
                        return
                    if is_transient_result(result):
                        raise ProviderUnavailable(f"{result.message or 'Воркер не указал причину сбоя.'} ({result.status})")
                    response = result.message.strip()
                    empty_result = ((result.status == "success" and not response)
                                    or response.rstrip(".") == "Исполнитель не вернул результат")
                    if result.status != "success" and not empty_result:
                        raise RuntimeError(result.message or result.status)
                    verified_by_workspace = False
                    exhausted = response.split("\n", 1)[0] == WORKSPACE_ROUND_EXHAUSTED
                    if empty_result:
                        target = workspace_file(workspace, expected_path) if expected_path != "-" else None
                        blocked = re.search(r"(?m)^LOOMIS_BLOCKED:[ \t]*(.+)$", response)
                        if blocked:
                            raise RuntimeError(blocked[1])
                        target_ready = (
                            target is not None and (
                                target.is_dir() if directory_target else target.is_file()
                                and target.stat().st_size > (500 if target.suffix.lower() == ".docx" else 0)
                            )
                        )
                        changed_files = await bridge.changed_project_files(pass_tree, updates) if pass_tree else []
                        previous_pass = not changed_files and bool(runtime.continuing_step or saved)
                        if previous_pass:
                            changed_files = await bridge.changed_project_files(checkpoint, runtime.recovery.get("step_files", {}))
                        if target_ready:
                            response = result.message = (
                                f"Сделано: {'каталог' if directory_target else 'файл'} "
                                f"`{expected_path}` найден в рабочей папке."
                            )
                            verified_by_workspace = reviewing
                        elif changed_files:
                            files_report = "\n".join(
                                f"{'создан' if status == 'A' else 'обновлён'} файл {path}"
                                for status, path in changed_files
                            )
                            response = result.message = f"Сделано: {files_report}"
                        else:
                            raise RuntimeError("Исполнитель не вернул результат.")
                    needs_input = re.search(r"(?m)^LOOMIS_BLOCKED:[ \t]*\[input\][ \t]*(\S[^\r\n]*)", response)
                    if needs_input and not reviewing and not is_artist:
                        data.pop("generated", None)
                        data["pending_before"] = runtime.pending_files.copy()
                        runtime.ready.clear()
                        await self.save_continuation_progress(project.id, runtime, bridge)
                        reason = (
                            "Для продолжения нужны данные владельца. " + needs_input[1][:800]
                            + " Ответьте в общем чате, начав со слова «Продолжай». Не отправляйте секреты."
                        )
                        await self.traffic(config, "waiting", clear_context=True)
                        await self.status(project.id, "paused", turn_state=runtime.snapshot(),
                                          pause_code="input_required", pause_reason=reason)
                        return
                    continuation = re.search(r"(?m)^[ \t]*STEP_CONTINUE:[ \t]*(.*)$", response)
                    final_report = final_step and re.search(r"(?mi)^[ \t]*Сделано:[ \t]*\S", response)
                    if reviewing and continuation:
                        raise EmptyStep("Ревью не завершено за восемь вызовов инструментов.")
                    if continuation and (exhausted or not final_report):
                        stat = await self.step_diff_stat(bridge, checkpoint)
                        if not reviewing and not is_artist and not stat and (
                            exhausted or runtime.continuations >= MAX_STEP_CONTINUATIONS
                        ):
                            if await self.decompose_stalled_step(
                                project, runtime, config, bridge, task, previous_answer, checkpoint,
                            ):
                                continue
                            raise EmptyStep("Исчерпан лимит шага. В файлах нет изменений.")
                        if exhausted:
                            runtime.recovery["step_retried"] = True
                        stage = "сохранение промежуточного результата"
                        files = stat[:1000]
                        marker = runtime.recovery["step_checkpoint"]
                        committed_checkpoint = False
                        if stat and (exact or skip_commit):
                            runtime.recovery["checkpoint"] = await bridge.work_tree()
                        elif stat:
                            data["commit_count"] = 1
                            await self.save_turn(project.id, runtime)
                            runtime.check_run(run_id)
                            committed_checkpoint = bool(data.get("commits_done")) or await bridge.commit(
                                "chore: сохранён промежуточный результат шага", checkpoint=marker,
                                results=runtime.pending_files, expected_head=runtime.recovery.get("head"),
                            )
                        progress = data.get("generated", {}).get("progress")
                        limit = continuation_limit(data, progress)
                        for key in ("generated", "commit_count", "commits_done"):
                            data.pop(key, None)
                        summary = response.partition("\n")[2] if exhausted else continuation[1]
                        runtime.continuation_note = (
                            f"Изменения с начала шага:\n{files or 'Нет изменений в файлах.'}\n"
                            f"{summary[:1200] or 'Продолжи работу по требованиям текущего шага.'}"
                        )
                        can_continue = runtime.continuations < limit
                        if can_continue:
                            runtime.continuations += 1
                        if committed_checkpoint:
                            runtime.pending_files.clear()
                            runtime.result_files = sorted(set(runtime.result_files).union(
                                p for p, v in runtime.recovery["step_files"].items() if v
                            ))
                            if runtime.recovery["step_files"].get(expected_path.replace("\\", "/")):
                                runtime.recovery["committed_target"] = expected_path
                            runtime.recovery.update(step_files={}, pending_before={}, step_committed=True)
                            head = await bridge.head()
                            runtime.recovery = {**runtime.recovery, "checkpoint": head, "head": head}
                            await self.save_commit_state(project, bridge, runtime, False)
                            await manager.broadcast(project.id, {"type": "git_commit", "project_id": project.id})
                        else:
                            await self.save_turn(project.id, runtime)
                        if can_continue:
                            if exhausted:
                                await self.message(
                                    project.id, config.name, "@All", "team_chat",
                                    (f"Продолжение шага {runtime.continuations} из {MAX_STEP_CONTINUATIONS}."
                                     if runtime.continuations <= MAX_STEP_CONTINUATIONS else
                                     f"Дополнительное продолжение после изменений в файлах "
                                     f"{runtime.continuations - MAX_STEP_CONTINUATIONS} из {MAX_PROGRESS_CONTINUATIONS}."),
                                    config, step_title=STEP_TITLES["execute"],
                                )
                            continue
                        recent = runtime.continuation_note
                        runtime.pending_failover = None
                        # Keep the loop live until failover decides to switch or pause.
                        at_cap = runtime.continuations >= MAX_STEP_CONTINUATIONS + MAX_PROGRESS_CONTINUATIONS
                        detail = ("Достигнут предел дополнительных проходов." if at_cap else
                                  "В последнем проходе нет новых версий файлов.")
                        raise ContinuationLimit(
                            f"Промежуточный результат сохранён. Исчерпаны автопродолжения шага. {detail}"
                        )
                    blocked = re.search(r"(?m)^LOOMIS_BLOCKED:[ \t]*(.+)$", response)
                    if blocked:
                        raise RuntimeError(blocked[1])
                    if "LOOMIS_QUESTION" in response:
                        question = re.fullmatch(r"LOOMIS_QUESTION:[ \t]*(\S[^\r\n]*)", response)
                        if question_allowed and question:
                            clarification = question[1]
                            break
                        recent = ""
                        if rejected_question:
                            raise RuntimeError("Исполнитель повторно нарушил протокол текущего режима.")
                        data.pop("generated", None)
                        rejected_question = True
                        runtime.recovery["step_retried"] = True
                        feedback = "Продолжи текущую задачу с разумным допущением и подготовь файлы."
                        pending_result = None
                        continue
                    if not planned and not reviewing and not await self.step_diff_stat(bridge, checkpoint):
                        if await self.decompose_stalled_step(
                            project, runtime, config, bridge, task, previous_answer, checkpoint,
                        ):
                            continue
                        raise EmptyStep("Шаг завершился без изменений файлов.")
                    if substep:
                        baseline = runtime.recovery.get("substep_baseline")
                        changed = await self.step_diff_stat(bridge, baseline) if baseline else ""
                        if not changed:
                            raise EmptyStep("Подшаг завершился без изменений файлов.")
                        queue.pop(0)
                        runtime.recovery.pop("substep_baseline", None)
                        runtime.recovery.pop("last_pass_changed", None)
                        runtime.continuations = 0
                        runtime.continuation_note = ""
                        runtime.recovery.pop("tool_state", None)
                        runtime.recovery["checkpoint"] = await bridge.work_tree()
                        if queue:
                            data.pop("generated", None)
                        await self.save_turn(project.id, runtime)
                        if queue:
                            continue
                    self.require_plan(project, configs, approved=True)
                    stage = "проверка результата"
                    await sync_workspace()
                    pending_result = result.message
                    quality_logged = False
                    target = workspace_file(workspace, expected_path) if expected_path != "-" else None
                    verify = not is_artist and (final_step or review_next or not planned)
                    if verify:
                        runtime.verification_status = "not_run"
                        runtime.verification_results = []
                        data.pop("verified_checks", None)
                        data["in_flight"] = "verification"
                        await self.save_turn(project.id, runtime)
                    if not verified_by_workspace and target is not None and not (
                        target.is_dir() if directory_target else target.is_file()
                    ):
                        missing = f"Итоговый {'каталог' if directory_target else 'файл'} {expected_path} отсутствует."
                        if reviewing:
                            raise RuntimeError(missing)
                        feedback = f"{missing} Создай его и проверь результат."
                    elif not verify:
                        feedback = None
                    else:
                        # A saved report (including a single-file tool check) cannot attest
                        # to the current dependencies, tool versions or restored remote edits.
                        api_command = mode != "autonomous" and config.provider.lower() not in CLI_PROVIDERS
                        command, feedback = await self.verify_result(
                            project, runtime, max(0, min(attempt_timeout, turn_timeout.when() - clock.time() - 1)),
                            api_command=api_command,
                        )
                        if adapt and (await sync_workspace(feedback or "") or
                                      (feedback and feedback.startswith(("Файлы изменились во время подтверждения",
                                                                        "Дерево проекта меняется во время проверки")))):
                            command, feedback = await self.verify_result(
                                project, runtime, max(0, min(attempt_timeout, turn_timeout.when() - clock.time() - 1)),
                                api_command=api_command,
                            )
                        report = desktop_acceptance.local_report(runtime.verification_results) if local_final else None
                        if not feedback and (report or data.get("local_acceptance")):
                            tree, _ = await asyncio.to_thread(workspace_snapshot, workspace,
                                                              diagnostics=diagnostic_files.candidates(project, runtime.command_outputs))
                            if not report or not all(r.get("tree_id") == tree for r in runtime.verification_results):
                                runtime.verification_status = "not_run"
                                feedback = "Нет подтверждения Release и SQL Server LocalDB для текущих файлов."
                            else:
                                for record in runtime.verification_results:
                                    if record["scope"] == "sql_review":
                                        record["local_acceptance"] = True
                                if data.get("local_acceptance"):
                                    if data.get("preserved_docs"):
                                        report += ("\nДокументация сохранена на диске отдельно от коммита Loomis: "
                                                   + ", ".join(sorted(data["preserved_docs"])))
                                    response = result.message = report + "\nCOMMIT_MSG: Проверка сборки и SQL"
                                else:
                                    result.message += "\n" + report.removeprefix("Сделано: ")
                        if command or feedback:
                            command = command or "Проверка не запускалась."
                            if feedback:
                                feedback = replace_emoji(feedback, replace="").strip() or "Автопроверка выявила ошибки."
                            checks = f"{command}\n{feedback or 'Автопроверка пройдена.'}"
                            label = ("Автопроверка. Исходный запуск." if quality_repairs == 0 else
                                     f"Автопроверка. Попытка самоисправления {quality_repairs}/{MAX_QUALITY_REPAIRS}.")
                            await self.message(
                                project.id, config.name, "@All", "terminal",
                                f"{label}\n{replace_emoji(command, replace='')}\n"
                                f"{feedback or 'Автопроверка пройдена.'}", config,
                                step_title="Результат проверки проекта",
                            )
                            quality_logged = True
                    runtime.check_run(run_id)
                    if turn_timeout.expired():
                        raise TimeoutError
                    data.pop("in_flight", None)
                    if feedback and any(r["scope"] in {"dotnet_build", "sql_review"}
                                        for r in runtime.verification_results):
                        data["repeat_verification"] = True
                    else:
                        data.pop("repeat_verification", None)
                    if quality_logged and await self.pause_missing_check(project, runtime, feedback):
                        await self.traffic(config, "waiting")
                        return
                    unavailable_check = any(item["status"] == "unavailable" or item["scope"] == "missing_check"
                                            for item in runtime.verification_results)
                    if feedback and quality_logged and (
                        reviewing or unavailable_check or runtime.verification_status != "failed"
                    ):
                        runtime.ready.clear()
                        await self.traffic(config, "waiting")
                        await self.status(project.id, "paused", turn_state=runtime.snapshot(),
                                          pause_code=f"verification_{runtime.verification_status}",
                                          pause_reason=feedback[-1800:])
                        return
                    if feedback is None:
                        skipped_review = optional_review_next and bool(checks) and runtime.verification_status == "passed"
                        extra_final_milestone = skipped_review and milestone is not None
                        if skipped_review and exact and milestone is None:
                            milestone = project.target_commit_count
                        stage = "сохранение результата"
                        await bridge.clean_project_metadata()
                        complete = (bool(final_step or skipped_review) if planned else
                                    "LOOMIS_COMPLETE" in response.splitlines()
                                    or bool(re.search(r"(?mi)^Следующий шаг:[ \t]*Завершено[.!]?[ \t]*$", response)))
                        step_files = runtime.recovery.get("step_files", {})
                        if not step_files and not reviewing and (directory_target or expected_path == "-"):
                            unknown = await bridge.changed_project_files(checkpoint)
                            if unknown and not runtime.continuing_step:
                                separate = await asyncio.to_thread(
                                    diagnostic_files.untracked, workspace, [p for _, p in unknown],
                                    diagnostic_files.candidates(project, runtime.command_outputs),
                                )
                                preserved = data.get("preserved_docs") or {}
                                if adapt:
                                    preserved = {**preserved, **adapt.accepted}
                                current = bridge.recorded_changes(checkpoint, await bridge.work_tree()) if preserved else {}
                                for _, path in unknown:
                                    if path in separate:
                                        continue
                                    if path in preserved and current.get(path) == tuple(preserved[path]):
                                        continue
                                    raise WorkspaceConflict(path)
                        files = [p for p, version in step_files.items() if version]
                        if complete:
                            export = self.sole_deliverable(project.spec_content, steps)
                            if export and export not in set(runtime.result_files).union(files):
                                raise WorkspaceConflict(export)
                            bridge.clean_workspace(final=True, deliverable=export)
                            runtime.export_file = export
                        should_commit = not skip_commit and (complete or milestone is not None or patch
                                                             or project.commit_mode == "sequential")
                        data["verified_checks"] = checks
                        data["commit_count"] = 1 + int(extra_final_milestone) if should_commit else 0
                        await self.save_turn(project.id, runtime)
                        if should_commit:
                            subject = re.search(r"(?m)^COMMIT_MSG:[ \t]*([^\r\n]*)", response)
                            names = {name for item in configs for name in (item.name, item.model, item.provider)}
                            done = data.get("commits_done", 0)
                            runtime.check_run(run_id)
                            committed = bool(done) or await bridge.commit(
                                subject[1] if subject else None, forbidden_names=names,
                                final=complete and not patch and not extra_final_milestone,
                                checkpoint=runtime.recovery["step_checkpoint"], fixed_count=milestone is not None,
                                results=runtime.pending_files, expected_head=runtime.recovery.get("head"),
                            )
                            if committed:
                                runtime.pending_files.clear()
                            if extra_final_milestone and done < 2:
                                runtime.check_run(run_id)
                                committed = await bridge.commit(
                                    final=True, checkpoint=runtime.recovery["step_checkpoint"],
                                    fixed_count=True, results={}, expected_head=await bridge.head(),
                                )
                        elif skip_commit:
                            if adapt:
                                for path, version in step_files.items():
                                    if version:
                                        runtime.local_files[path] = tuple(version)
                                    else:
                                        runtime.local_files.pop(path, None)
                            runtime.pending_files = {p: v for p, v in runtime.pending_files.items()
                                                     if p not in step_files}
                        break
                    data.pop("generated", None)
                    data.pop("local_acceptance", None)
                    pending_result = None
                    runtime.recovery["step_retried"] = True
                    if mode == "autonomous":
                        runtime.recovery["verification_feedback"] = feedback
                        if quality_repairs >= MAX_QUALITY_REPAIRS:
                            from backend.bot.keyboards import inline_menu

                            runtime.recovery["verification_paused"] = True
                            runtime.ready.clear()
                            await self.traffic(config, "waiting")
                            await self.status(project.id, "paused", turn_state=runtime.snapshot(),
                                              pause_code="verification_failed",
                                              pause_reason=(f"Исчерпаны попытки самоисправления "
                                                            f"({MAX_QUALITY_REPAIRS}). {feedback[-1800:]}"))
                            await self.notify(
                                project.id,
                                f"Этап приостановлен после трёх попыток самоисправления.\n{feedback[-1800:]}",
                                inline_menu([[("Повторить этап", f"project_action:{project.id}:resume")]]),
                            )
                            return
                        quality_repairs += 1
                        runtime.recovery["quality_repairs"] = quality_repairs
                        await self.save_turn(project.id, runtime)
                    if not quality_logged:
                        await self.message(project.id, config.name, "@All", "terminal", feedback, config,
                                           step_title="Результат проверки проекта")
        except (asyncio.CancelledError, TimeoutError) as exc:
            if isinstance(exc, asyncio.CancelledError) and not runtime.cancelled.is_set():
                raise  # Shutdown keeps the durable in-flight marker for restart recovery.
            if isinstance(exc, TimeoutError) and not turn_timeout.expired():
                raise
            data = runtime.recovery
            if data.get("in_flight") == "generation" and pass_tree:
                paths = set()
                if not local_step or local_step.published is None:
                    changed = bridge.recorded_changes(pass_tree, await bridge.work_tree())
                    paths = {p for p in changed if p in targets or any(
                        p.startswith(t) for t in targets if t.endswith("/")
                    )}
                await self.capture_step_files(bridge, runtime, pass_tree, paths, local_step)
            if data.get("awaiting_dotnet"):
                data["repeat_verification"] = True
            data.pop("in_flight", None)
            data["pending_before"] = runtime.pending_files.copy()
            await self.save_continuation_progress(project.id, runtime, bridge)
            await self.traffic(config, "waiting")
            if isinstance(exc, asyncio.CancelledError):
                raise
            runtime.ready.clear()
            await self.status(project.id, "paused", turn_state=runtime.snapshot(),
                              pause_code="step_timeout", pause_reason="Истёк общий бюджет времени шага.")
            return
        except WorkspaceConflict as exc:
            runtime.ready.clear()
            runtime.recovery.pop("in_flight", None)
            await self.traffic(config, "waiting")
            reason = str(exc)
            if adapt and exc.path in adapt.overlaps:
                reason = (f"Сохранил ваш файл «{exc.path}». Независимо изменить те же строки не удалось. "
                          "Напишите в чате, какую часть нужно сохранить или изменить, и продолжите разработку. "
                          f"Копия для сравнения: {adapt.overlaps[exc.path]}.")
            await self.status(project.id, "paused", turn_state=runtime.snapshot(),
                              pause_code="workspace_conflict", pause_reason=reason)
            return
        except ToolBlocked:
            if runtime.continuing_step:
                await self.save_continuation_progress(project.id, runtime, bridge)
            await self.traffic(config, "waiting")
            raise
        except (ValueError, RuntimeError, *NETWORK_ERRORS) as exc:
            if runtime.cancelled.is_set():
                raise
            runtime.recovery["remaining_seconds"] = max(0, turn_timeout.when() - clock.time())
            runtime.recovery.pop("in_flight", None)
            runtime.recovery.pop("generated", None)
            if not is_artist:
                async with async_session_factory() as session:
                    await record_step_result(session, config, clean=False)
                    await session.commit()
            transient = isinstance(exc, ProviderUnavailable) or is_transient_error(exc)
            error = str(exc) or f"Истёк дедлайн этапа «{stage}» ({attempt_timeout} с)."
            diagnostic, partial_diff = await self.diagnose_failure(
                bridge, checkpoint, config, stage, feedback or recent,
            )
            saved_context = {
                "plan_digest": project.approved_plan_digest, "task": task, "context": context,
                "handoff": handoff, "answer": runtime.answer, "feedback": feedback,
                "diagnostic": diagnostic, "partial_diff": partial_diff,
                "receipt_done": receipt_done, "pending_result": pending_result, "checkpoint": checkpoint,
                "plan_step": runtime.plan_step,
            }
            runtime.retry_agent = None
            if transient:
                if runtime.continuing_step:
                    await self.save_continuation_progress(project.id, runtime, bridge)
                else:
                    await self.restore_checkpoint(project, runtime)
            packet = ""
            try:
                remaining = runtime.recovery.get("decomposed_steps") or (
                    [{"files": [expected_path], "task": task}] if expected_path != "-" else []
                )
                packet = await self.failure_handoff_packet(
                    bridge, checkpoint, remaining, task, checks or feedback or (
                        clean_step_context(summary[:450]) if isinstance(exc, ContinuationLimit) else ""
                    ),
                    committed=runtime.recovery.get("step_committed", False),
                )
            except (RuntimeError, OSError, TimeoutError):
                logger.warning("Failed to check handoff progress for project %s", project.id, exc_info=True)
            await self.traffic(
                config, "error" if is_hard_agent_error(error) else "waiting", error,
                saved_context=None if transient else saved_context, clear_context=transient,
                cooldown=transient,
            )
            await self.failover(
                project, configs, runtime, config, task, handoff, error, transient=transient,
                diagnostic=diagnostic, packet=packet, stop=reviewing or isinstance(exc, EmptyStep),
            )
            return
        runtime.retry_agent = None
        if clarification:
            if runtime.continuing_step:
                await self.save_continuation_progress(project.id, runtime, bridge)
            else:
                if not skip_commit and not runtime.uncommitted_step:
                    await bridge.restore_results(checkpoint, runtime.recovery.get("step_files", {}))
                    runtime.pending_files = {p: tuple(v) if v else None
                                             for p, v in runtime.recovery.get("pending_before", {}).items()}
                if checkpoint and checkpoint.startswith(bridge.tags):
                    await bridge.git("tag", "-d", checkpoint)
                runtime.recovery = {"phase": "turn", "skip_commit": True} if skip_commit else {"phase": "turn"}
            runtime.handoff = (config.id, handoff)
            runtime.pending_question = config.id
            runtime.ready.clear()
            await self.status(project.id, "paused", turn_state=runtime.snapshot(),
                              pause_code="agent_question", pause_reason=clarification)
            await self.traffic(config, "asking", clear_context=True)
            await self.message(project.id, config.name, "@User", "direct", clarification, config)
            await self.notify(project.id, f"{config.name} спрашивает: {clarification}",
                              event_type="question", config=config)
            return
        clean = not (saved or attempted or quality_repairs or runtime.recovery.get("step_retried"))
        runtime.auto_retries = runtime.continuations = 0
        runtime.continuation_note = ""

        async def record_completion(session):
            # The report, statistics and receipt must survive together. Keep the
            # pre-advance cursor until save_commit_state has persisted the new one.
            row = await session.get(Project, project.id)
            state = row.turn_state
            row.turn_state = {**state, "recovery": {**state["recovery"], "recorded": True}}
            session.add(TaskLog(project_id=project.id, agent_id=config.id, sender_name=config.name,
                                operation="completed_step", duration_seconds=0, status="success"))
            if not is_artist:
                await record_step_result(session, config, clean)

        runtime.answer = ""
        runtime.answer_message_id = None
        runtime.handoff = None
        if config.id is not None:
            runtime.last_agent = config.id
            if config.id in runtime.successful_agents:
                runtime.successful_agents.remove(config.id)
            runtime.successful_agents.append(config.id)
        await self.traffic(config, "waiting", clear_context=True)
        if planned:
            if skipped_review:
                runtime.skipped_steps.append(runtime.plan_step + 1)
            runtime.plan_step += 2 if skipped_review else 1
            runtime.patch_media_id = None
            next_config = None if complete else next(item for item in configs if item.name == steps[runtime.plan_step][0])
        elif complete:
            next_config = None
        elif config.id is None:
            next_config = intended
        else:
            ranked = await self.rank_successors(project.id, text_agents, config.id)
            next_config = next((item for item in ranked if item.id not in runtime.successful_agents),
                               ranked[0] if ranked else config)
        stat = "" if complete else await self.step_diff_stat(bridge, checkpoint)
        target = f"@{next_config.name}" if stat else "@All"
        next_step = "Завершено" if complete else f"@{next_config.name}"
        visible_result = re.sub(
            r"(?m)^(?:(?:COMMIT_MSG|STEP_CONTINUE|Следующий шаг):.*|LOOMIS_(?:COMMIT:.*|COMPLETE))[ \t]*$", "", result.message,
        )
        visible_result = re.sub(r"^(?:\s*Сделано:)+\s*", "", visible_result)
        url = re.search(r"(?m)^URL:[ \t]*(http://localhost:([0-9]{1,5}))[ \t]*$", visible_result)
        if url and 0 < int(url[2]) < 65536:
            runtime.result_local_url = url[1]
            runtime.host_port = int(url[2])
            visible_result = visible_result[:url.start()] + visible_result[url.end():]
        if files:
            runtime.result_files = sorted(set(runtime.result_files).union(files))
            runtime.result_github_url = None
        report = (
            f"Сделано: {visible_result.strip()}\n"
            f"Файлы: {', '.join(files[:6]) or 'Нет изменений'}\n"
            f"Следующий шаг: {next_step}"
        )
        if skip_commit:
            report += f"\n{NO_COMMIT_REPORT}"
            runtime.uncommitted_step = True
        elif committed:
            runtime.uncommitted_step = False
        if runtime.result_local_url and (complete or url):
            report += f"\n{runtime.result_local_url}"
        if not runtime.recovery.get("recorded"):
            await self.message(project.id, config.name, target, "team_chat", report, config,
                               step_title=STEP_TITLES["execute"], media=generated, on_record=record_completion,
                               mirror="direct" if patch and runtime.patch_direct else None)
        if complete:
            runtime.ready.clear()
            if patch:
                runtime.patch_media_id = None
                runtime.patch_direct = False
                runtime.answer = ""
        else:
            remaining = steps[runtime.plan_step:runtime.plan_step + 1]
            goal = f"{remaining[0][1]} · {remaining[0][2]}" if remaining else "Продолжи работу по плану."
            packet = HandoffPacket(goal, stat, checks).render()
            runtime.handoff = (next_config.id, packet)
        runtime.recovery = None
        if complete:
            runtime.skip_commit = False
        if committed and project.git_repo_url and (milestone is not None or project.auto_push_mode == "after_each"):
            runtime.recovery = {"phase": "turn", "push_ready": True}
            if milestone is not None:
                runtime.exact_push_final = complete
            else:
                runtime.recovery["auto_push_final"] = complete
            await self.save_commit_state(project, bridge, runtime, complete, pending_push=True)
            await manager.broadcast(project.id, {"type": "git_commit", "project_id": project.id})
            await self.notify(project.id, report, event_type="step_log", config=config, in_team_chat=True)
            if milestone is not None:
                await self.finish_exact_push(project, runtime, bridge)
            else:
                await self.finish_auto_push(project, runtime, bridge)
            return
        if committed:
            await self.save_commit_state(project, bridge, runtime, complete)
            if complete:
                await manager.publish_status(project.id, "review_pending")
            await manager.broadcast(project.id, {"type": "git_commit", "project_id": project.id})
        await self.notify(project.id, report, event_type="step_log", config=config, in_team_chat=True)
        if complete:
            if not committed:
                await self.status(project.id, "review_pending", turn_state=runtime.snapshot())
            await self.announce_review(project)
            return
        if project.autonomy_mode == "step_by_step":
            runtime.ready.clear()
            await self.status(project.id, "paused", turn_state=runtime.snapshot(),
                              pause_code="step_complete", pause_reason="Шаг завершён. Пошаговый режим ожидает подтверждения следующего шага.")
        elif not committed:
            await self.save_turn(project.id, runtime, save_progress=True)
        else:
            await self.save_turn(project.id, runtime)

    async def announce_review(self, project, *, allow_auto=True):
        from backend.bot.keyboards import REVISION_HINT, project_notification_keyboard

        if allow_auto and autonomous_desktop(project):
            fresh, configs = await self.load(project.id)
            state = fresh.turn_state or {}
            records = state.get("verification_results") or []
            if (fresh.status == "review_pending" and autonomous_desktop(fresh)
                    and state.get("verification_status") == "passed"
                    and matrix_status(records) == "passed"
                    and any(r.get("evidence") == "dotnet_release" and r.get("release_dir") for r in records)
                    and all(r.get("evidence") == "localdb" for r in records if r["scope"] == "sql_review")):
                tree, _ = await asyncio.to_thread(workspace_snapshot, self.workspace(fresh),
                                                  diagnostics=diagnostic_files.candidates(fresh))
                if all(r.get("tree_id") == tree for r in records):
                    await self.action_locked(fresh, configs, self.runtime(fresh.id), "confirm_completion")
                    return
        await self.deliver_mobile_project(project, report=project.autonomy_mode == "autonomous")
        await self.notify(project.id, REVISION_HINT, await project_notification_keyboard(project.id), event_type="review")

    async def finish_auto_push(self, project, runtime, bridge, *, manual=False):
        complete = runtime.recovery["auto_push_final"]
        if not project.head_commit or await bridge.head() != project.head_commit:
            raise WorkspaceConflict("HEAD")
        runtime.recovery["in_flight"] = "push"
        await self.save_turn(project.id, runtime, save_progress=True)
        try:
            url = await self.publish_github_step(project, bridge, complete)
        except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
            runtime.ready.clear()
            await self.status(project.id, "paused", turn_state=runtime.snapshot(),
                              pause_code="git_push_failed", pause_reason=self.failure_details(exc, []))
            if manual:
                raise
            return
        if url:
            runtime.result_github_url = url
        runtime.recovery = None
        await self.save_commit_state(project, bridge, runtime, complete)
        if complete:
            runtime.ready.clear()
            await manager.publish_status(project.id, "review_pending")
            await self.announce_review(project)
        elif project.autonomy_mode == "step_by_step":
            runtime.ready.clear()
            await self.status(project.id, "paused", turn_state=runtime.snapshot(), pause_code="step_complete",
                              pause_reason="Шаг завершён. Пошаговый режим ожидает подтверждения следующего шага.")

    async def finish_exact_push(self, project, runtime, bridge, *, manual=False):
        complete = runtime.exact_push_final
        if complete is None:
            return
        if not manual and runtime.commits_disabled(project):
            runtime.exact_push_final = None
            runtime.recovery = None
            if complete:
                runtime.ready.clear()
                runtime.skip_commit = False
                await self.status(project.id, "review_pending", turn_state=runtime.snapshot())
                await self.announce_review(project)
            else:
                await self.save_turn(project.id, runtime)
            return
        data = runtime.recovery or {"phase": "turn"}
        if not manual and (data.get("in_flight") or not data.get("push_ready")):
            await self.pause_uncertain(project, runtime, "Неизвестен результат отправки Git.")
            return
        if not project.head_commit or await bridge.head() != project.head_commit:
            raise WorkspaceConflict("HEAD")
        runtime.recovery = data
        data["in_flight"] = "push"
        await self.save_turn(project.id, runtime, save_progress=True)
        try:
            url = await self.push_linked_repo(project, bridge)
        except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
            runtime.ready.clear()
            await self.status(project.id, "paused", turn_state=runtime.snapshot(),
                              pause_code="git_push_failed", pause_reason=self.failure_details(exc, []))
            await self.message(project.id, "Loomis", "@All", "team_chat",
                               f"Git · ошибка отправки контрольной точки. {exc}", step_title="Git")
            if manual:
                raise
            return
        for key in ("in_flight", "push_ready", "pause_code", "pause_reason"):
            data.pop(key, None)
        runtime.recovery = data if data.keys() - {"phase"} else None
        runtime.exact_push_final = None
        if url:
            runtime.result_github_url = url
        pivot = (runtime.recovery or {}).get("pivot")
        pause = not complete and (manual or (project.autonomy_mode == "step_by_step" and not pivot))
        if complete or pause:
            runtime.ready.clear()
        await self.save_commit_state(project, bridge, runtime, complete)
        if complete:
            await manager.publish_status(project.id, "review_pending")
            await self.announce_review(project)
        elif pause:
            await self.status(project.id, "paused", turn_state=runtime.snapshot(),
                              pause_code="checkpoint_published", pause_reason="Контрольная точка отправлена. Ожидается запуск следующего шага.")

    async def history_bounds(self, session, project_id):
        return {
            model.__tablename__: await session.scalar(select(func.coalesce(func.max(model.id), 0))
                                                       .where(model.project_id == project_id))
            for model in (AgentMessage, TaskLog)
        }

    async def save_commit_state(self, project, bridge, runtime, complete, *, pending_push=False):
        head = await bridge.head()
        async with async_session_factory() as session:
            agents = await session.scalars(select(AgentConfig).where(AgentConfig.project_id == project.id))
            state = {
                "turn": runtime.snapshot(),
                "status": ("finalizing" if complete else "running") if pending_push
                          else ("review_pending" if complete else "paused"),
                "plan_digest": project.plan_digest, "approved_plan_digest": project.approved_plan_digest,
                "history_state": project.history_state, "bounds": await self.history_bounds(session, project.id),
                "agents": {str(agent.id): {
                    "created_at": agent.created_at.isoformat(),
                    "traffic_state": agent.traffic_state, "last_error": agent.last_error,
                    "saved_context_json": agent.saved_context_json,
                    "cooldown_until": agent.cooldown_until.isoformat() if agent.cooldown_until else None,
                } for agent in agents},
            }
            row = await session.get(Project, project.id)
            row.head_commit = project.head_commit = head
            row.turn_state = state["turn"]
            if complete or pending_push or (project.autonomy_mode == "step_by_step" and not runtime.recovery):
                row.status = state["status"]
            await session.merge(CommitState(project_id=project.id, commit_hash=head, state=state))
            await self.capture_progress(session, row)
            await session.commit()
            await self.write_progress(row)
        if pending_push:
            logger.info("Project %s status=%s (ожидается push контрольной точки)", project.id, state["status"])

    async def commits(self, project_id):
        project, _ = await self.load(project_id)
        return await project_git_history(project)

    async def rollback_commit(self, project_id, commit_hash=None):
        if commit_hash is not None and not re.fullmatch(r"[0-9a-fA-F]{7,64}", commit_hash):
            raise ValueError("Некорректный хэш коммита.")
        runtime = self.runtime(project_id)
        async with runtime.execution_lock:
            project, _ = await self.load(project_id)
            if project.status in ACTIVE_STATUSES:
                raise ValueError("Сначала приостановите проект.")
            runtime.restore(project)
            if runtime.exact_push_final is not None:
                raise ValueError("Сначала отправьте текущую контрольную точку.")
            bridge = GitBridge(self.workspace(project), project.id)
            commits = await bridge.commits()
            if commit_hash is None:
                if project.status not in PATCH_READY_STATUSES | {"paused"}:
                    raise ValueError("Откат недоступен в текущем статусе.")
                if len(commits) < 2:
                    raise ValueError("Предыдущего коммита нет.")
                commit_hash = commits[1]["hash"]
            matches = [entry for entry in commits if entry["hash"].startswith(commit_hash.lower())]
            if len(matches) != 1:
                raise ValueError("Коммит отсутствует в истории проекта или хэш неоднозначен.")
            entry = matches[0]
            target = entry["hash"]
            previous_head = commits[0]["hash"]
            if target == previous_head:
                raise ValueError("Этот коммит уже текущий.")
            subject = entry["message"].split("\n", 1)[0]
            await self.cancel_gate(runtime)
            runtime.ready.clear()
            async with async_session_factory() as session:
                row = await session.get(Project, project.id)
                snapshot = await session.get(CommitState, (project.id, target))
                agents = list(await session.scalars(select(AgentConfig).where(AgentConfig.project_id == project.id)))
                bounds = await self.history_bounds(session, project.id)
                if snapshot is None:
                    # Imported commits predate Loomis snapshots. Recover history using the Git timestamp.
                    state = {"bounds": {}, "agents": {}}
                    for model, date in ((AgentMessage, AgentMessage.created_at), (TaskLog, TaskLog.started_at)):
                        state["bounds"][model.__tablename__] = await session.scalar(
                            select(func.coalesce(func.max(model.id), 0)).where(
                                model.project_id == project.id,
                                date <= entry["created_at"].astimezone(timezone.utc),
                            )
                        )
                else:
                    state = snapshot.state
                row.history_state = {
                    name: merge_ranges((state.get("history_state") or {}).get(name, []),
                                       state["bounds"][name] + 1, end)
                    for name, end in bounds.items()
                }
                row.head_commit = target
                row.turn_state = state.get("turn")
                row.plan_digest = state.get("plan_digest")
                row.approved_plan_digest = state.get("approved_plan_digest")
                row.status = state.get("status") or ("planning" if project.status != "draft" else "draft")
                if row.plan_digest and row.plan_digest != self.plan_digest(row):
                    # A chat patch appends an entry without changing the approved prefix.
                    plan = row.plan_content or ""
                    while plan:
                        previous, separator, tail = plan.rpartition("\n\n- [loomis] @")
                        if not separator or "\n" in tail or f" | - | {PATCH_TASK}" not in tail:
                            break
                        if sha256(previous.encode("utf-8")).hexdigest() == row.plan_digest:
                            row.plan_content = previous
                            break
                        plan = previous
                if row.plan_digest and row.plan_digest != self.plan_digest(row):
                    row.plan_digest = row.approved_plan_digest = None
                    row.turn_state = None
                    row.status = "planning"
                for agent in agents:
                    saved = state["agents"].get(str(agent.id), {})
                    if saved.get("created_at") != agent.created_at.isoformat():
                        saved = {}
                    agent.traffic_state = saved.get("traffic_state", "waiting")
                    agent.last_error = saved.get("last_error")
                    agent.saved_context_json = None
                    until = saved.get("cooldown_until")
                    agent.cooldown_until = datetime.fromisoformat(until) if until else None
                if row.turn_state:
                    row.turn_state = {
                        **row.turn_state, "handoff": None, "answer": "", "pending_question": None,
                        "pending_failover": None, "retry_agent": None, "auto_retries": 0,
                        "continuations": 0, "continuation_note": "", "recovery": None,
                    }
                notification = AgentMessage(
                    project_id=project.id, sender_name="Loomis", target_name="@All", channel="team_chat",
                    content=(f"Откат проекта до коммита {entry['short_hash']}: {subject}. "
                             "Состояние файлов и контекст агентов возвращены к этой точке."),
                    step_title="Git",
                )
                if row.status in {"paused", "interrupted"}:
                    step = (row.turn_state or {}).get("plan_step", 0) + 1
                    notification.content += (
                        f"\nРазработка приостановлена: восстановлен статус контрольной точки "
                        f"{entry['short_hash']}. [checkpoint_restored, шаг {step}]"
                    )
                    logger.info("Project %s %s", project_id, notification.content)
                session.add(notification)
                await session.flush()
                row.history_state = {
                    **row.history_state,
                    "rollback_prompt_bounds": {**bounds, AgentMessage.__tablename__: notification.id},
                }
                workspace_state = await bridge.snapshot(cleanup=False)
                try:
                    await bridge.reset(target, clean=True)
                    if row.approved_plan_digest:
                        await self.capture_progress(session, row)
                    await session.commit()
                except (OSError, RuntimeError, TimeoutError, SQLAlchemyError, asyncio.CancelledError):
                    await bridge.reset(previous_head)
                    await bridge.restore(workspace_state)
                    raise
                if row.approved_plan_digest:
                    await self.write_progress(row)
            fresh = Runtime()
            fresh.restore(row)
            runtime.last_agent = fresh.last_agent
            runtime.handoff = fresh.handoff
            runtime.successful_agents = fresh.successful_agents
            runtime.pending_question = fresh.pending_question
            runtime.pending_failover = fresh.pending_failover
            runtime.retry_agent = fresh.retry_agent
            runtime.plan_step = fresh.plan_step
            runtime.skipped_steps = fresh.skipped_steps
            runtime.patch_media_id = fresh.patch_media_id
            runtime.superseded_steps = fresh.superseded_steps
            runtime.patch_direct = fresh.patch_direct
            runtime.exact_push_final = fresh.exact_push_final
            runtime.skip_commit = fresh.skip_commit
            runtime.uncommitted_step = fresh.uncommitted_step
            runtime.auto_retries = fresh.auto_retries
            runtime.continuations = fresh.continuations
            runtime.continuation_note = fresh.continuation_note
            runtime.recovery = fresh.recovery
            runtime.answer = fresh.answer
            runtime.answer_message_id = fresh.answer_message_id
            runtime.pending_files = fresh.pending_files
            runtime.command_outputs = fresh.command_outputs
            runtime.owner_bases = fresh.owner_bases
            runtime.owner_lines = fresh.owner_lines
            runtime.local_files = fresh.local_files
            runtime.export_file = fresh.export_file
            runtime.result_files = fresh.result_files
            runtime.verification_status = fresh.verification_status
            runtime.verification_results = fresh.verification_results
            runtime.review_base = fresh.review_base
            runtime.result_github_url = fresh.result_github_url
            runtime.restored = True
            await manager.broadcast(project_id, {"type": "history_changed", "project_id": project_id})
            await manager.broadcast(project_id, message_event(notification, None))
            await manager.publish_status(project_id, row.status)
            for agent in agents:
                await self.publish_traffic(agent)
            return {"status": row.status, "commit_hash": target, "context_restored": snapshot is not None}

    async def push_project(self, project_id):
        runtime = self.runtime(project_id)
        async with runtime.execution_lock:
            project, _ = await self.load(project_id)
            if project.status in ACTIVE_STATUSES:
                raise ValueError("Сначала приостановите проект.")
            finish_only = project.auto_push_mode == "manual_finish" or project.commit_mode == "single_preset"
            if finish_only and project.status != "completed":
                raise ValueError("Сначала завершите проект.")
            bridge = GitBridge(self.workspace(project), project.id)
            runtime.restore(project)
            if runtime.exact_push_final is not None:
                await self.finish_exact_push(project, runtime, bridge, manual=True)
                return runtime.result_github_url
            if "auto_push_final" in (runtime.recovery or {}):
                await self.finish_auto_push(project, runtime, bridge, manual=True)
                return runtime.result_github_url
            await bridge.clean_project_metadata()
            url = await self.push_linked_repo(project, bridge)
            if url and project.turn_state:
                runtime.restore(project)
                runtime.result_github_url = url
                await self.save_turn(project_id, runtime)
            await self.message(project_id, "Loomis", "@All", "team_chat", "Git · коммит отправлен.",
                               step_title="Git")
            return url

    async def push_linked_repo(self, project, bridge):
        if not project.git_repo_url:
            raise ValueError("Привяжите удалённый репозиторий.")
        if not await bridge.head():
            raise ValueError("В проекте пока нет коммитов.")
        if not is_github_repo(project.git_repo_url):
            await bridge.push_main(project.git_repo_url)
            return
        async with async_session_factory() as session:
            encrypted_token = await session.scalar(select(User.github_token).where(User.id == project.owner_id))
        if not encrypted_token:
            raise ValueError("Подключите GitHub.")
        token = github_token(encrypted_token)
        if await bridge.system_git() is None:
            await push_project_github(bridge, project.git_repo_url, token, system_git=False)
        else:
            await bridge.push_github_main(project.git_repo_url, token)
        return f"https://github.com/{github_repo_name(project.git_repo_url)}/commit/{await bridge.head()}"

    async def publish_github_step(self, project, bridge, complete):
        if not project.git_repo_url:
            return
        await bridge.clean_project_metadata()
        url = await self.push_linked_repo(project, bridge)
        status = "Git · итоговый коммит отправлен в main." if complete else "Git · коммит шага отправлен в main."
        await self.message(project.id, "Loomis", "@All", "team_chat", status, step_title="Git")
        await self.notify(project.id, status, event_type="step_log", in_team_chat=True)
        return url

    async def diagnose_failure(self, bridge, checkpoint, config, stage, last_output):
        notes = [f"Этап: {stage}."]
        diff = ""
        try:
            status = await bridge.git("status", "--short", "--untracked-files=all")
            changes = await self.step_diff_stat(bridge, checkpoint) if checkpoint else ""
            if checkpoint:
                diff = await bridge.diff(checkpoint)
            notes.append(f"Изменения в репозитории:\n{(changes or status or 'Нет изменений')[:900]}")
            if status and status != changes:
                notes.append(status[:500])
        except (RuntimeError, OSError, TimeoutError):
            notes.append("Не удалось собрать полный git diff.")
        if not last_output:
            async with async_session_factory() as session:
                project = await session.get(Project, config.project_id)
                last_output = await session.scalar(select(AgentMessage.content).where(
                    AgentMessage.project_id == config.project_id, AgentMessage.agent_id == config.id,
                    AgentMessage.channel == "terminal", prompt_history_visible(project, AgentMessage),
                ).order_by(AgentMessage.id.desc()).limit(1))
        if last_output:
            notes.append(f"Последний вывод: {truncate_words(last_output.strip(), 600, tail=True)}")
        return "\n".join(notes), diff[:20000]

    async def rank_successors(self, project_id, available, excluded_id):
        _, current = await self.load(project_id)
        now = datetime.now(timezone.utc)
        eligible = {
            item.id: item for item in current if item.id != excluded_id
            and item.traffic_state != "error" and outside_cooldown(item, now)
        }
        return await rank_configs([eligible[item.id] for item in available if item.id in eligible])

    @staticmethod
    async def step_diff_stat(bridge, baseline):
        return await bridge.work_diff(baseline, "--stat", "--stat-count=10")

    async def failure_handoff_packet(self, bridge, checkpoint, queue, task, notes, *, committed=False):
        if not checkpoint or not (committed or await bridge.git("status", "--porcelain", "--untracked-files=all")):
            return ""
        stat = await self.step_diff_stat(bridge, checkpoint)
        goal = "\n".join(f"- {', '.join(item['files'])} · {item['task']}" for item in queue[:8]) or task
        return HandoffPacket(goal, stat, notes).render() if stat else ""

    async def decompose_stalled_step(self, project, runtime, config, bridge, task, answer, checkpoint):
        recovery = runtime.recovery
        if recovery.get("decomposition_attempted") or await self.step_diff_stat(bridge, checkpoint):
            return False
        recovery["decomposition_attempted"] = True
        recovery.pop("generated", None)
        recovery["in_flight"] = "decompose"
        await self.save_turn(project.id, runtime)
        tree = await project_tree_map(bridge)
        try:
            result = await ProjectAgent(self, project, config).run_once(
                "decompose",
                "Разбей текущую задачу на 2–8 последовательных операций по 1–2 файлам. "
                'Верни только JSON: [{"files":["путь"],"task":"конкретная правка"}]. '
                "Пути должны быть относительными. Учитывай исходный запрос и текущий шаг. "
                "Не выполняй работу и не вызывай инструменты.\n\n"
                f"Текущая задача: {task}\nИсходный запрос: {answer or prompt_spec(project.spec_content) or task}",
                tree, timeout=30,
            )
            if result.status != "success":
                return False
            raw = re.sub(r"^\x60\x60\x60(?:json)?\s*|\s*\x60\x60\x60$", "", result.message.strip(), flags=re.I)
            queue = json.loads(raw)
            if not isinstance(queue, list) or not 2 <= len(queue) <= 8:
                return False
            for item in queue:
                if (not isinstance(item, dict) or set(item) != {"files", "task"}
                        or not isinstance(item["task"], str) or not item["task"].strip()
                        or not isinstance(item["files"], list) or not 1 <= len(item["files"]) <= 2
                        or not all(isinstance(path, str) and path.strip() for path in item["files"])):
                    return False
                for path in item["files"]:
                    project_path(bridge.workspace, path)
        except (ValueError, OSError, RuntimeError, *NETWORK_ERRORS):
            return False
        finally:
            recovery.pop("in_flight", None)
        recovery["decomposed_steps"] = queue
        recovery.pop("tool_state", None)
        runtime.continuations = 0
        runtime.continuation_note = ""
        await self.save_turn(project.id, runtime)
        return True

    async def failover(self, project, available, runtime, broken, task, handoff, error, *,
                       diagnostic="", transient=False, packet="", stop=False, unstarted=False):
        attempts = runtime.recovery.setdefault("failed_agents", [])
        if broken.id not in attempts:
            attempts.append(broken.id)
        candidates = [
            item for item in available if item.id not in attempts
            and (item.agent_role_type == "image_gen") == (broken.agent_role_type == "image_gen")
            and (not item.settings.get("worker") or worker_online(item))
        ]
        handoffs = runtime.recovery.get("step_handoffs", 0)
        if stop or not (packet or unstarted) or handoffs >= MAX_STEP_HANDOFFS:
            candidates = []
        if candidates:
            plan = project.plan_content or ""
            terms = set(re.findall(r"[\w.-]{4,}", f"{error}\n{diagnostic}".lower()))
            sections = re.split(r"(?m)(?=^#{1,6}\s)", plan.lower())
            lines = plan.lower().splitlines()

            def relevance(item):
                name = re.compile(rf"(?<!\w){re.escape(item.name.lower())}(?!\w)")
                role = " ".join([section for section in sections if name.search(section.partition("\n")[0])]
                                + [line for line in lines if name.search(line)])
                words = set(re.findall(r"[\w.-]{4,}", role))
                return len(terms & words), item.id in runtime.successful_agents

            ranked = await self.rank_successors(
                project.id, sorted(candidates, key=relevance, reverse=True), broken.id,
            )
            successor = ranked[0] if ranked else None
        else:
            successor = None
        runtime.last_agent = broken.id
        if successor is None:
            runtime.handoff = (broken.id, handoff)
            if runtime.continuations >= MAX_STEP_CONTINUATIONS:
                await self.cancel_project_work(runtime)
            else:
                runtime.ready.clear()
            runtime.recovery = {**(runtime.recovery or {}), "pause_reason": error}
            await self.status(project.id, "paused", turn_state=runtime.snapshot(),
                              pause_code="failover_unavailable", pause_reason=f"{broken.name}: {error}\n{diagnostic}".strip())
            report = f"{broken.name}: {error}\n{diagnostic}"
            if not stop and not (packet or unstarted):
                report += "\nВ рабочей папке нет изменений текущего шага для передачи."
            elif not stop and handoffs >= MAX_STEP_HANDOFFS:
                report += "\nДостигнут предел передач этого шага. Проверьте результат перед продолжением."
            elif not stop:
                report += "\nНет другого доступного агента, который ещё не пробовал выполнить этот шаг."
            await self.message(project.id, broken.name, "@All", "team_chat", report, broken)
            await self.notify(project.id, report, event_type="step_log", config=broken,
                              in_team_chat=True)
            return
        report = f"Передача эстафеты @{successor.name}\n{error if unstarted else packet}"
        runtime.recovery["step_handoffs"] = handoffs + 1
        runtime.recovery.pop("last_pass_changed", None)
        runtime.continuations = 0
        runtime.recovery.pop("tool_state", None)
        runtime.continuation_note = ""
        runtime.handoff = (successor.id, handoff if unstarted else packet)
        if project.failover_mode != "auto" and not transient:
            runtime.pending_failover = f"{broken.name}: {error}\nПередать задачу @{successor.name}?"
            await self.pause_for_approval(project, runtime, runtime.pending_failover, "failover", broken)
        else:
            await self.save_turn(project.id, runtime)
        await self.message(project.id, broken.name, f"@{successor.name}", "team_chat", report, broken)
        await self.notify(project.id, report, event_type="step_log", config=broken,
                          in_team_chat=True)

    async def stop(self, project_id):
        runtime = self.runtimes.get(project_id)
        if runtime:
            await self.cancel_project_work(runtime)
            async with runtime.execution_lock:
                if self.runtimes.get(project_id) is runtime:
                    self.runtimes.pop(project_id)

    async def cancel_project_work(self, runtime):
        runtime.ready.clear()
        current = asyncio.current_task()
        tasks = [task for task in (runtime.task, runtime.council, runtime.gate)
                 if task and task is not current and not task.done()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def background_reply(self, reply):
        task = asyncio.create_task(reply)
        self.replies.add(task)

        def finished(task):
            self.replies.discard(task)
            if not task.cancelled() and task.exception():
                logger.error("Telegram reply failed", exc_info=task.exception())

        task.add_done_callback(finished)

    async def shutdown(self):
        replies = tuple(self.replies)
        for task in replies:
            task.cancel()
        await asyncio.gather(*replies, return_exceptions=True)
        if self.recovery_delivery:
            self.recovery_delivery.cancel()
            await asyncio.gather(self.recovery_delivery, return_exceptions=True)
            self.recovery_delivery = None
        await asyncio.gather(*(self.stop(key) for key in tuple(self.runtimes)))


orchestrator = Orchestrator()

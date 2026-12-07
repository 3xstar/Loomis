import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Literal


PLAN_LIMIT_ERROR = "Не удалось завершить план в пределах лимита."
EMPTY_WORKSPACE_PLAN = (
    "Рабочая папка пуста, кроме служебного каталога .git. Не вызывай инструменты чтения "
    "или листинга файлов. Сразу верни полный план в одном ответе."
)


def is_hard_agent_error(message):
    return bool(re.search(
        r"(?:^|\b(?:http|status(?: code)?|error code)\s*[:=]?\s*)(?:401|402|404)\b|"
        r"api[- ]ключ.*невер|неверн.*api[- ]ключ|модель не найдена|invalid api key|"
        r"model not found|insufficient_quota|insufficient (?:funds|balance)|закончились средства",
        message or "", re.I,
    ))


def is_soft_agent_error(message):
    if is_hard_agent_error(message):
        return False
    return bool(re.search(
        r"\b429\b|rate.limit|too many requests|ограничил частоту|таймаут|timeout|"
        r"timed out|ист[её]к дедлайн|в пределах лимита|лимит (?:раундов|токенов)|"
        r"(?:round|token) limit", message or "", re.I,
    ))


@dataclass
class AgentResult:
    status: Literal["success", "timeout", "network_error", "rate_limit", "tool_blocked", "error", "unsupported_media"]
    message: str
    tokens: int = 0
    terminal: str | None = None
    cacheable: bool = False


class BaseAgent(ABC):
    @abstractmethod
    async def execute_task(self, prompt: str, work_dir: Path, timeout: float) -> AgentResult:
        ...

    @abstractmethod
    async def ask_question(self, question: str, context: str) -> AgentResult:
        ...

    async def participate_in_meeting(self, history: str) -> AgentResult:
        return await self.ask_question("Summarize progress, blockers and your proposed next responsibility.", history)

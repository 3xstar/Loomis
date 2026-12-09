from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .provider_errors import is_fatal_provider_error as is_hard_agent_error
from .provider_errors import is_transient_error as is_soft_agent_error


PLAN_LIMIT_ERROR = "Не удалось завершить план в пределах лимита."
EMPTY_WORKSPACE_PLAN = (
    "Рабочая папка пуста, кроме служебного каталога .git. Не вызывай инструменты чтения "
    "или листинга файлов. Сразу верни полный план в одном ответе."
)


@dataclass
class AgentResult:
    status: Literal["success", "timeout", "network_error", "transient_error", "rate_limit", "tool_blocked", "error", "unsupported_media"]
    message: str
    tokens: int = 0
    terminal: str | None = None
    cacheable: bool = False
    tool_state: dict | None = None
    workspace_patch: str | None = None


class BaseAgent(ABC):
    @abstractmethod
    async def execute_task(self, prompt: str, work_dir: Path, timeout: float) -> AgentResult:
        ...

    @abstractmethod
    async def ask_question(self, question: str, context: str) -> AgentResult:
        ...

    async def participate_in_meeting(self, history: str) -> AgentResult:
        return await self.ask_question("Summarize progress, blockers and your proposed next responsibility.", history)

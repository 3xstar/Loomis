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


@dataclass(frozen=True)
class TokenUsage:
    """Input includes provider cache reads and writes. Total may include unclassified tokens."""
    total: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    usage_unknown: bool = False

    def __add__(self, other):
        return TokenUsage(self.total + other.total, self.input_tokens + other.input_tokens,
                          self.output_tokens + other.output_tokens,
                          self.cache_read_tokens + other.cache_read_tokens,
                          self.cache_write_tokens + other.cache_write_tokens,
                          self.usage_unknown or other.usage_unknown)

    @classmethod
    def parse(cls, raw):
        def field(source, key):
            return source.get(key) if isinstance(source, dict) else getattr(source, key, None)

        def count(source, *keys):
            for key in keys:
                value = field(source, key)
                if type(value) is int and value >= 0:
                    return value
            return None

        details = field(raw, "prompt_tokens_details") or field(raw, "input_tokens_details")
        read = count(raw, "cache_read_tokens", "cached_input_tokens", "cachedContentTokenCount",
                     "cache_read_input_tokens") or count(details, "cached_tokens") or 0
        write = count(raw, "cache_write_tokens", "cache_creation_input_tokens") or 0
        prompt = count(raw, "prompt_tokens", "promptTokenCount")
        if prompt is None:
            # Anthropic alone reports uncached input separately from both cache counters.
            prompt = count(raw, "input_tokens")
            if prompt is not None:
                prompt += (count(raw, "cache_read_input_tokens") or 0) + (count(raw, "cache_creation_input_tokens") or 0)
        output = count(raw, "completion_tokens", "output_tokens", "candidatesTokenCount")
        total = count(raw, "total", "total_tokens", "totalTokenCount")
        unknown = field(raw, "usage_unknown") is True or (total is None and (prompt is None or output is None))
        if total == 0 and (prompt or output or read or write):
            # A zero placeholder must not erase known usage.
            total, unknown = None, True
        return cls(total if total is not None else (prompt or 0) + (output or 0),
                   prompt or 0, output or 0, read, write, unknown)


@dataclass
class AgentResult:
    status: Literal["success", "timeout", "network_error", "transient_error", "rate_limit", "outcome_unknown",
                    "channel_unavailable", "tool_blocked", "error", "unsupported_media"]
    message: str
    tokens: int = 0
    terminal: str | None = None
    cacheable: bool = False
    tool_state: dict | None = None
    workspace_patch: str | None = None
    usage: TokenUsage | None = None

    def accounting(self):
        return self.usage or TokenUsage(total=self.tokens, usage_unknown=not self.tokens)


class BaseAgent(ABC):
    @abstractmethod
    async def execute_task(self, prompt: str, work_dir: Path, timeout: float) -> AgentResult:
        ...

    @abstractmethod
    async def ask_question(self, question: str, context: str) -> AgentResult:
        ...

    async def participate_in_meeting(self, history: str) -> AgentResult:
        return await self.ask_question("Summarize progress, blockers and your proposed next responsibility.", history)

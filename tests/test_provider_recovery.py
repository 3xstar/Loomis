"""A worker of uncertain outcome must not roll back and restart automatically."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.core import orchestrator as module


@pytest.mark.parametrize(("status", "tokens", "usage_unknown"), [
    ("interrupted", 37, True),
    ("transient_error", 0, True),
    ("timeout", 0, False),
    ("rate_limit", 12, False),
])
def test_cli_uncertainty_never_restores_or_restarts(status, tokens, usage_unknown):
    engine = module.Orchestrator()
    engine.retry_notice = AsyncMock()
    cli = SimpleNamespace(provider=next(iter(module.CLI_PROVIDERS)))
    usage = module.TokenUsage(total=tokens, usage_unknown=usage_unknown)
    attempt = AsyncMock(return_value=module.AgentResult(
        status, "Worker response lost", tokens=tokens, usage=usage, tool_state={"written_files": ["game.tscn"]},
    ))
    restore = AsyncMock()
    result = asyncio.run(engine.retry_provider(cli, "Development", attempt, restore=restore))
    assert result.status == "outcome_unknown"
    assert result.tokens == result.accounting().total == tokens
    assert result.accounting().usage_unknown
    assert result.tool_state["written_files"] == ["game.tscn"]
    attempt.assert_awaited_once()
    restore.assert_not_awaited()
    engine.retry_notice.assert_not_awaited()


def test_cli_rejected_zero_cost_attempt_can_retry():
    engine = module.Orchestrator()
    engine.retry_notice = AsyncMock()
    cli = SimpleNamespace(provider=next(iter(module.CLI_PROVIDERS)))
    attempt = AsyncMock(side_effect=[
        module.AgentResult("rate_limit", "Explicit rejection", usage=module.TokenUsage()),
        module.AgentResult("success", "Done"),
    ])
    restore = AsyncMock()
    result = asyncio.run(engine.retry_provider(cli, "Development", attempt, restore=restore))
    assert result.status == "success"
    assert attempt.await_count == 2
    restore.assert_awaited_once()
    engine.retry_notice.assert_awaited_once()


@pytest.mark.parametrize("message,usage,terminal", [
    ("HTTP 429", module.TokenUsage(), "HTTP 524"),
    ("HTTP 524", module.TokenUsage(), None),
    ("HTTP 429", module.TokenUsage(input_tokens=15), None),
    ("HTTP 429", module.TokenUsage(cache_read_tokens=4), None),
    ("HTTP 429", module.TokenUsage(usage_unknown=True), None),
])
def test_inconsistent_cli_rejection_is_not_replayed(message, usage, terminal):
    engine = module.Orchestrator()
    engine.retry_notice = AsyncMock()
    cli = SimpleNamespace(provider="cli")
    attempt = AsyncMock(side_effect=[
        module.AgentResult("rate_limit", message, usage=usage, terminal=terminal),
        module.AgentResult("success", "unexpected replay"),
    ])
    restore = AsyncMock()
    result = asyncio.run(engine.retry_provider(cli, "Development", attempt, restore=restore))
    attempt.assert_awaited_once()
    restore.assert_not_awaited()
    assert result.status == "outcome_unknown"
    assert result.accounting().usage_unknown

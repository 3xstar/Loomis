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


@pytest.mark.parametrize("detail,expected", [
    ("HTTP 429", "rate_limit"),
    ("HTTP 429\\n524 Gateway Timeout", "transient_error"),
    ('HTTP 429\\n{"status_code":524}', "transient_error"),
])
def test_real_cli_classification_with_explicit_zero(monkeypatch, tmp_path, detail, expected):
    from worker.adapters import cli_adapter
    monkeypatch.setattr(cli_adapter, "authorize_command", AsyncMock())
    summary = '{"type":"result","usage":{"total_tokens":0}}'
    run = AsyncMock(return_value=(1, summary, detail.replace("\\n", "\n")))
    monkeypatch.setattr(cli_adapter, "run_shell", run)
    result = asyncio.run(cli_adapter.CliAgent("mock")._run("mock", "", tmp_path, 10))
    assert result.status == expected


@pytest.mark.parametrize("output", ["", '{"type":"result","usage":{"total_tokens":0}}',
                                   '{"type":"turn.completed","usage":{"total_tokens":17}}'])
def test_cli_relay_outage_never_relaunches_or_exposes_diagnostics(monkeypatch, tmp_path, output):
    from worker.adapters import cli_adapter
    detail = ("unexpected status 503 Service Unavailable: No channel is available for model "
              "private in group default right now. (request id: private-test), "
              "url: https://example.invalid/v1/responses?key=private, cf-ray: private")
    monkeypatch.setattr(cli_adapter, "authorize_command", AsyncMock())
    run = AsyncMock(return_value=(1, output, detail))
    monkeypatch.setattr(cli_adapter, "run_shell", run)
    agent = cli_adapter.CliAgent("mock")
    engine = module.Orchestrator()
    engine.retry_notice = AsyncMock()
    result = asyncio.run(engine.retry_provider(
        SimpleNamespace(provider="cli"), "Development", lambda: agent._run("mock", "", tmp_path, 10)
    ))
    assert result.status == "outcome_unknown" and result.accounting().usage_unknown
    assert result.tokens == (17 if "turn.completed" in output else 0)
    assert "HTTP 503" in result.message and "канал" in result.message
    assert "private" not in result.message + result.terminal
    run.assert_awaited_once()

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from backend.core import orchestrator as module
from worker.adapters.api_adapter import ApiAgent
from worker.adapters.base import AgentResult


@pytest.mark.parametrize("configured_title", [True, False])
def test_large_patch_starts_with_decomposition(monkeypatch, configured_title):
    engine = module.Orchestrator()
    project = SimpleNamespace(
        id=17, owner_id=1, plan_content="", verbosity_level="concise", autonomy_mode="autonomous",
    )
    config = SimpleNamespace(
        id=1, name="Architect", provider="openai", model="model", settings={},
        agent_role_type="developer", traffic_state="ready", cooldown_until=None,
    )
    runtime = engine.runtime(project.id)
    request = "Обнови обработку входящих сообщений и добавь проверку результата. " * 30
    steps = ["Обновить обработчик", "Проверить результат"]
    agent = ApiAgent("model", "https://example.com")
    completion = AsyncMock(return_value=AgentResult("success", json.dumps(steps)))
    monkeypatch.setattr(agent, "complete_chat", completion)
    build_agent = Mock(return_value=agent)
    monkeypatch.setattr(module, "build_agent", build_agent)
    monkeypatch.setattr(module, "require_environment", AsyncMock())
    monkeypatch.setattr(module, "rank_configs", AsyncMock(return_value=[config]))
    monkeypatch.setattr(module, "score_model_capability", lambda *args: SimpleNamespace(tier=1))
    monkeypatch.setattr(module, "count_tokens", AsyncMock())
    monkeypatch.setattr(module, "record_model_result", AsyncMock())
    if not configured_title:
        monkeypatch.delitem(module.STEP_TITLES, "decompose")

    @asynccontextmanager
    async def session_factory():
        yield SimpleNamespace(add=Mock(), commit=AsyncMock())

    monkeypatch.setattr(module, "async_session_factory", session_factory)
    engine.workspace = Mock()
    engine.load = AsyncMock(return_value=(project, [config]))
    engine.message = AsyncMock()
    engine.status = AsyncMock()
    engine.wake = Mock()

    result = asyncio.run(engine.start_chat_patch(project, runtime, config, request, channel="team_chat"))

    assert result["status"] == "queued"
    assert all(step in project.plan_content for step in steps)
    assert request in completion.await_args.args[0][0]["content"]
    assert "JSON" in build_agent.call_args.kwargs["instruction"]
    expected_title = "Декомпозиция задачи" if configured_title else "decompose"
    assert engine.message.await_args_list[0].kwargs["step_title"] == expected_title
    engine.wake.assert_called_once_with(project.id, runtime)

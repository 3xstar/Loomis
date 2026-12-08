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


@pytest.mark.parametrize("repeat_task", [False, True])
def test_new_chat_task_clears_interrupted_step_and_failover(tmp_path, monkeypatch, repeat_task):
    engine = module.Orchestrator()
    prefix = "- [loomis] @Architect | - | Подготовка"
    project = SimpleNamespace(
        id=17, status="paused", plan_content=f"{prefix}\n- [loomis] @Architect | - | Старый шаг",
        autonomy_mode="autonomous", commit_mode="auto", turn_state=None,
    )
    project.plan_digest = project.approved_plan_digest = engine.plan_digest(project)
    config = SimpleNamespace(
        id=1, name="Architect", agent_role_type="developer", traffic_state="waiting",
        cooldown_until=None, last_error="Старый блокер", saved_context_json={"task": "Старый шаг"},
    )
    runtime = engine.runtime(project.id)
    runtime.plan_step = 1
    runtime.pending_failover = "Старый запрос на передачу"
    runtime.recovery = {"phase": "turn", "tool_state": {"1": {"read_only_streak": 28}}}
    runtime.continuations = 3
    runtime.handoff = (1, "Старый контекст")
    runtime.verification_status = "failed"
    engine.load = AsyncMock(return_value=(project, [config]))
    engine.workspace = Mock(return_value=tmp_path)
    engine.context = Mock(return_value="")
    engine.message = AsyncMock(side_effect=[42, None])
    engine.status = AsyncMock()
    engine.traffic = AsyncMock()
    engine.select_host_port = Mock()
    engine.wake = Mock()
    updated_plan = project.plan_content if repeat_task else f"{prefix}\n- [loomis] @Architect | - | Новый шаг"
    engine.ask = AsyncMock(return_value=AgentResult(
        "success", f"Принято\nLOOMIS_PLAN\n{updated_plan}\nLOOMIS_HANDOFF\nВыполнить задачу.",
    ))
    monkeypatch.setattr(module, "require_environment", AsyncMock())

    async def chat():
        gate = runtime.gate = asyncio.create_task(asyncio.Event().wait())
        await engine.chat(project.id, "Повтори задачу" if repeat_task else "Выполни новую задачу")
        assert gate.cancelled()

    asyncio.run(chat())

    assert engine.status.await_args.args == (project.id, "running")
    state = engine.status.await_args.kwargs["turn_state"]
    assert state["recovery"] is state["pending_failover"] is state["verification_status"] is None
    assert state["plan_step"] == 1
    assert state["continuations"] == 0
    assert state["handoff"] == (1, "")
    assert state["patch_media_id"] == 42
    assert config.saved_context_json is config.last_error is None
    engine.traffic.assert_awaited_once_with(config, "waiting", clear_context=True, clear_cooldown=True)
    engine.wake.assert_called_once_with(project.id, runtime)

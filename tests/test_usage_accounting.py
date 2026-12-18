import asyncio
import json
from dataclasses import asdict
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select

from backend.api.projects import dashboard_usage, project_stats
from backend.api.ws import WorkerPool
from backend.core import orchestrator
from backend.core.model_performance import cached_response, prompt_digest
from backend.database.db import async_session_factory, engine
from backend.database.models import AgentConfig, Project, ResponseCache, TaskLog, User, utc_now
from backend.main import initialize_schema
from worker.adapters import cli_adapter
from worker.adapters.api_adapter import ApiAgent
from worker.adapters.base import AgentResult, TokenUsage
from worker.adapters.native_api import NativeClient


def test_zero_placeholder_does_not_erase_known_counts():
    usage = TokenUsage.parse({"total_tokens": 0, "input_tokens": 32, "output_tokens": 4})
    assert usage == TokenUsage(36, 32, 4, usage_unknown=True)


@pytest.mark.parametrize("event", [
    {"type": "item.completed", "item": {"type": "command_execution"}},
    {"type": "turn.completed"},
    {"type": "usage.updated", "usage": {"input_tokens": 55, "total_tokens": 0}},
])
def test_cli_rejection_after_activity_is_not_replayable(monkeypatch, tmp_path, event):
    lines = [event, {"type": "result", "usage": {"total_tokens": 0}}]
    monkeypatch.setattr(cli_adapter, "authorize_command", AsyncMock())
    monkeypatch.setattr(cli_adapter, "run_shell",
                        AsyncMock(return_value=(1, "\n".join(map(json.dumps, lines)), "HTTP 429")))
    result = asyncio.run(cli_adapter.CliAgent("mock")._run("mock", "", tmp_path, 10))
    assert result.status == "transient_error"


def test_visible_savings_survive_eviction():
    async def check():
        async with async_session_factory() as session:
            owner = User(id=1)
            session.add_all([owner, User(id=2)])
            await session.flush()
            project = Project(id=1, owner_id=1, name="visible", history_state={"task_logs": [[2, 2]]})
            session.add_all([project, Project(id=2, owner_id=2, name="other"),
                             Project(id=3, owner_id=1, name="deleted", deleted_at=utc_now())])
            await session.flush()
            session.add(ResponseCache(prompt_hash="x", model_key="m", response_text="ok", response_tokens=90))
            await session.flush()
            assert await cached_response(session, "x", 1, None) == "ok"
            await session.flush()
            for i, pid in enumerate([1, 2, 3], 2):
                session.add(TaskLog(id=i, project_id=pid, operation="cache_tokens_saved",
                                    status="success", duration_seconds=0, tokens=90))
            await session.flush()
            await session.execute(delete(ResponseCache))
            await session.commit()
            assert (await project_stats(project, session))["tokens_saved"] == 90
            assert await dashboard_usage(session, owner) == {"total_tokens": 0, "tokens_saved": 90}
    asyncio.run(check())


@pytest.mark.parametrize("ids,expected", [(("a", "b"), 320), (("a", "a"), 210)])
def test_cli_usage(monkeypatch, tmp_path, ids, expected):
    lines = [json.dumps({"type": "turn.completed", "request_id": key,
                         "usage": {"input_tokens": count, "cached_input_tokens": 30, "output_tokens": 10}})
             for key, count in zip(ids, (100, 200))]
    monkeypatch.setattr(cli_adapter, "authorize_command", AsyncMock())
    monkeypatch.setattr(cli_adapter, "run_shell", AsyncMock(return_value=(0, "\n".join(lines + lines), "")))
    result = asyncio.run(cli_adapter.CliAgent("mock")._run("mock", "", tmp_path, 10))
    assert result.tokens == expected
    assert result.usage.cache_read_tokens == 30 * len(set(ids))


@pytest.mark.parametrize("kind,expected", [("turn.completed", 320), ("usage.updated", 210)])
def test_cli_events_without_request_id(monkeypatch, tmp_path, kind, expected):
    lines = [json.dumps({"type": kind, "event_id": n, "usage": {"total_tokens": n}}) for n in (110, 210, 110)]
    monkeypatch.setattr(cli_adapter, "authorize_command", AsyncMock())
    monkeypatch.setattr(cli_adapter, "run_shell", AsyncMock(return_value=(0, "\n".join(lines), "")))
    result = asyncio.run(cli_adapter.CliAgent("mock")._run("mock", "", tmp_path, 10))
    assert result.tokens == expected


def test_worker_delivery():
    async def check():
        pool = WorkerPool()
        usage = TokenUsage(110, 100, 10, 20, 5)
        for key, details in enumerate((usage, None)):
            future = pool.pending["node", key] = asyncio.get_running_loop().create_future()
            packet = {"id": key, **asdict(AgentResult("success", "ok", 110, usage=details))}
            if details is None:
                del packet["usage"]
            pool.accept_result("node", packet)
            pool.accept_result("node", dict(packet, tokens=220))
            result = await future
            assert result.tokens == 110
            assert result.usage == (details or TokenUsage(total=110))
    asyncio.run(check())


def test_migrate_legacy_usage():
    async def check():
        async with async_session_factory() as session:
            session.add(User(id=1))
            await session.flush()
            session.add(Project(id=1, owner_id=1, name="legacy"))
            await session.flush()
            session.add(TaskLog(project_id=1, operation="question", status="success", duration_seconds=0, tokens=77))
            await session.commit()
        async with engine.begin() as conn:
            for name in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "usage_unknown"):
                await conn.exec_driver_sql(f"ALTER TABLE task_logs DROP COLUMN {name}")
            await conn.run_sync(initialize_schema)
            await conn.run_sync(initialize_schema)
            row = (await conn.exec_driver_sql(
                "SELECT tokens, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, "
                "usage_unknown FROM task_logs"
            )).one()
            assert tuple(row) == (77, None, None, None, None, None)
    asyncio.run(check())


def test_digest():
    def key(operation="plan", temperature=0, limit=None):
        return prompt_digest("model", "sys", "prompt", operation=operation, temperature=temperature, max_tokens=limit)
    assert len({key(), key("question"), key(temperature=0.1), key(limit=100)}) == 4


@pytest.mark.parametrize("provider,data,expected", [
    ("anthropic_api", {"usage": {"input_tokens": 50, "cache_creation_input_tokens": 20,
                                 "cache_read_input_tokens": 30, "output_tokens": 10}}, TokenUsage(110, 100, 10, 30, 20)),
    ("gemini_api", {"usageMetadata": {"promptTokenCount": 100, "cachedContentTokenCount": 30,
                                      "candidatesTokenCount": 10}}, TokenUsage(110, 100, 10, 30)),
    ("gemini_api", {}, TokenUsage(usage_unknown=True)),
])
def test_native_usage(provider, data, expected):
    client = NativeClient(None, provider, "https://example.invalid", "dummy")
    client.request = AsyncMock(return_value=data)
    response = asyncio.run(client.complete(model="mock", messages=[{"role": "user", "content": "hello"}]))
    assert TokenUsage.parse(response.usage) == expected


def test_openai_cached_input():
    assert TokenUsage.parse({"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": 40},
                             "completion_tokens": 10, "total_tokens": 110}) == TokenUsage(110, 100, 10, 40)


def test_local_hit_has_no_provider_usage(monkeypatch):
    async def check():
        async with async_session_factory() as session:
            session.add(User(id=1))
            await session.flush()
            project = Project(owner_id=1, name="P")
            session.add(project)
            await session.flush()
            config = AgentConfig(project_id=project.id, name="agent", provider="openai_api", model="mock")
            session.add(config)
            await session.commit()
        service = orchestrator.Orchestrator()
        service.message = service.traffic = AsyncMock()
        service.prompt_history = AsyncMock(return_value="")
        model = ApiAgent("mock", "https://example.invalid")
        model.ask_question = AsyncMock(return_value=AgentResult(
            "success", "ok", 90, cacheable=True, usage=TokenUsage(90, 80, 10, 20, 5)))
        monkeypatch.setattr(orchestrator, "build_agent", lambda *args, **kwargs: model)
        agent = orchestrator.ProjectAgent(service, project, config)
        assert (await agent.run_once("question", "hello")).tokens == 90
        assert (await agent.run_once("question", "hello")).usage == TokenUsage()
        model.ask_question.assert_awaited_once()
        async with async_session_factory() as session:
            logs = (await session.scalars(select(TaskLog).where(TaskLog.operation == "question")
                                          .order_by(TaskLog.id))).all()
            assert [(r.tokens, r.input_tokens, r.output_tokens, r.cache_read_tokens, r.cache_write_tokens,
                     r.usage_unknown) for r in logs] == [(90, 80, 10, 20, 5, False), (0, 0, 0, 0, 0, False)]
            await session.execute(delete(ResponseCache))
            stats = await project_stats(project, session)
            assert stats["total_tokens"] == stats["tokens_saved"] == 90
    asyncio.run(check())

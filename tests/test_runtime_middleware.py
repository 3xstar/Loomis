import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from backend.core import orchestrator as module
from worker.adapters.base import AgentResult
from worker.git_bridge import GitBridge
from worker.processes import ToolBlocked


def test_failure_diagnostics_redact_credentials(monkeypatch):
    monkeypatch.setenv("LOOMIS_TEST_TOKEN", "fixture environment value")
    configs = [SimpleNamespace(settings={"api_key": "fixture/key+value"})]
    error = RuntimeError(
        "Provider timeout; raw=fixture/key+value; encoded=fixture%2Fkey%2Bvalue; "
        "env=fixture environment value; Authorization: Bearer demo-bearer; "
        'x-api-key="demo header"; https://demo-user:demo-pass@example.invalid/models; '
        "provider returned sk-fictional-key-000"
    )

    assert module.Orchestrator.failure_details(error, configs) == (
        "RuntimeError: Provider timeout; raw=[redacted]; encoded=[redacted]; "
        "env=[redacted]; Authorization: Bearer [redacted]; "
        "x-api-key=[redacted]; https://[redacted]@example.invalid/models; "
        "provider returned [redacted]"
    )


def test_approval_pauses_before_model_probe_when_docker_is_off(monkeypatch):
    engine = module.Orchestrator()
    project = SimpleNamespace(id=17, status="awaiting_approval", turn_state=None,
                              plan_content="REQUIRED_TOOLS: docker, git", agents_revision=1)
    project.plan_digest = engine.plan_digest(project)
    engine.load = AsyncMock(return_value=(project, [SimpleNamespace(tested_at=None)]))
    engine.require_plan = Mock(return_value=project.plan_digest)
    engine.pause_for_tool = AsyncMock(return_value="paused")
    engine.wake = Mock()
    probe = AsyncMock()
    monkeypatch.setattr(module, "probe_agent", probe)
    monkeypatch.setattr(module, "saved_tool_paths", AsyncMock(return_value={}))
    monkeypatch.setattr(module, "resolve_tool_binary", lambda name, paths: name)

    async def check(name, *, binary, strict):
        assert strict and name == binary
        if name == "docker":
            raise ToolBlocked("docker")

    preflight = AsyncMock(side_effect=check)
    monkeypatch.setattr(module, "preflight_check_tool", preflight)

    assert asyncio.run(engine.action(project.id, "approve", plan_digest=project.plan_digest, agents_revision=1)) == "paused"
    assert engine.runtime(project.id).recovery == engine.approval_checkpoint(project, project.plan_digest)
    assert {call.args[0] for call in preflight.await_args_list} == {"docker", "git"}
    assert "docker" in engine.pause_for_tool.await_args.args[-1]
    assert "Продолжить после запуска сервисов" in engine.pause_for_tool.await_args.args[-1]
    probe.assert_not_called()
    engine.wake.assert_not_called()


def test_empty_failover_does_not_change_agent():
    engine = module.Orchestrator()
    project = SimpleNamespace(id=17)
    runtime = module.Runtime(recovery={})
    broken = SimpleNamespace(id=1, name="One", agent_role_type="text")
    other = SimpleNamespace(id=2, name="Two", agent_role_type="text", settings={})
    engine.rank_successors = AsyncMock()
    engine.status = AsyncMock()
    engine.message = AsyncMock()
    engine.notify = AsyncMock()

    asyncio.run(engine.failover(project, [broken, other], runtime, broken, "Update", "", "Limit"))

    engine.rank_successors.assert_not_called()
    assert runtime.handoff == (broken.id, "")
    assert engine.status.await_args.args[1] == "paused"
    assert "Передача эстафеты" not in engine.message.await_args.args[4]


def test_decompose_only_once_and_keep_file_order(tmp_path, monkeypatch):
    engine = module.Orchestrator()
    engine.save_turn = AsyncMock()
    project = SimpleNamespace(id=17, spec_content="Original user requirements")
    config = SimpleNamespace(id=1)
    runtime = module.Runtime(recovery={})
    bridge = GitBridge(tmp_path, project.id)
    queue = [{"files": ["first.py"], "task": "First change"},
             {"files": ["second.py", "third.py"], "task": "Second change"}]
    decompose = AsyncMock(return_value=AgentResult("success", json.dumps(queue)))
    monkeypatch.setattr(module.ProjectAgent, "run_once", decompose)

    async def run():
        await bridge.initialize()
        checkpoint = await bridge.checkpoint()
        assert not await engine.failure_handoff_packet(bridge, checkpoint, queue, "Step", "Read only")
        assert await engine.decompose_stalled_step(project, runtime, config, bridge, "Step", "", checkpoint)
        assert not await engine.decompose_stalled_step(project, runtime, config, bridge, "Step", "", checkpoint)
        assert runtime.recovery["decomposed_steps"] == queue
        (tmp_path / "first.py").write_text("def added(): pass", encoding="utf-8")
        packet = await engine.failure_handoff_packet(bridge, checkpoint, queue[1:], "Step", "pytest: passed")
        assert packet.startswith("HANDOFF_PACKET\n")
        assert "first.py" in packet and "second.py, third.py" in packet
        assert "pytest: passed" in packet
        assert len(packet.splitlines()) <= 25

    asyncio.run(run())
    decompose.assert_awaited_once()
    assert decompose.await_args.args[0] == "decompose"
    assert "Original user requirements" in decompose.await_args.args[1]


def test_resume_rebuilds_prompt_and_reopens_file_cache(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager

    from openai.types.chat import ChatCompletion
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from worker.adapters.api_adapter import ANTI_STALL, ApiAgent, CACHED_READ

    project = SimpleNamespace(
        id=17, owner_id=1, status="paused", turn_state=None, workspace_path=str(tmp_path),
        plan_content="Approved plan", autonomy_mode="autonomous", verbosity_level="concise",
        test_command=None, history_state=None,
    )
    config = SimpleNamespace(id=1, name="One", tested_at=True, settings={}, provider="openai_api", model="model")
    engine = module.Orchestrator()
    engine.load = AsyncMock(return_value=(project, [config]))
    engine.require_plan = Mock(return_value="digest")
    engine.reset_transient_agents = AsyncMock()
    engine.restore_checkpoint = AsyncMock()
    engine.status = AsyncMock()
    engine.wake = Mock()
    engine.prompt_history = AsyncMock(side_effect=AssertionError("Old history used on resume"))
    engine.message = AsyncMock()
    monkeypatch.setattr(module, "count_tokens", AsyncMock())
    monkeypatch.setattr(module, "record_model_result", AsyncMock())
    runtime = engine.runtime(project.id)
    runtime.handoff = (1, "obsolete handoff")
    runtime.continuations = 3
    runtime.continuation_note = "obsolete continuation"
    queue = [{"files": ["app.py"], "task": "Edit app.py"}]
    runtime.recovery = {"phase": "turn", "decomposed_steps": queue, "tool_state": {
        "1": {"read_only_streak": 22, "target_written": True, "file_hashes": {"app.py": "old"}},
        "2": {"read_only_streak": 2, "file_hashes": {"other.py": "old"}},
    }}
    requests = []
    calls = iter([
        ("read_file", {"path": "app.py"}),
        ("read_file", {"path": "app.py"}),
        ("edit_file", {"path": "app.py", "old_text": "live code", "new_text": "updated code"}),
        (None, {}),
    ])

    @asynccontextmanager
    async def transport():
        async def complete(messages, **kwargs):
            requests.append(messages)
            name, arguments = next(calls)
            tool_calls = [{"id": f"call-{len(requests)}", "type": "function",
                           "function": {"name": name, "arguments": json.dumps(arguments)}}] if name else []
            return ChatCompletion.model_validate({
                "id": "mock", "created": 0, "model": "model", "object": "chat.completion",
                "choices": [{"index": 0, "finish_reason": "tool_calls" if name else "stop",
                             "message": {"role": "assistant", "content": None if name else "Done",
                                         "tool_calls": tool_calls}}],
            })
        yield complete

    api_agent = ApiAgent("model", "https://example.com")
    monkeypatch.setattr(api_agent, "_completion", transport)
    monkeypatch.setattr(module, "build_agent", lambda *args, **kwargs: api_agent)

    async def run():
        db = create_async_engine("sqlite+aiosqlite://")
        try:
            async with db.begin() as connection:
                for model in (module.AgentMessage, module.TaskLog):
                    await connection.run_sync(model.__table__.create)
            sessions = async_sessionmaker(db)
            monkeypatch.setattr(module, "async_session_factory", sessions)
            async with sessions() as session:
                def message(text, *, sender="One", channel="team_chat"):
                    return module.AgentMessage(project_id=project.id, sender_name=sender, target_name="@All",
                                               channel=channel, step_title=module.STEP_TITLES["execute"],
                                               content=text)

                session.add_all([
                    message("Older user message", sender="User"),
                    message("Сделано: Реальная правка\nФайлы: setup.py\nСледующий шаг: @One"),
                    message("Сделано: Пустой отчёт\nФайлы: Нет изменений\nСледующий шаг: @One"),
                    *(message(f"read_file obsolete-{index}", channel="terminal") for index in range(24)),
                    message("grep obsolete; run_command Exit code 1", channel="terminal"),
                    message("Исчерпаны автопродолжения шага."),
                    message("Latest user message", sender="User", channel="direct"),
                ])
                await session.commit()
            bridge = GitBridge(tmp_path, project.id)
            await bridge.prepare()
            (tmp_path / "app.py").write_bytes(b"original code\n")
            await bridge.git("add", "-A")
            (tmp_path / "app.py").write_bytes(b"live code\n")

            assert await engine.action(project.id, "resume") == "running"
            assert runtime.continuations == 0
            assert runtime.continuation_note == ""
            assert runtime.handoff == (1, "")
            assert runtime.recovery["decomposed_steps"] == queue
            assert "tool_state" not in runtime.recovery

            result = await module.ProjectAgent(engine, project, config).run_once(
                "execute", "Edit app.py", "Original request\nApproved plan", workspace=tmp_path, timeout=15,
                api_step={"tool_state": runtime.recovery.get("tool_state", {}).get("1")},
            )
            assert result.message == "Done"
            assert (tmp_path / "app.py").read_text(encoding="utf-8") == "updated code\n"
        finally:
            await db.dispose()

    asyncio.run(run())
    initial = "\n".join(item["content"] for item in requests[0])
    assert all(term in initial for term in ("Original request", "Approved plan", "Latest user message",
                                            "Реальная правка", "setup.py", "git status --short",
                                            "AM app.py", "git diff --stat", "app.py |"))
    assert all(term not in initial for term in ("obsolete", "Exit code 1", "Исчерпаны", "Пустой отчёт",
                                                "Older user message", ANTI_STALL))
    assert requests[1][-1]["content"] == "live code\n"
    assert requests[2][-1]["content"] == CACHED_READ.format(path="app.py")
    assert ANTI_STALL not in requests[2][0]["content"]
    assert ANTI_STALL not in requests[3][0]["content"]
    engine.prompt_history.assert_not_called()

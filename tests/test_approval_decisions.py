import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from backend.api import projects
from backend.bot import handlers
from backend.core import orchestrator as core


async def setup_request(monkeypatch, kind="failover"):
    engine = core.Orchestrator()
    runtime = engine.runtime(7)
    runtime.restored = True
    prompt = "handoff" if kind == "failover" else "echo ok"
    runtime.pending_failover = prompt if kind == "failover" else None
    project = SimpleNamespace(id=7, status="paused" if kind == "failover" else "running",
                              autonomy_mode="step_by_step", failover_mode="manual", turn_state=runtime.snapshot())
    engine.load = AsyncMock(return_value=(project, []))
    engine.require_plan = Mock(return_value="digest")
    engine.start_running = AsyncMock()
    sent = asyncio.Event()
    message = SimpleNamespace(edit_reply_markup=AsyncMock())

    async def notify(*args, **kwargs):
        sent.set()
        return message

    engine.notify = notify
    events = AsyncMock()
    monkeypatch.setattr(core.manager, "broadcast", events)
    monkeypatch.setattr(projects, "orchestrator", engine)
    monkeypatch.setattr(handlers, "orchestrator", engine)
    monkeypatch.setattr(handlers, "owned_project", AsyncMock(return_value=project))
    monkeypatch.setattr(handlers, "refresh_project_menu", AsyncMock())
    if kind == "failover":
        task = runtime.gate = asyncio.create_task(engine.confirm_step(7, runtime, prompt, kind, None))
    else:
        task = asyncio.create_task(engine.request_approval(7, prompt, kind=kind))
    await sent.wait()
    event = events.await_args_list[0].args[1]
    callback = SimpleNamespace(data=f"permit:{event['id']}:1", answer=AsyncMock())
    return engine, project, task, event, callback, events, message


def test_telegram_paused_failover(monkeypatch):
    async def run():
        engine, project, task, event, callback, events, message = await setup_request(monkeypatch)
        await handlers.permit_command(callback, None, None)
        callback.answer.assert_awaited_once_with("Решение принято.")
        await task
        engine.start_running.assert_awaited_once()
        assert event.get("expires_at") is None
        assert events.await_args.args[1]["type"] == "approval_closed"
        message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)

    asyncio.run(run())


def test_competing_clients(monkeypatch):
    async def run():
        engine, project, task, event, callback, events, message = await setup_request(monkeypatch)
        barrier = asyncio.Barrier(2)

        async def desktop():
            await barrier.wait()
            try:
                await projects.command_approval(project, event["id"], projects.ApprovalDecision(approved=False))
            except HTTPException as exc:
                assert exc.status_code == 409
                return False
            return True

        async def telegram():
            await barrier.wait()
            await handlers.permit_command(callback, None, None)
            return callback.answer.await_args.args == ("Решение принято.",)

        denied, approved = await asyncio.gather(desktop(), telegram())
        assert denied != approved
        await task
        assert engine.start_running.await_count == int(approved)
        assert not engine.approvals
        assert [call.args[1]["type"] for call in events.await_args_list] == ["approval", "approval_closed"]
        message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)

    asyncio.run(run())


@pytest.mark.parametrize("change", ["status", "generation", "expired"])
def test_late_command(monkeypatch, change):
    async def run():
        engine, project, task, event, callback, events, message = await setup_request(monkeypatch, "command")
        if change == "generation":
            engine.runtime(7).run_id += 1
        elif change == "status":
            project.status = "paused"
        else:
            monkeypatch.setattr(core, "monotonic", lambda: float("inf"))
        with pytest.raises(HTTPException) as error:
            await projects.command_approval(project, event["id"], projects.ApprovalDecision(approved=True))
        assert error.value.status_code == 409
        assert await task is False
        assert not await engine.pending_approvals(7)

    asyncio.run(run())


def test_refusal_and_repeated_click(monkeypatch):
    async def run():
        engine, project, task, event, callback, events, message = await setup_request(monkeypatch)
        decision = projects.ApprovalDecision(approved=False)
        assert await projects.command_approval(project, event["id"], decision) == {"approved": False}
        await task
        await handlers.permit_command(callback, None, None)
        assert callback.answer.await_args.kwargs["show_alert"]
        assert engine.runtime(7).pending_failover == "handoff"
        engine.start_running.assert_not_awaited()
        message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
        assert not await engine.pending_approvals(7)

    asyncio.run(run())


def test_command_snapshot_and_project_ownership(monkeypatch):
    async def run():
        before = core.datetime.now(core.timezone.utc)
        engine, project, task, event, callback, events, message = await setup_request(monkeypatch, "command")
        created = core.datetime.fromisoformat(event["expires_at"]) - core.timedelta(seconds=90)
        assert before <= created <= core.datetime.now(core.timezone.utc)
        with pytest.raises(HTTPException) as error:
            await projects.command_approval(SimpleNamespace(id=8), event["id"], projects.ApprovalDecision(approved=True))
        assert error.value.status_code == 409
        assert await projects.project_approvals(project) == [event]
        await handlers.permit_command(callback, None, None)
        assert await task is True

    asyncio.run(run())


@pytest.mark.parametrize("change", ["generation", "prompt", "phase"])
def test_recheck_after_click(monkeypatch, change):
    async def run():
        engine, project, task, event, callback, events, message = await setup_request(monkeypatch)
        runtime = engine.runtime(7)
        async with runtime.execution_lock:
            await projects.command_approval(project, event["id"], projects.ApprovalDecision(approved=True))
            if change == "generation":
                runtime.run_id += 1
            elif change == "prompt":
                runtime.pending_failover = "new"
            else:
                project.turn_state["recovery"] = {"pause_code": "user_pause"}
        await task
        engine.start_running.assert_not_awaited()

    asyncio.run(run())


def test_delivery_uses_remaining_budget(monkeypatch):
    async def run():
        engine = core.Orchestrator()
        project = SimpleNamespace(id=7, status="running", autonomy_mode="step_by_step")
        engine.load = AsyncMock(return_value=(project, []))
        clock = Mock(return_value=10)
        monkeypatch.setattr(core, "monotonic", clock)
        monkeypatch.setattr(core.manager, "broadcast", AsyncMock())

        async def delivery(*args):
            clock.return_value += 29

        engine.notify = delivery
        wait = AsyncMock(side_effect=TimeoutError)
        monkeypatch.setattr(asyncio, "wait_for", wait)
        assert await engine.request_approval(7, "echo ok") is False
        assert wait.await_args.args[1] == 61

    asyncio.run(run())


@pytest.mark.parametrize("allow", [True, False])
def test_desktop_build_waits_for_explicit_decision(monkeypatch, allow):
    async def run():
        monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")
        engine, project, task, event, *_ = await setup_request(monkeypatch, "dotnet_build")
        assert event["expires_at"] is None
        monkeypatch.setattr(core, "monotonic", lambda: float("inf"))
        assert await engine.pending_approvals(7) == [event]
        assert not task.done()
        decision = projects.ApprovalDecision(approved=allow)
        await projects.command_approval(project, event["id"], decision)
        assert await task is allow
        assert not await engine.pending_approvals(7)
        with pytest.raises(HTTPException) as error:
            await projects.command_approval(project, event["id"], decision)
        assert error.value.status_code == 409
    asyncio.run(run())


@pytest.mark.parametrize("kind,embedded,seconds", [
    ("dotnet_build", "0", 90), ("command", "1", 90), ("sql_review", "1", 600),
])
def test_other_approval_deadlines_are_unchanged(monkeypatch, kind, embedded, seconds):
    async def run():
        monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", embedded)
        before = core.datetime.now(core.timezone.utc)
        engine, project, task, event, *_ = await setup_request(monkeypatch, kind)
        created = core.datetime.fromisoformat(event["expires_at"]) - core.timedelta(seconds=seconds)
        assert before <= created <= core.datetime.now(core.timezone.utc)
        engine.decide(project, event["id"], False)
        assert await task is False
    asyncio.run(run())


def test_desktop_build_never_uses_obsolete_approval(monkeypatch):
    async def run():
        monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")
        engine, project, task, event, *_ = await setup_request(monkeypatch, "dotnet_build")
        engine.runtime(7).run_id += 1
        with pytest.raises(ValueError):
            engine.decide(project, event["id"], True)
        assert await task is False
    asyncio.run(run())

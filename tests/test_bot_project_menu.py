import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from backend.bot import handlers
from backend.bot.keyboards import project_keyboard, project_reply_keyboard, team_can_edit
from backend.database.models import Project


def project(status, **fields):
    return Project(id=7, owner_id=1, name="Example", status=status, delivery_mode="desktop",
                   plan_content="Plan", auto_push_mode="manual_finish", git_repo_url="https://github.com/owner/repo",
                   **fields)


def callbacks(markup):
    return {button.callback_data for row in markup.inline_keyboard for button in row}


@pytest.mark.parametrize(("status", "actions", "editable"), [
    ("draft", set(), True),
    ("planning", {"council"}, True),
    ("ready_to_plan", {"council"}, True),
    ("council", {"pause"}, True),
    ("awaiting_approval", {"approve"}, True),
    ("running", {"pause", "rollback"}, False),
    ("finalizing", {"pause", "rollback"}, False),
    ("paused", {"resume", "rollback"}, False),
    ("blocked", {"resume"}, False),
    ("error", {"resume"}, False),
    ("interrupted", {"resume"}, False),
    ("review_pending", {"confirm_completion", "rollback"}, False),
    ("completed", {"rollback"}, False),
])
def test_menu_and_permissions_by_stage(status, actions, editable):
    row = project(status)
    buttons = callbacks(project_keyboard(row))
    assert {data.split(":")[-1] for data in buttons if data.startswith("project_action:")} == actions
    assert team_can_edit(row) is editable
    assert ("hub_connect:7" in buttons) is editable
    assert ("team_chat:7" in buttons) is (status != "draft")
    assert ("project_panel:7:push" in buttons) is (status == "completed")
    assert "recover_team:7" not in buttons
    assert not any(data.startswith(("agent_chat:", "agent_list:", "team_target:", "plan_feedback:"))
                   for data in buttons)
    assert not any("direct" in button.text.lower() or "личн" in button.text.lower()
                   for keyboard_row in project_reply_keyboard().keyboard for button in keyboard_row)


@pytest.mark.parametrize("status", ["running", "paused", "finalizing", "review_pending", "completed"])
def test_missing_slot_enables_recovery_only(status):
    row = project(status, approved_plan_digest="approved")
    buttons = callbacks(project_keyboard(row, missing_slots=True))
    assert "recover_team:7" in buttons
    assert "hub_connect:7" not in buttons
    assert "project_action:7:resume" not in buttons


def test_missing_workspace_shows_binding_and_blocks_workspace_actions():
    buttons = callbacks(project_keyboard(project("paused"), workspace_missing=True))
    assert {"project_panel:7:bind", "project_panel:7:workspace", "project_panel:7:preflight"} <= buttons
    assert not {"project_action:7:resume", "project_action:7:rollback", "project_panel:7:commits"} & buttons


def test_stale_add_and_approve_buttons_refresh_menu(monkeypatch):
    row = project("running")
    refresh = AsyncMock()
    run = Mock()
    picker = AsyncMock()
    monkeypatch.setattr(handlers, "owned_project", AsyncMock(return_value=row))
    monkeypatch.setattr(handlers, "workspace_missing", AsyncMock(return_value=False))
    monkeypatch.setattr(handlers, "team_recovery", AsyncMock(return_value=SimpleNamespace(slots=[])))
    monkeypatch.setattr(handlers, "refresh_project_menu", refresh)
    monkeypatch.setattr(handlers, "run_project_action", run)
    monkeypatch.setattr(handlers, "start_model_picker", picker)

    add = SimpleNamespace(data="hub_connect:7", answer=AsyncMock())
    approve = SimpleNamespace(data="project_action:7:approve", answer=AsyncMock())
    asyncio.run(handlers.project_connect_model(add, None, None, None))
    asyncio.run(handlers.project_action(approve, None, None, None))
    add.answer.assert_awaited_once()
    approve.answer.assert_awaited_once()
    assert refresh.await_count == 2
    picker.assert_not_awaited()
    run.assert_not_called()


def test_slot_picker_only_offers_models_returned_by_shared_recovery(monkeypatch):
    row = project("finalizing")
    slot = SimpleNamespace(slot=2, models=[SimpleNamespace(id=3, name="Tool model")])
    monkeypatch.setattr(handlers, "owned_project", AsyncMock(return_value=row))
    monkeypatch.setattr(handlers, "team_recovery", AsyncMock(return_value=SimpleNamespace(slots=[slot])))
    callback = SimpleNamespace(data="team_slot:7:2", answer=AsyncMock(), message=SimpleNamespace(answer=AsyncMock()))
    asyncio.run(handlers.pick_team_slot_model(callback, None, None))
    callback.answer.assert_awaited_once()
    assert callbacks(callback.message.answer.await_args.kwargs["reply_markup"]) == {"hub_import:7:3:2"}


def test_running_cycle_rollback_pauses_then_calls_git_rollback(monkeypatch):
    row = project("running")
    session = SimpleNamespace(get=AsyncMock(return_value=row))
    jobs = []

    class SessionContext:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(handlers, "async_session_factory", SessionContext)
    monkeypatch.setattr(handlers, "ensure_project_workspace", AsyncMock())
    monkeypatch.setattr(handlers, "show_project_menu", AsyncMock())
    monkeypatch.setattr(handlers.orchestrator, "background_reply", jobs.append)

    async def pause(project_id, action, **kwargs):
        assert (project_id, action) == (7, "pause")
        row.status = "paused"

    async def rollback(project_id):
        assert project_id == 7 and row.status == "paused"
        return {"status": "paused"}

    pause_action = AsyncMock(side_effect=pause)
    git_rollback = AsyncMock(side_effect=rollback)
    monkeypatch.setattr(handlers.orchestrator, "action", pause_action)
    monkeypatch.setattr(handlers.orchestrator, "rollback_commit", git_rollback)
    message = SimpleNamespace(answer=AsyncMock())

    handlers.run_project_action(message, row, "rollback")
    asyncio.run(jobs.pop())
    pause_action.assert_awaited_once()
    git_rollback.assert_awaited_once_with(7)


def test_approval_button_is_bound_to_plan_and_team(monkeypatch):
    row = project("awaiting_approval", plan_digest="a" * 64, agents_revision=1)
    run = Mock()
    menu = AsyncMock()
    monkeypatch.setattr(handlers, "owned_project", AsyncMock(return_value=row))
    monkeypatch.setattr(handlers, "workspace_missing", AsyncMock(return_value=False))
    monkeypatch.setattr(handlers, "team_recovery", AsyncMock(return_value=SimpleNamespace(slots=[])))
    monkeypatch.setattr(handlers, "show_project_menu", menu)
    monkeypatch.setattr(handlers, "run_project_action", run)

    def button():
        return next(data for data in callbacks(project_keyboard(row)) if ":approve:" in data)

    old_plan = button()
    row.plan_digest = "b" * 64
    old_team = button()
    row.agents_revision += 1
    current = button()
    assert len(current.encode()) <= 64
    for stale in ["project_action:7:approve", old_plan, old_team]:
        callback = SimpleNamespace(data=stale, answer=AsyncMock(), message=AsyncMock())
        asyncio.run(handlers.project_action(callback, None, None, None))
        assert row.plan_digest in callback.message.answer.await_args.args[0]
        run.assert_not_called()
    assert menu.await_count == 3
    callback.data = current
    asyncio.run(handlers.project_action(callback, None, None, None))
    run.assert_called_once_with(callback.message, row, "approve")


@pytest.mark.parametrize("send_fails", [False, True])
def test_confirm_completion_and_open_saved_result(tmp_path, monkeypatch, send_fails):
    from backend.core.orchestrator import Orchestrator
    from backend.database.db import async_session_factory, engine as db_engine
    from backend.database.models import TaskLog, User

    async def scenario():
        workspace = tmp_path / "without-git"
        workspace.mkdir()
        row = project("review_pending", workspace_path=str(workspace),
                      turn_state={"result_files": [], "result_local_url": "http://localhost:8000"})
        if send_fails:
            row.delivery_mode = "mobile"
            row.autonomy_mode = "step_by_step"
            (workspace / "result.txt").write_text("result", encoding="utf-8")
        owner = User(id=1, telegram_id=123, tg_logs_enabled=True, language="ru")
        async with async_session_factory() as session:
            session.add(owner)
            session.add(row)
            await session.commit()
            session.add(TaskLog(project_id=7, status="success", operation="completed_step", tokens=42, duration_seconds=65))
            await session.commit()

        checked_out = []

        async def send_message(*args, **kwargs):
            checked_out.append(db_engine.pool.checkedout())
            if send_fails:
                raise OSError("Telegram unavailable")

        async def send_document(*args, **kwargs):
            checked_out.append(db_engine.pool.checkedout())

        engine = Orchestrator()
        engine.bot = SimpleNamespace(send_message=AsyncMock(side_effect=send_message),
                                     send_document=AsyncMock(side_effect=send_document))
        assert await asyncio.wait_for(engine.action(7, "confirm_completion"), timeout=5) == "completed"
        assert await engine.action(7, "confirm_completion") == "completed"
        engine.bot.send_message.assert_awaited_once()
        assert engine.bot.send_document.await_count == int(send_fails)

        async with async_session_factory() as session:
            saved = await session.get(Project, 7)
            assert saved.status == "completed"
            session.add(TaskLog(project_id=7, status="success", operation="execute", tokens=100, duration_seconds=1))
            await session.commit()

        monkeypatch.setattr(handlers, "select_project", AsyncMock())
        message = SimpleNamespace(answer=AsyncMock(side_effect=send_document))
        callback = SimpleNamespace(data="project:7", answer=AsyncMock(), message=message)
        async with async_session_factory() as session:
            await handlers.project_card(callback, AsyncMock(), session, owner)
        sent = message.answer.await_args.args[0]
        assert "00:01:05" in sent
        assert "42" in sent
        assert "—" in sent
        assert "http://localhost:8000" in sent
        assert engine.bot.send_document.await_count == int(send_fails)
        assert checked_out == [0] * (2 + int(send_fails))

    asyncio.run(scenario())


def test_legacy_completed_card_saves_first_summary(monkeypatch):
    from backend.database.db import async_session_factory
    from backend.database.models import TaskLog, User

    async def scenario():
        async with async_session_factory() as session:
            session.add_all([User(id=1), project("completed")])
            await session.commit()

        async def open_card():
            message = SimpleNamespace(answer=AsyncMock())
            async with async_session_factory() as session:
                row = await session.get(Project, 7)
                await handlers.show_completion(message, row, session)
            return message.answer.await_args.args[0]

        monkeypatch.setattr(handlers, "workspace_missing", AsyncMock(return_value=True))
        first = await open_card()
        async with async_session_factory() as session:
            session.add(TaskLog(project_id=7, status="success", operation="execute", tokens=100,
                                duration_seconds=1))
            await session.commit()
        assert await open_card() == first

    asyncio.run(scenario())

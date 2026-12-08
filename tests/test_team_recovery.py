import asyncio
import json
import subprocess
from hashlib import sha256
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.api import projects
from backend.core import orchestrator as orchestration
from backend.core.council import scheduled_steps
from backend.core.orchestrator import Runtime
from backend.database.db import Base
from backend.database.models import AgentConfig, CommitState, Project, TaskLog, User, UserModelPreset
from backend.services.project_workspace import MANIFEST, SESSION_SNAPSHOT
from backend.services.team_recovery import capture_slots, required_slots


PLAN = (
    "- [loomis] @Original Dev | app.py | Implement the feature.\n"
    "- [loomis] @Original Art | art.png | Generate an image for @Original Dev.\n"
    "- [loomis] @Original Dev | app.py | Verify the implementation."
)
DIGEST = sha256(PLAN.encode()).hexdigest()


def run_git(workspace, *args):
    return subprocess.check_output(["git", "-C", str(workspace), *args], text=True).strip()


def agent(name, role="conversational"):
    return AgentConfig(name=name, provider="api", model="test", settings={}, agent_role_type=role)


async def database():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


def test_approval_and_progress_are_portable(tmp_path, monkeypatch):
    async def run():
        original, source = await database()
        blank, target = await database()
        try:
            run_git(tmp_path, "init")
            run_git(tmp_path, "-c", "user.name=Test", "-c", "user.email=test@example.com",
                    "commit", "--allow-empty", "-m", "First commit")
            head = run_git(tmp_path, "rev-parse", "HEAD")
            worker = orchestration.Orchestrator()
            monkeypatch.setattr(orchestration, "async_session_factory", source)
            monkeypatch.setattr(orchestration, "require_environment", AsyncMock())
            monkeypatch.setattr(orchestration, "route_plan", AsyncMock(return_value=PLAN))
            monkeypatch.setattr(worker, "wake", lambda *_: None)
            monkeypatch.setattr(worker, "select_host_port", lambda _: None)
            async with source() as session:
                row = Project(owner_id=1, name="Original", workspace_path=str(tmp_path), status="awaiting_approval",
                              plan_content=PLAN, plan_digest=DIGEST, spec_content="Keep the specification.")
                row.agents = [agent("Original Dev"), agent("Original Art", "image_gen")]
                session.add_all([User(id=1), row])
                await session.commit()
                project_id, sync_id = row.id, row.sync_id
                runtime = worker.runtime(project_id)
                assert await worker.start_running(row, runtime, DIGEST) == "running"
                await session.refresh(row)
                assert [(slot["category"], slot["requires_tools"]) for slot in row.team_slots] == [
                    ("universal", True), ("image", False),
                ]
                manifest = json.loads((tmp_path / MANIFEST).read_text(encoding="utf-8"))
                assert manifest["team_slots"] == row.team_slots
                runtime.plan_step = 1
                await worker.save_turn(project_id, runtime, save_progress=True)
                await session.refresh(row)
                assert row.session_snapshot["completed_steps"] == [0]
                assert json.loads((tmp_path / SESSION_SNAPSHOT).read_text(encoding="utf-8")) == row.session_snapshot
                await worker.status(project_id, "paused", turn_state=runtime.snapshot(),
                                    pause_code="user_pause", pause_reason="Test pause", manual_pause=True)
                await session.refresh(row)
                assert row.session_snapshot["status"] == "paused"
                assert row.session_snapshot["last_commit"] == head
            async with target() as session:
                session.add(User(id=2))
                await session.commit()
                restored = await projects.create_project(session, 2, projects.ProjectCreateRequest(
                    name="Moved", workspace_path=str(tmp_path),
                ))
                assert (restored.sync_id, restored.status, restored.head_commit) == (sync_id, "paused", head)
                assert restored.spec_content == "Keep the specification."
                assert restored.plan_content == PLAN
                runtime = Runtime()
                runtime.restore(restored)
                assert runtime.plan_step == 1
                recovery = await projects.team_recovery(restored, session)
                assert [slot.slot for slot in recovery.slots] == [1, 2]
                with pytest.raises(ValueError, match="1, 2"):
                    worker.require_plan(restored, [], approved=True)
        finally:
            await original.dispose()
            await blank.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("first_slot", [1, 2])
def test_slot_import_filters_models_and_reassigns_queue(tmp_path, monkeypatch, first_slot):
    async def run():
        engine, sessions = await database()
        probe = AsyncMock(return_value=0)
        monkeypatch.setattr(projects, "test_config", probe)
        monkeypatch.setattr(projects.orchestrator, "publish_traffic", AsyncMock())
        try:
            async with sessions() as session:
                row = Project(owner_id=1, name="Recover", status="paused", workspace_path=str(tmp_path),
                              plan_content=PLAN, plan_digest=DIGEST, approved_plan_digest=DIGEST,
                              turn_state={"plan_step": 1, "handoff": [55, "old"]},
                              team_slots=capture_slots([agent("Original Dev"), agent("Original Art", "image_gen")]))
                session.add_all([User(id=1), User(id=2), row])
                await session.flush()
                session.add(CommitState(project_id=row.id, commit_hash="a" * 40,
                                        state={"plan_digest": DIGEST, "approved_plan_digest": DIGEST}))
                for preset_id, name, role, tools, owner in [
                    (1, "New Dev", "conversational", True, 1),
                    (2, "New Art", "image_gen", False, 1),
                    (3, "Chat Only", "conversational", False, 1),
                    (4, "Other Owner", "conversational", True, 2),
                ]:
                    session.add(UserModelPreset(
                        id=preset_id, owner_id=owner, name=name, adapter_type="api", agent_role_type=role,
                        config_json={"model": "test", "base_url": "https://example.com/v1",
                                     "api_key": "placeholder", "supports_tools": tools},
                    ))
                await session.commit()
                recovery = await projects.team_recovery(row, session)
                assert [(slot.slot, [model.id for model in slot.models]) for slot in recovery.slots] == [
                    (1, [1]), (2, [2]),
                ]
                for data, status in [
                    (projects.HubImport(slot=1, preset_ids=[2]), 422),
                    (projects.HubImport(slot=1, preset_ids=[3]), 422),
                    (projects.HubImport(slot=2, preset_ids=[1]), 422),
                    (projects.HubImport(slot=1, preset_ids=[4]), 404),
                    (projects.HubImport(preset_ids=[1]), 409),
                ]:
                    with pytest.raises(HTTPException) as exc:
                        await projects.import_presets(data, row, session)
                    assert exc.value.status_code == status
                probe.assert_not_awaited()
                restored = []
                for slot in (first_slot, 3 - first_slot):
                    restored.extend(await projects.import_presets(
                        projects.HubImport(slot=slot, preset_ids=[slot]), row, session,
                    ))
                assert [step[0] for step in scheduled_steps(row.plan_content)] == ["New Dev", "New Art", "New Dev"]
                assert "@Original Dev" not in row.plan_content
                assert "for @New Dev." in row.plan_content
                assert row.turn_state["plan_step"] == 1
                checkpoint = await session.scalar(select(CommitState))
                assert checkpoint.state["approved_plan_digest"] == row.approved_plan_digest
                art = next(item for item in restored if item.name == "New Art")
                assert row.turn_state["handoff"] == [art.id, "old"]
                assert projects.orchestrator.require_plan(row, restored, approved=True) != DIGEST
                assert (await projects.team_recovery(row, session)).slots == []
                with pytest.raises(HTTPException) as exc:
                    await projects.import_presets(projects.HubImport(slot=1, preset_ids=[1]), row, session)
                assert exc.value.status_code == 409
                with pytest.raises(HTTPException) as exc:
                    await projects.delete_agent(row, restored[0], session)
                assert exc.value.status_code == 409
                assert probe.await_count == 2
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_legacy_slot_categories_from_plan_and_history(tmp_path):
    async def run():
        engine, sessions = await database()
        try:
            async with sessions() as session:
                row = Project(owner_id=1, name="Legacy", status="paused", approved_plan_digest=DIGEST,
                              workspace_path=str(tmp_path))
                session.add_all([User(id=1), row])
                await session.flush()
                assert [slot["category"] for slot in await required_slots(session, row, [])] == ["universal"]
                session.add(TaskLog(project_id=row.id, sender_name="Former Agent", operation="completed_step",
                                    duration_seconds=0, status="success"))
                await session.commit()
                assert [slot["original_name"] for slot in await required_slots(session, row, [])] == ["Former Agent"]
                (tmp_path / "PLAN.md").write_text(PLAN, encoding="utf-8")
                slots = await required_slots(session, row, [])
                assert [(slot["original_name"], slot["category"]) for slot in slots] == [
                    ("Original Dev", "universal"), ("Original Art", "image"),
                ]
        finally:
            await engine.dispose()
    asyncio.run(run())

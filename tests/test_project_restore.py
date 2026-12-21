import asyncio
import json
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request

from backend.api import projects
from backend.database.db import Base
from backend.database.models import AgentConfig, AgentMessage, Project, User, UserModelPreset
from backend.services import model_library_sync, project_sync
from backend.services.project_workspace import MANIFEST, restore_workspace, validate_workspace, write_manifest
from worker import tools
from worker.git_bridge import GitBridge


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


def test_workspace_manifest_matches_across_local_project_ids(tmp_path):
    path = tmp_path / "example"
    path.mkdir()
    (path / ".gitignore").write_bytes(b"existing-rule")
    original = Project(id=1, sync_id=str(uuid4()), name="Example", git_repo_url=None)
    restored = Project(id=20, sync_id=original.sync_id, name="Example", git_repo_url=None)
    write_manifest(path, original)
    write_manifest(path, original)

    assert json.loads((path / MANIFEST).read_text(encoding="utf-8")) == {
        "project_id": original.sync_id, "name": original.name, "repo_url": None,
    }
    assert (path / ".gitignore").read_bytes() == b"existing-rule"
    assert (path / ".loomis/.gitignore").read_bytes() == b"*\n"
    assert asyncio.run(restore_workspace(restored, tmp_path)) == str(path.resolve())


@pytest.mark.parametrize("embedded", [False, True])
def test_workspace_checks_origin_and_rejects_conflicting_manifest(tmp_path, monkeypatch, embedded):
    if embedded:
        monkeypatch.setattr(GitBridge, "system_git", AsyncMock(return_value=None))
    git(tmp_path, "init")
    git(tmp_path, "remote", "add", "origin", "git@github.com:example/project.git")
    project = Project(id=42, sync_id=str(uuid4()), name="Example", git_repo_url="https://github.com/example/project")
    asyncio.run(validate_workspace(project, tmp_path.resolve()))

    project.git_repo_url = "https://github.com/example/other"
    with pytest.raises(ValueError, match="Git origin"):
        asyncio.run(validate_workspace(project, tmp_path.resolve()))
    project.git_repo_url = "https://github.com/example/project"
    other = Project(id=43, sync_id=str(uuid4()), name="Other", git_repo_url=project.git_repo_url)
    write_manifest(tmp_path.resolve(), other)
    with pytest.raises(ValueError, match="другому проекту"):
        asyncio.run(validate_workspace(project, tmp_path.resolve()))


def test_workspace_binding_preserves_local_commits(tmp_path, monkeypatch):
    async def run():
        engine = create_async_engine("sqlite+aiosqlite://")
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            path = (tmp_path / "moved").resolve()
            path.mkdir()
            git(path, "init")
            git(path, "remote", "add", "origin", "https://github.com/example/project")
            git(path, "-c", "user.name=Test", "-c", "user.email=test@example.com",
                "commit", "--allow-empty", "-m", "Local commit")
            head = git(path, "rev-parse", "HEAD")
            monkeypatch.setattr(projects, "DATA_ROOT", tmp_path)
            async with sessions() as session:
                session.add(User(id=1))
                row = Project(owner_id=1, name="Example", status="paused", git_repo_url="https://github.com/example/project",
                              workspace_path=str(tmp_path / "old"), approved_plan_digest="a" * 64)
                session.add(row)
                await session.commit()
                view = await projects.project_view(row, session)
                assert view.workspace_missing and view.workspace_path is None
                assert not (tmp_path / "workspaces").exists()
                request = Request({"type": "http", "client": ("127.0.0.1", 12345),
                                   "headers": [(b"host", b"localhost")], "path": "/workspace"})
                await projects.bind_project_workspace(projects.WorkspaceSelection(path=str(path)), row, request, session)
                assert row.workspace_path == str(path)
                assert row.status == "paused" and row.approved_plan_digest == "a" * 64
                assert (await GitBridge(path, row.id).commits())[0]["hash"] == head
                assert git(path, "rev-parse", "HEAD") == head
                (path / "result.txt").write_text("Deliverable", encoding="utf-8")
                GitBridge(path, row.id).clean_workspace(final=True, deliverable="result.txt")
                assert (path / MANIFEST).is_file()
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_agent_snapshot_restores_roster_and_model_hub_relationship(monkeypatch):
    async def run():
        source = create_async_engine("sqlite+aiosqlite://")
        target = create_async_engine("sqlite+aiosqlite://")
        try:
            for engine in (source, target):
                async with engine.begin() as connection:
                    await connection.run_sync(Base.metadata.create_all)
            source_session = async_sessionmaker(source, expire_on_commit=False)
            target_session = async_sessionmaker(target, expire_on_commit=False)
            async with source_session() as session:
                session.add(User(id=1))
                preset = UserModelPreset(id=10, owner_id=1, name="Model Hub", adapter_type="api",
                                         config_json={"model": "example", "base_url": "https://api.example.com/v1",
                                                      "api_key": "test-key", "supports_tools": None})
                project = Project(owner_id=1, name="Example", status="running", plan_content="Plan",
                                  approved_plan_digest="a" * 64)
                session.add_all([preset, project])
                await session.commit()
                baseline = project.agents_revision
                async def checked(project_id, candidate):
                    candidate.settings["tool_check"] = "native"
                    return 0

                monkeypatch.setattr(projects, "test_config", checked)
                monkeypatch.setattr(projects.orchestrator, "publish_traffic", AsyncMock())
                await projects.import_presets(projects.HubImport(preset_ids=[preset.id], slot=1), project, session)
                await session.refresh(project)
                assert project.agents_revision > baseline
                assert project.status == "running" and project.approved_plan_digest == "a" * 64
                initial_exchange = await project_sync.project_exchange(session, 1, None)
                [initial] = initial_exchange.projects
                library = await model_library_sync.exchange_library(session, 1, [])
                agent = await session.scalar(select(AgentConfig))
                agent.name = "Renamed agent"
                agent.enabled = False
                await session.commit()
                delta = await project_sync.project_exchange(session, 1, initial_exchange.versions)
                [changed] = delta.projects
                assert changed.revision == initial.revision
                assert changed.agents_revision > initial.agents_revision
                assert not (await project_sync.project_exchange(session, 1, delta.versions)).projects
                await session.delete(agent)
                await session.commit()
                [removed] = (await project_sync.project_exchange(session, 1, delta.versions)).projects

            async with target_session() as session:
                session.add_all([User(id=1), UserModelPreset(id=10, owner_id=1, name="Other preset",
                                                           adapter_type="api", config_json={"model": "other"})])
                await session.commit()
                await project_sync.apply_snapshots(session, 1, [initial])
                await session.commit()
                agent = await session.scalar(select(AgentConfig))
                local_id = agent.id
                assert agent.preset_id is None
                assert agent.preset_sync_id == str(initial.agents[0].preset_sync_id)
                await model_library_sync.exchange_library(session, 1, library.entries)
                await session.refresh(agent)
                assert agent.preset_id != 10
                assert (await session.get(UserModelPreset, agent.preset_id)).name == "Model Hub"
                session.add(AgentMessage(project_id=agent.project_id, agent_id=local_id,
                                         sender_name=agent.name, target_name="@All", channel="team_chat", content="History"))
                await session.commit()
                await project_sync.apply_snapshots(session, 1, [changed])
                await session.commit()
                await session.refresh(agent)
                assert agent.name == "Renamed agent" and not agent.enabled
                assert agent.id == local_id and agent.preset_id is not None
                legacy = changed.model_copy(update={"revision": changed.revision + 1, "agents": None})
                await project_sync.apply_snapshots(session, 1, [legacy])
                await session.commit()
                assert await session.get(AgentConfig, local_id)
                stale_roster = changed.model_copy(update={"revision": legacy.revision + 1, "agents": [],
                                                        "agents_revision": 0})
                await project_sync.apply_snapshots(session, 1, [stale_roster])
                await session.commit()
                assert await session.get(AgentConfig, local_id)
                await project_sync.apply_snapshots(session, 1, [removed])
                await session.commit()
                assert await session.scalar(select(AgentConfig)) is None
                history = await session.scalar(select(AgentMessage))
                assert history.content == "History" and history.agent_id is None
        finally:
            await source.dispose()
            await target.dispose()

    asyncio.run(run())


@pytest.mark.parametrize(("location", "per_user"), [
    ("Program Files/Git/cmd", False), ("Program Files/Git/bin", False),
    ("Program Files (x86)/Git/cmd", False), ("local/Programs/Git/cmd", True),
])
def test_windows_git_detection_without_path(tmp_path, monkeypatch, location, per_user):
    executable = tmp_path / location / "git.exe"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"")
    executable.chmod(0o755)
    env = {"SystemDrive": str(tmp_path)}
    if per_user:
        env["LOCALAPPDATA"] = str(tmp_path / "local")

    class WindowsEnvironment:
        name = "nt"
        environ = env

        def get_exec_path(self):
            return []

        def __getattr__(self, name):
            return getattr(os, name)

    monkeypatch.setattr(tools, "os", WindowsEnvironment())
    monkeypatch.setattr(tools, "refresh_windows_path", lambda: None)
    monkeypatch.setattr(tools, "registry_value", lambda *args: "")
    monkeypatch.setattr(tools.shutil, "which", lambda name: None)
    monkeypatch.setitem(sys.modules, "winreg", SimpleNamespace(
        HKEY_CURRENT_USER=1, HKEY_LOCAL_MACHINE=2, KEY_WOW64_64KEY=3, KEY_WOW64_32KEY=4,
    ))
    assert tools.resolve_tool_binary("git", {}) == executable


def test_failed_workspace_restore_cannot_commit_with_next_project(monkeypatch):
    from unittest.mock import AsyncMock
    import backend.main as main
    from backend.database.models import Project, User

    async def run():
        async with main.async_session_factory() as session:
            session.add(User(id=44))
            await session.flush()
            session.add_all(Project(id=i, owner_id=44, name=str(i)) for i in (1, 2))
            await session.commit()
        calls = []

        async def reconcile(project, session):
            calls.append(project.id)
            project.name = "restored"
            if len(calls) == 1:
                raise OSError("volume unavailable")
            await session.commit()

        monkeypatch.setattr(main.projects, "reconcile_workspace", reconcile)
        monkeypatch.setattr(main, "migrate_project_metadata", AsyncMock())
        monkeypatch.setattr(main.orchestrator, "recover_active_projects", AsyncMock())
        await main.prepare_projects()
        main.orchestrator.recover_active_projects.assert_awaited_once()
        async with main.async_session_factory() as session:
            assert len(calls) == 2
            assert (await session.get(Project, calls[0])).name == str(calls[0])
            assert (await session.get(Project, calls[1])).name == "restored"

    import asyncio
    asyncio.run(run())

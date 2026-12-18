import asyncio
from uuid import uuid4
from contextlib import asynccontextmanager
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.api import projects
from backend.core.hub_chat import HubChat, HubChatError, HubRequestConflict
from worker.adapters.provider_errors import ProviderOutcomeUnknown
from backend.database.db import Base
from backend.database.models import HubChatMessage, Project, User, UserModelPreset


@asynccontextmanager
async def database(root):
    engine = create_async_engine(f"sqlite+aiosqlite:///{root / 'test.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with sessions.begin() as session:
            session.add(User(id=1, default_projects_dir=str(root), github_username="test", github_token="fake"))
        yield sessions
    finally:
        await engine.dispose()


async def create(sessions, **fields):
    async with sessions() as session:
        return await projects.create_project(session, 1, projects.ProjectCreateRequest(name="Demo", **fields))


def test_write_during_workspace_preparation(tmp_path, monkeypatch):
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        prepare = projects.prepare_workspace

        async def blocked(*args):
            entered.set()
            await release.wait()
            return await prepare(*args)

        monkeypatch.setattr(projects, "prepare_workspace", blocked)
        async with database(tmp_path) as sessions:
            async def write():
                start = monotonic()
                async with sessions.begin() as session:
                    session.add(User(id=2))
                return monotonic() - start

            task = asyncio.create_task(create(sessions))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                writer = asyncio.create_task(write())
                done, _ = await asyncio.wait([writer], timeout=0.5)
            finally:
                release.set()
                await task
            print(f"SQLite write: {await writer * 1000:.1f} ms")
            assert writer in done

    asyncio.run(run())


def test_concurrent_create_and_retry(tmp_path, monkeypatch):
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        url = "https://github.com/test/Demo.git"

        async def remote(*args):
            entered.set()
            await release.wait()
            return url, "fake"

        create_repo = AsyncMock(side_effect=remote)
        link = AsyncMock(side_effect=[RuntimeError("offline"), None])
        monkeypatch.setattr(projects, "create_github_repo", create_repo)
        monkeypatch.setattr(projects.GitBridge, "link_origin", link)
        fields = dict(github_visibility="private", commit_mode="exact_count")
        async with database(tmp_path) as sessions:
            first = asyncio.create_task(create(sessions, **fields))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                async with sessions() as session:
                    assert await session.scalar(select(Project.id)) is None
                for extra in ({}, {"description": "different request, same path"}):
                    with pytest.raises(HTTPException) as conflict:
                        await create(sessions, **fields, **extra)
                    assert conflict.value.status_code == 409
            finally:
                release.set()
            with pytest.raises(HTTPException) as failed:
                await first
            assert failed.value.status_code == 422
            result = await create(sessions, **fields)
            assert result.git_repo_url == url
            create_repo.assert_awaited_once()
            assert link.await_count == 2
            async with sessions() as session:
                assert list(await session.scalars(select(Project.id))) == [result.id]
                assert await session.scalar(select(projects.ProjectSetup.project_id)) is None

    asyncio.run(run())


@pytest.mark.parametrize("change", ["preset", "history", None])
def test_hub_rechecks_after_model(tmp_path, monkeypatch, change):
    async def run():
        async with database(tmp_path) as sessions:
            chat = HubChat(tmp_path / "hub", sessions)
            async with sessions.begin() as session:
                session.add(UserModelPreset(id=1, name="Demo", owner_id=1, adapter_type="api",
                                            config_json={"model": "before"}))

            async def model(*args, **kwargs):
                assert sessions.kw["bind"].pool.checkedout() == 0
                async with sessions.begin() as session:
                    if change == "preset":
                        preset = await session.get(UserModelPreset, 1)
                        preset.config_json = {"model": "after"}
                    elif change == "history":
                        session.add(HubChatMessage(user_id=1, preset_id=1, role="user", content="other"))
                return SimpleNamespace(status="success", message="response", tokens=2)

            monkeypatch.setattr(chat, "_reply", model)
            if change:
                with pytest.raises(HubChatError) as error:
                    await chat.send(1, 1, "question", [])
                assert error.value.status_code == 409
            else:
                await chat.send(1, 1, "question", [])
            expected = {"preset": [], "history": ["other"], None: ["question", "response"]}
            assert [row.content for row in await chat.history(1, 1)] == expected[change]

    asyncio.run(run())


@pytest.mark.parametrize("editing", [False, True])
def test_retry_after_push(tmp_path, monkeypatch, editing):
    async def run():
        async with database(tmp_path) as sessions:
            url = "https://github.com/test/Demo.git"

            async def remote(*args):
                assert sessions.kw["bind"].pool.checkedout() == 0
                return url, "fake"

            create_repo = AsyncMock(side_effect=remote)
            push = AsyncMock()
            link = AsyncMock(side_effect=[RuntimeError("failed"), None])
            monkeypatch.setattr(projects, "create_github_repo", create_repo)
            monkeypatch.setattr(projects.github, "system_git_available", AsyncMock(return_value=True))
            monkeypatch.setattr(projects.github, "initialize_project_git", AsyncMock(return_value=True))
            monkeypatch.setattr(projects.github, "push_project_github", push)
            monkeypatch.setattr(projects.github, "link_project_origin", link)
            if editing:
                existing = await create(sessions)

            async def provision():
                if not editing:
                    return await create(sessions, github_visibility="private")
                async with sessions() as session:
                    project = await session.get(Project, existing.id)
                    return await projects.edit_project(projects.ProjectPatch(github_visibility="private"),
                                                       project, session)

            with pytest.raises(HTTPException) as failed:
                await provision()
            assert failed.value.status_code == 422
            result = await provision()
            assert result.git_repo_url == url
            create_repo.assert_awaited_once()
            push.assert_awaited_once()
            assert link.await_count == 2

    asyncio.run(run())


def test_same_name_has_one_winner(tmp_path):
    async def run():
        async with database(tmp_path) as sessions:
            results = await asyncio.gather(create(sessions), create(sessions), return_exceptions=True)
            assert sum(isinstance(row, Project) for row in results) == 1
            assert sum(isinstance(row, HTTPException) and row.status_code == 409 for row in results) == 1
            async with sessions() as session:
                assert (await session.scalars(select(Project.name))).all() == ["Demo"]

    asyncio.run(run())


def test_upgrade_existing_projects(tmp_path):
    from sqlalchemy import create_engine, inspect
    from backend.main import initialize_schema

    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    try:
        with engine.begin() as connection:
            Base.metadata.create_all(connection, tables=[
                table for table in Base.metadata.sorted_tables if table.name != "project_setups"
            ])
            connection.execute(User.__table__.insert().values(id=1))
            connection.execute(Project.__table__.insert().values(owner_id=1, name="Existing"))
        with engine.begin() as connection:
            initialize_schema(connection)
            assert inspect(connection).has_table("project_setups")
            assert connection.scalar(select(Project.name)) == "Existing"
    finally:
        engine.dispose()


@pytest.mark.parametrize("outcome", ["saved", "unknown", "reset", "concurrent"])
def test_hub_receipt_survives_client_loss(tmp_path, monkeypatch, outcome):
    async def run():
        async with database(tmp_path) as sessions:
            async with sessions.begin() as session:
                session.add(UserModelPreset(id=1, name="Demo", owner_id=1, adapter_type="api",
                                            config_json={"model": "before"}))
            first, second = [HubChat(tmp_path / "hub", sessions) for _ in range(2)]
            key = uuid4()

            async def model(*args, **kwargs):
                assert sessions.kw["bind"].pool.checkedout() == 0
                if outcome == "unknown":
                    raise ProviderOutcomeUnknown()
                if outcome == "reset":
                    await second.reset(1, 1)
                if outcome == "concurrent":
                    with pytest.raises(HubRequestConflict):
                        await second.send(1, 1, "question", [], request_id=key)
                return SimpleNamespace(status="success", message="response", tokens=2)

            mock = AsyncMock(side_effect=model)
            monkeypatch.setattr(first, "_reply", mock)
            monkeypatch.setattr(second, "_reply", mock)
            if outcome in {"saved", "concurrent"}:
                reply = await first.send(1, 1, "question", [], request_id=key)
                replay = await second.send(1, 1, "question", [], request_id=key)
                assert reply.id == replay.id and replay.content == "response"
                assert len(await second.history(1, 1)) == 2
                with pytest.raises(HubChatError) as conflict:
                    await second.send(1, 1, "different", [], request_id=key)
                assert conflict.value.status_code == 409
                await second.reset(1, 1)
            else:
                with pytest.raises(HubChatError) as error:
                    await first.send(1, 1, "question", [], request_id=key)
                assert error.value.status_code == (502 if outcome == "unknown" else 409)
            with pytest.raises(HubRequestConflict):
                await second.send(1, 1, "question", [], request_id=key)
            assert not await second.history(1, 1)
            mock.assert_awaited_once()

    asyncio.run(run())

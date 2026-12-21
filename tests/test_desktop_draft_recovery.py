"""Local-only restart, expiry, exactly-once import and stale-window regression checks."""
import asyncio
from datetime import timedelta
import json
from uuid import uuid4

import httpx
from sqlalchemy import update

from backend.database.db import async_session_factory
from backend.database.models import HubChatDraft, Project, ProjectComposerFile, User, UserModelPreset, utc_now
from backend.main import app
from backend.api.auth import _access_token


def client(owner=20):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis",
                             headers={"Authorization": "Bearer " + _access_token(owner)})


async def seed():
    async with async_session_factory() as session:
        session.add_all([User(id=20), User(id=21)])
        await session.flush()
        session.add(Project(id=42, name="Test", owner_id=20))
        session.add(UserModelPreset(id=1, owner_id=20, name="QA", adapter_type="openai", config_json={}))
        await session.commit()


def test_local_unsent_voice_text_and_receipt_id_survive_reopen(monkeypatch):
    async def run():
        await seed()
        route = "/api/hub/models/1/draft"
        async with client() as first, client(21) as other:
            monkeypatch.delenv("LOOMIS_DESKTOP_EMBEDDED", raising=False)
            assert (await first.get(route)).status_code == 404
            monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")
            assert (await other.get(route)).status_code == 404
            assert (await first.get(route)).json()["version"] == 0
            body = dict(text="Черновик", version=0, ids=[None, None])
            files = [("file", ("Голос.webm", b"fake audio")), ("file", ("b.md", b"two"))]
            assert (await first.put(route, data={"draft": json.dumps(body)}, files=files)).status_code == 200
            assert (await first.put(route, data={"draft": json.dumps(body)}, files=files)).status_code == 409
            assert (await other.get(route + "/1/0")).status_code == 404
        async with client() as second:
            assert (await second.get("/api/hub/models/1/chat")).json() == []
            assert (await second.get(route)).json()["text"] == body["text"]
            assert (await second.get(route + "/1/0")).content == b"fake audio"
            assert (await second.get(route + "/1/1")).content == b"two"
            request_id = str(uuid4())
            body.update(version=1, ids=[str(uuid4()), str(uuid4())], request_id=request_id, reuse_files=True)
            assert (await second.put(route, data={"draft": json.dumps(body)})).json() == {"version": 2}
            assert (await second.get(route)).json()["request_id"] == request_id
            assert (await second.get(route + "/1/0")).status_code == 404
            assert (await second.get(route + "/2/0")).content == b"fake audio"
            async with async_session_factory() as session:
                await session.execute(update(HubChatDraft).values(expires_at=utc_now() - timedelta(days=1)))
                await session.commit()
            assert (await second.get(route)).json()["files"] == []
            assert (await second.get(route + "/2/0")).status_code == 404
    asyncio.run(run())


def test_staged_import_is_private_and_can_be_resumed_or_discarded(monkeypatch):
    monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")

    async def run():
        await seed()
        draft = "/api/projects/42/spec-draft"
        items = "/api/projects/42/spec-items"
        routes = [draft + "/files/" + str(uuid4()) for _ in range(2)]
        async with client() as first, client(21) as other:
            for path in routes:
                result = await first.put(path, files={"file": ("Тест.md", "Строка".encode())})
                assert result.status_code == 201
                assert (await other.post(path)).status_code == 404
            assert (await first.get(items)).json() == []
        async with client() as second:
            assert len((await second.get(draft)).json()["pending_files"]) == 2
            assert (await second.delete(routes[0])).status_code == 204
            assert (await second.post(routes[0])).status_code == 404
            assert (await second.post(routes[1])).status_code == 201
            assert (await second.post(routes[1])).status_code == 404
            assert (await second.get(draft)).json()["pending_files"] == []
            [item] = (await second.get(items)).json()
            assert item["content"] == "Строка"
    asyncio.run(run())


def test_expired_files_free_slots_before_the_cleanup_job(monkeypatch):
    monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")

    async def run():
        await seed()
        path = "/api/projects/42/chat/draft"
        async with client() as first:
            for i in range(6):
                if i == 5:
                    async with async_session_factory() as session:
                        await session.execute(update(ProjectComposerFile).values(expires_at=utc_now() - timedelta(days=1)))
                        await session.commit()
                assert (await first.put(path + "/files/" + str(uuid4()), files={"file": ("a.md", b"item")})).is_success
            assert len((await first.get(path)).json()["composer_files"]) == 1
    asyncio.run(run())

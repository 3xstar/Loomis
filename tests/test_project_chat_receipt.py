"""Reconnecting to project chat must not dispatch the same model request twice."""
import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx

from backend.api import auth, projects
from backend.database.db import async_session_factory
from backend.database.models import Project, User
from backend.main import app


def test_duplicate_chat_claim_is_visible_and_calls_the_worker_only_once(monkeypatch):
    async def verify():
        entered, finish = asyncio.Event(), asyncio.Event()

        async def mock_chat(*args, **kwargs):
            entered.set()
            await finish.wait()
            return [{"status": "queued"}]

        probe = AsyncMock(side_effect=mock_chat)
        monkeypatch.setattr(projects.orchestrator, "chat", probe)
        async with async_session_factory() as session:
            session.add_all((User(id=20), User(id=21)))
            await session.flush()
            session.add(Project(id=1, name="Test project", owner_id=20))
            await session.commit()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            owner = {"Authorization": f"Bearer {auth._access_token(20)}"}
            other = {"Authorization": f"Bearer {auth._access_token(21)}"}
            chat = "/api/projects/1/chat"
            payload = {"question": "Keep this part", "request_id": str(uuid4())}
            receipt = f'{chat}/receipts/{payload["request_id"]}'
            assert (await client.get(receipt, headers=owner)).json() == {"receipt_state": "not_found"}
            first = asyncio.create_task(client.post(chat, headers=owner, json=payload))
            try:
                await asyncio.wait_for(entered.wait(), 3)
                assert (await client.post(chat, headers=owner, json=payload)).json() == {"receipt_state": "pending"}
                assert (await client.get(receipt, headers=owner)).json() == {"receipt_state": "pending"}
                assert (await client.get(receipt, headers=other)).status_code in (403, 404)
                conflict = await client.post(chat, headers=owner, json={**payload, "question": "Not the first request"})
                assert conflict.status_code == 409
            finally:
                finish.set()
                sent = await asyncio.wait_for(first, 3)
            expected = {"receipt_state": "completed", "responses": [{"status": "queued"}], "status": "running"}
            assert sent.json() == expected
            assert (await client.get(receipt, headers=owner)).json() == expected
            assert (await client.post(chat, headers=owner, json=payload)).json() == expected
            probe.assert_awaited_once()

    asyncio.run(verify())


def test_error_is_uncertain_not_automatically_restarted(monkeypatch):
    probe = AsyncMock(side_effect=RuntimeError("provider outcome unknown"))
    monkeypatch.setattr(projects.orchestrator, "chat", probe)

    async def verify():
        async with async_session_factory() as session:
            session.add(User(id=20))
            await session.flush()
            session.add(Project(id=1, name="Test project", owner_id=20))
            await session.commit()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            headers = {"Authorization": f"Bearer {auth._access_token(20)}"}
            chat = "/api/projects/1/chat"
            payload = {"question": "Only send once", "request_id": str(uuid4())}
            assert (await client.post(chat, headers=headers, json=payload)).status_code == 409
            assert (await client.post(chat, headers=headers, json=payload)).json() == {"receipt_state": "uncertain"}
            probe.assert_awaited_once()

    asyncio.run(verify())


def test_interrupted_request_leaves_durable_claim_for_reconnection(monkeypatch):
    async def verify():
        entered = asyncio.Event()

        async def mock_chat(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        probe = AsyncMock(side_effect=mock_chat)
        monkeypatch.setattr(projects.orchestrator, "chat", probe)
        async with async_session_factory() as session:
            session.add(User(id=20))
            await session.flush()
            session.add(Project(id=1, name="Test project", owner_id=20))
            await session.commit()
        headers = {"Authorization": f"Bearer {auth._access_token(20)}"}
        path = "/api/projects/1/chat"
        payload = {"question": "Not safe to replay", "request_id": str(uuid4())}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            first = asyncio.create_task(client.post(path, headers=headers, json=payload))
            try:
                await asyncio.wait_for(entered.wait(), 3)
            finally:
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            assert (await client.get(f'{path}/receipts/{payload["request_id"]}', headers=headers)).json() == {
                "receipt_state": "pending",
            }
            assert (await client.post(path, headers=headers, json=payload)).json() == {"receipt_state": "pending"}
            probe.assert_awaited_once()

    asyncio.run(verify())

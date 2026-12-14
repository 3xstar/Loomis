"""Autosaving the composer does not invoke a model or overwrite a newer draft."""
import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx

from backend.api import auth, projects
from backend.database.db import async_session_factory
from backend.database.models import Project, User
from backend.main import app


def test_project_draft_is_versioned_and_scoped(monkeypatch):
    chat = AsyncMock(side_effect=AssertionError("a draft must not call chat"))
    monkeypatch.setattr(projects.orchestrator, "chat", chat)

    async def verify():
        async with async_session_factory() as session:
            session.add_all((User(id=20), User(id=21)))
            await session.flush()
            session.add_all((Project(id=1, name="Test", owner_id=20), Project(id=2, name="Other project", owner_id=20)))
            await session.commit()
        path = "/api/projects/1/chat/draft"
        owner = {"Authorization": f"Bearer {auth._access_token(20)}"}
        other = {"Authorization": f"Bearer {auth._access_token(21)}"}
        request_id = str(uuid4())
        payload = {"version": 0, "text": "My edited draft", "delivery": {
            "request_id": request_id, "question": "Original message", "clear_on_complete": False,
        }}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            response = await client.get(path, headers=owner)
            assert response.headers["Cache-Control"] == "no-store"
            assert response.json() == {"version": 0, "text": "", "delivery": None}
            assert (await client.get(path, headers=other)).status_code == 404
            assert (await client.put(path, headers=other, json=payload)).status_code == 404
            assert (await client.put(path, headers=owner, json={**payload, "text": "X" * 32001})).status_code == 422
            saved = (await client.put(path, headers=owner, json=payload)).json()
            assert saved == {**payload, "version": 1}
            assert (await client.put(path, headers=owner, json=payload)).json() == saved
            assert (await client.put(path, headers=owner, json={**payload, "text": "Stale edit"})).status_code == 409
            assert (await client.get(path, headers=owner)).json() == saved
            assert (await client.get("/api/projects/2/chat/draft", headers=owner)).json()["text"] == ""
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as reopened:
            assert (await reopened.get(path, headers=owner)).json() == saved
            assert (await reopened.get(f"/api/projects/1/chat/receipts/{request_id}", headers=owner)).json() == {
                "receipt_state": "not_found",
            }
            cleared = await reopened.put(path, headers=owner, json={**saved, "text": "", "delivery": None})
            assert cleared.json() == {"version": 2, "text": "", "delivery": None}
        chat.assert_not_awaited()

    asyncio.run(verify())


def test_simultaneous_draft_writes_cannot_both_win():
    async def verify():
        async with async_session_factory() as session:
            session.add(User(id=20))
            await session.flush()
            session.add(Project(id=1, name="Test", owner_id=20))
            await session.commit()
        path = "/api/projects/1/chat/draft"
        owner = {"Authorization": f"Bearer {auth._access_token(20)}"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            start = {"version": 0, "text": "Baseline"}
            assert (await client.put(path, headers=owner, json=start)).status_code == 200
            replies = await asyncio.gather(*(
                client.put(path, headers=owner, json={"version": 1, "text": content})
                for content in ("First tab", "Second tab")
            ))
            assert sorted(reply.status_code for reply in replies) == [200, 409]
            winner = next(reply.json() for reply in replies if reply.status_code == 200)
            assert (await client.get(path, headers=owner)).json() == winner

    asyncio.run(verify())


def test_draft_receipt_accepts_attachment_without_caption_and_stores_no_binary():
    async def verify():
        async with async_session_factory() as session:
            session.add(User(id=20))
            await session.flush()
            session.add(Project(id=1, name="Test", owner_id=20))
            await session.commit()
        path = "/api/projects/1/chat/draft"
        owner = {"Authorization": f"Bearer {auth._access_token(20)}"}
        delivery = {"request_id": str(uuid4()), "question": "", "clear_on_complete": False}
        attachment = {"name": "sample.png", "size": 20, "sha256": "a" * 64}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            start = {"version": 0, "text": "Draft", "delivery": delivery}
            assert (await client.put(path, headers=owner, json=start)).status_code == 422

            payload = {**start, "delivery": {**delivery, "attachment": {**attachment, "bytes": "raw data"}}}
            assert (await client.put(path, headers=owner, json=payload)).status_code == 422

            payload["delivery"]["attachment"] = attachment
            assert (await client.put(path, headers=owner, json=payload)).json() == {**payload, "version": 1}
            assert (await client.get(path, headers=owner)).json() == {**payload, "version": 1}

    asyncio.run(verify())

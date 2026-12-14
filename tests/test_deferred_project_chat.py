"""Deferring status never resends, forgets the claim, or mutates a newer draft."""
import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from backend.api import auth, projects
from backend.database.db import async_session_factory
from backend.database.models import Project, ProjectChatReceipt, User
from backend.main import app


def owner_headers(user_id=20):
    return {"Authorization": f"Bearer {auth._access_token(user_id)}"}


async def seed():
    async with async_session_factory() as session:
        session.add_all((User(id=20), User(id=21)))
        await session.flush()
        session.add_all([Project(id=1, name="Test", owner_id=20), Project(id=2, name="Other project", owner_id=20)])
        await session.commit()


@pytest.mark.parametrize("newer_text", [False, True])
def test_defer_is_atomic_preserves_caption_and_original_claim(monkeypatch, newer_text):
    async def verify():
        entered, finish = asyncio.Event(), asyncio.Event()

        async def hold(*_args, **_kwargs):
            entered.set()
            await finish.wait()
            return [{"status": "queued"}]

        probe = AsyncMock(side_effect=hold)
        monkeypatch.setattr(projects.orchestrator, "chat", probe)
        await seed()
        owner, other = owner_headers(), owner_headers(21)
        draft_path = "/api/projects/1/chat/draft"
        root = "/api/projects/1/chat"
        request_id = str(uuid4())
        question = "The original request"
        text = "Keep the new unsent draft" if newer_text else question
        text_after = text if newer_text else ""
        receipt_path = f"{root}/receipts/{request_id}"
        draft = {"version": 0, "text": text, "delivery": {
            "request_id": request_id, "question": question, "clear_on_complete": not newer_text,
        }}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            assert (await client.put(draft_path, headers=owner, json=draft)).json() == {**draft, "version": 1}
            assert (await client.post(receipt_path + "/defer", headers=owner, json={"version": 1})).status_code == 409
            send = {"question": question, "request_id": request_id}
            task = asyncio.create_task(client.post(root, headers=owner, json=send))
            try:
                await asyncio.wait_for(entered.wait(), 4)
                assert (await client.post(receipt_path + "/defer", headers=other, json={"version": 1})).status_code == 404
                assert (await client.post(receipt_path + "/defer", headers=owner, json={"version": 0})).status_code == 409
                expected = {"deferred": True, "draft": {"version": 2, "text": text_after, "delivery": None}}
                first, second = await asyncio.gather(*[
                    client.post(receipt_path + "/defer", headers=owner, json={"version": 1}) for _ in range(2)
                ])
                assert first.json() == second.json() == expected
                listed = await client.get(root + "/deferred", headers=owner)
                assert listed.headers["Cache-Control"] == "no-store"
                row = listed.json()["items"][0]
                assert row["question"] == question and row["request_id"] == request_id and row["state"] == "pending"
                assert (await client.get(root + "/deferred", headers=other)).status_code == 404
                assert (await client.get(root.replace("/1/", "/2/") + "/deferred", headers=owner)).json()["items"] == []
                assert (await client.get(receipt_path, headers=owner)).json() == {"receipt_state": "pending", "deferred": True}
                assert (await client.put(draft_path, headers=owner, json={**draft, "version": 2})).status_code == 409
                assert (await client.get(draft_path, headers=owner)).json() == {**expected["draft"], "has_deferred": True}
                assert (await client.post(root, headers=owner, json=send)).json() == {"receipt_state": "pending"}
                probe.assert_awaited_once()
            finally:
                finish.set()
                sent = await asyncio.wait_for(task, 4)
            assert sent.json()["receipt_state"] == "completed"
            assert (await client.get(root + "/deferred", headers=owner)).json()["items"][0]["state"] == "completed"
            assert (await client.get(receipt_path, headers=owner)).json()["deferred"] is True
            assert (await client.post(root, headers=owner, json=send)).json() == sent.json()
            probe.assert_awaited_once()

    asyncio.run(verify())


def test_deferred_status_is_available_when_the_old_worker_is_gone_and_can_page(monkeypatch):
    chat = AsyncMock(side_effect=AssertionError("Reviewing old statuses must not call chat"))
    monkeypatch.setattr(projects.orchestrator, "chat", chat)

    async def verify():
        await seed()
        owner = owner_headers()
        root = "/api/projects/1/chat"
        records = [str(uuid4()) for _ in range(11)]
        async with async_session_factory() as session:
            session.add_all([ProjectChatReceipt(project_id=1, request_id=rid, fingerprint="f" * 64, state="uncertain")
                             for rid in records])
            await session.commit()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            version = 0
            for rid in records:
                # The predecessor may have crashed after claiming an attachment but before yielding a result.
                delivery = {"request_id": rid, "question": "", "clear_on_complete": True,
                            "attachment": {"name": "note.webm", "size": 42, "sha256": "a" * 64}}
                write = await client.put(root + "/draft", headers=owner,
                                         json={"version": version, "text": "", "delivery": delivery})
                assert write.status_code == 200
                version = write.json()["version"]
                result = await client.post(f"{root}/receipts/{rid}/defer", headers=owner, json={"version": version})
                assert result.status_code == 200
                version = result.json()["draft"]["version"]

            first = (await client.get(root + "/deferred", headers=owner)).json()
            assert [x["request_id"] for x in first["items"]] == records[:0:-1]
            assert all(x["state"] == "uncertain" and x["filename"] == "note.webm" for x in first["items"])
            more = (await client.get(root + "/deferred", headers=owner,
                                     params={"before_id": first["next_before_id"]})).json()
            assert [x["request_id"] for x in more["items"]] == records[:1]
            assert more["next_before_id"] is None
            chat.assert_not_awaited()

    asyncio.run(verify())

"""Embedded desktop persists the outgoing attachment without dispatching a request."""
import asyncio
from datetime import timedelta
from hashlib import sha256
import json
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx

from backend.api import auth, projects
from backend.database.db import async_session_factory
from backend.database.models import Project, ProjectChatAttachmentDraft, User, utc_now
from backend.main import app


def test_local_outbox_is_scoped_validated_expiring_and_removed_on_clear(monkeypatch):
    chat = AsyncMock(side_effect=AssertionError("draft endpoints must not call the model"))
    monkeypatch.setattr(projects.orchestrator, "chat", chat)
    monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")

    async def verify():
        async with async_session_factory() as session:
            session.add_all((User(id=20), User(id=21)))
            await session.flush()
            session.add_all([Project(id=1, name="Test", owner_id=20), Project(id=2, name="Other", owner_id=20)])
            await session.commit()
        path = "/api/projects/1/chat/draft"
        owner = {"Authorization": f"Bearer {auth._access_token(20)}"}
        other = {"Authorization": f"Bearer {auth._access_token(21)}"}
        file = b"\x89PNG\r\n\x1a\nexample"
        rid = str(uuid4())
        metadata = {"name": "sample.png", "size": len(file), "sha256": sha256(file).hexdigest()}
        delivery = {"request_id": rid, "question": "", "clear_on_complete": True, "attachment": metadata}
        payload = {"version": 0, "text": "Draft", "delivery": delivery}
        staged = f"{path}/attachment/{rid}"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            async def put(body=payload, data=file, headers=owner):
                return await client.put(f"{path}/attachment", headers=headers, data={"draft": json.dumps(body)},
                                        files={"file": ("sample.png", data)})
            assert (await client.get(staged, headers=owner)).status_code == 404
            assert (await put(headers=other)).status_code == 404
            assert (await put(data=file + b"x")).status_code == 422
            draft = (await client.get(path, headers=owner)).json()
            assert draft["version"] == 0 and draft["local_attachment_outbox"] is True
            saved = (await put()).json()
            assert saved == {**payload, "version": 1}
            assert (await put()).json() == saved  # Lost save acknowledgement is harmless.
            assert (await put({**payload, "text": "Stale edit"})).status_code == 409
            assert (await client.get(staged, headers=other)).status_code == 404
            assert (await client.get(staged.replace("/1/", "/2/"), headers=owner)).status_code == 404
            assert (await client.get(f"{path}/attachment/{uuid4()}", headers=owner)).status_code == 404
            updated = (await client.put(path, headers=owner, json={**saved, "text": "Newer caption"})).json()
            assert updated["version"] == 2

        # A new HTTP session can recover the file without a POST or the original browser file object.
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as reopened:
            restored = await reopened.get(staged, headers=owner)
            assert restored.content == file
            assert restored.headers["Cache-Control"] == "no-store"
            assert restored.headers["Content-Type"] == "application/octet-stream"
            assert restored.headers["Content-Disposition"] == "attachment"
            monkeypatch.setattr(projects, "utc_now", lambda: utc_now() + timedelta(days=8))
            assert (await reopened.get(staged, headers=owner)).status_code == 404
            monkeypatch.setattr(projects, "utc_now", utc_now)
            assert (await reopened.get(staged, headers=owner)).content == file
            cleared = await reopened.put(path, headers=owner, json={**updated, "delivery": None})
            assert cleared.json() == {"version": 3, "text": "Newer caption", "delivery": None}
            assert (await reopened.get(staged, headers=owner)).status_code == 404
        async with async_session_factory() as session:
            assert await session.get(ProjectChatAttachmentDraft, 1) is None
        chat.assert_not_awaited()

    asyncio.run(verify())


def test_outbox_does_not_accept_binary_on_hosted_backend(monkeypatch):
    monkeypatch.delenv("LOOMIS_DESKTOP_EMBEDDED", raising=False)

    async def verify():
        async with async_session_factory() as session:
            session.add(User(id=20))
            await session.flush()
            session.add(Project(id=1, name="Test", owner_id=20))
            await session.commit()
        headers = {"Authorization": f"Bearer {auth._access_token(20)}"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            root = "/api/projects/1/chat/draft"
            assert (await client.put(root + "/attachment", headers=headers)).status_code == 404
            assert (await client.get(root + "/attachment/" + str(uuid4()), headers=headers)).status_code == 404
            assert (await client.get(root, headers=headers)).status_code == 200

    asyncio.run(verify())


def test_embedded_remote_database_cannot_stage_local_files(monkeypatch):
    from types import SimpleNamespace
    from sqlalchemy.engine import make_url

    monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")
    for value in ("postgresql+asyncpg://user@example.test/loomis", "sqlite+aiosqlite:///:memory:",
                  "sqlite+aiosqlite:////tmp/unrelated.db"):
        monkeypatch.setattr(projects, "db_engine", SimpleNamespace(url=make_url(value)))
        assert projects.attachment_draft_enabled() is False


def test_unsubmitted_file_recovery_and_transfer_to_outbox(monkeypatch):
    chat = AsyncMock(side_effect=AssertionError("no dispatch"))
    monkeypatch.setattr(projects.orchestrator, "chat", chat)

    async def verify():
        async with async_session_factory() as session:
            session.add_all((User(id=20), User(id=21)))
            await session.flush()
            session.add_all([Project(id=1, name="Test", owner_id=20), Project(id=2, name="Other", owner_id=20)])
            await session.commit()
        path = "/api/projects/1/chat/draft"
        owner = {"Authorization": f"Bearer {auth._access_token(20)}"}
        other = {"Authorization": f"Bearer {auth._access_token(21)}"}
        file = b"\x89PNG\r\n\x1a\nexample"
        rid = str(uuid4())
        stored = f"{path}/files/{rid}"
        meta = {"name": "sample.png", "size": len(file), "sha256": sha256(file).hexdigest()}
        files = {"file": (meta["name"], file)}
        monkeypatch.delenv("LOOMIS_DESKTOP_EMBEDDED", raising=False)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis", headers=owner) as client:
            assert (await client.put(stored, files=files)).status_code == 404
            monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")
            assert (await client.put(stored, files=files, headers=other)).status_code == 404
            assert (await client.put(stored, files=files)).json() == {**meta, "id": rid}
            assert (await client.put(stored, files=files)).status_code == 200
            assert (await client.put(stored, files={"file": ("other", file)})).status_code == 409
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis", headers=owner) as client:
            draft = (await client.get(path)).json()
            assert draft["composer_files"] == [{**meta, "id": rid}] and not draft["delivery"]
            assert (await client.get(stored)).content == file
            assert (await client.get(stored, headers=other)).status_code == 404
            assert (await client.get(stored.replace("/1/", "/2/"))).status_code == 404
            urls = [f"{path}/files/{uuid4()}" for i in range(5)]
            for url in urls[:4]:
                assert (await client.put(url, files=files)).status_code == 200
            assert (await client.put(urls[-1], files=files)).status_code == 409
            for url in urls:
                assert (await client.delete(url)).status_code == 204
            delivery = {"request_id": rid, "question": "", "clear_on_complete": True, "attachment": meta}
            payload = {"version": 0, "text": "Draft", "delivery": delivery}
            ack = await client.put(f"{path}/attachment", files=files, data={"draft": json.dumps(payload)})
            assert ack.status_code == 200
            assert (await client.get(stored)).status_code == 404
            assert (await client.get(path)).json()["composer_files"] == []
            assert (await client.get(f"{path}/attachment/{rid}")).content == file
            assert (await client.put(stored, files=files)).status_code == 409
            chat.assert_not_awaited()

    asyncio.run(verify())

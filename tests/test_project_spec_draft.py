import asyncio

import httpx
from backend.api import auth
from backend.database.db import async_session_factory
from backend.database.models import Project, User
from backend.main import app


def test_recover_spec_and_note_without_sending_or_leaking_to_another_owner():
    async def run():
        async with async_session_factory() as session:
            session.add_all((User(id=20), User(id=21)))
            await session.flush()
            session.add_all([Project(id=1, name="Test", owner_id=20), Project(id=2, name="Other", owner_id=20)])
            await session.commit()
        path = "/api/projects/1/spec-draft"
        notes = "/api/projects/1/spec-items"
        owner = {"Authorization": f"Bearer {auth._access_token(20)}"}
        other = {"Authorization": f"Bearer {auth._access_token(21)}"}
        pending = dict(version=0, text="Платформер", note="Keep my draft", edit=None)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis", headers=owner) as client:
            assert (await client.get(path, headers=other)).status_code == 404
            assert (await client.put(path, headers=other, json=pending)).status_code == 404
            assert (await client.put(path, json=pending)).json() == {**pending, "version": 1}
            assert (await client.put(path, json=pending)).json()["version"] == 1
            assert (await client.put(path, json={**pending, "text": "late"})).status_code == 409
            assert (await client.get(notes)).json() == []
            assert (await client.get("/api/projects/2/spec-draft")).json()["text"] == ""
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis", headers=owner) as client:
            restored = await client.get(path)
            assert restored.headers["Cache-Control"] == "no-store"
            assert restored.json() == {**pending, "version": 1}
            item = (await client.post(notes, json={"text": pending["note"]})).json()
            saved = (await client.get(path)).json()
            assert saved == {**pending, "version": 2, "note": ""}
            editing = {**saved, "edit": {"id": item["id"], "content": "My private edit"}}
            assert (await client.put(path, json=editing)).status_code == 200
            assert (await client.get(notes)).json()[0]["content"] == pending["note"]
            assert (await client.put("/api/projects/2/spec-draft", json={**editing, "version": 0})).status_code == 404
            assert (await client.patch(notes + "/" + str(item["id"]), json={"text": "My private edit"})).status_code == 200
            assert (await client.get(path)).json() == {**saved, "version": 4}
            assert (await client.put(path, json={**saved, "text": "x"*250001})).status_code == 422
            async with async_session_factory() as session:
                assert (await session.get(Project, 1)).status == "draft"
    asyncio.run(run())

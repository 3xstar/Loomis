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


def test_stale_spec_cannot_start_planning_or_resubmit_a_consumed_note():
    async def run():
        async with async_session_factory() as session:
            session.add(User(id=20))
            await session.flush()
            session.add(Project(id=1, name="Test", owner_id=20))
            await session.commit()
        owner = {"Authorization": f"Bearer {auth._access_token(20)}"}
        prefix = "/api/projects/1/"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis" + prefix,
                                     headers=owner) as client:
            initial = dict(version=0, text="Current", note="Keep offline", edit=None)
            assert (await client.put("spec-draft", json=initial)).status_code == 200
            note = dict(text="Keep offline", draft_version=1)
            first = (await client.post("spec-items", json=note)).json()
            # Simulate the client losing the acknowledgement after commit.
            assert (await client.post("spec-items", json=note)).json() == first
            assert (await client.get("spec-items")).json() == [first]
            clean = dict(version=2, text="Current", note="", edit=None)
            assert (await client.get("spec-draft")).json() == clean
            assert (await client.put("spec-draft", json=clean)).json() == clean
            assert (await client.post("spec-items", json={**note, "text": "Other"})).status_code == 409
            update = {**clean, "text": "Different window"}
            assert (await client.put("spec-draft", json=update)).status_code == 200
            assert (await client.post("spec-items", json=note)).status_code == 409
            action = dict(action="build_spec", spec_text="Current", draft_version=2)
            for version in [2, 3]:
                assert (await client.post("actions", json={**action, "draft_version": version})).status_code == 409
            assert (await client.get("spec-items")).json() == [first]
            assert (await client.get("spec-draft")).json() == {**update, "version": 3}
            accepted = await client.post("actions", json={**action, "draft_version": 3, "spec_text": update["text"]})
            assert accepted.status_code == 200, accepted.text
    asyncio.run(run())


def test_retry_note_edit_preserves_both_the_main_brief_and_another_unsent_note():
    async def run():
        async with async_session_factory() as session:
            session.add(User(id=20))
            await session.flush()
            session.add(Project(id=1, name="Test", owner_id=20))
            await session.commit()
        owner = {"Authorization": f"Bearer {auth._access_token(20)}"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://loomis/api/projects/1/", headers=owner) as client:
            note = (await client.post("spec-items", json=dict(text="Original"))).json()
            edit = {"id": note["id"], "content": "Edited"}
            draft = dict(version=0, text="Keep main", note="Keep other note", edit=edit)
            assert (await client.put("spec-draft", json=draft)).status_code == 200
            path = "spec-items/" + str(note["id"])
            payload = dict(draft_version=1, text=edit["content"])
            assert (await client.patch(path, json={**payload, "text": "Other window"})).status_code == 409
            for _ in range(2):
                result = await client.patch(path, json=payload)
                assert result.status_code == 200 and result.json()["content"] == "Edited"
            assert (await client.get("spec-draft")).json() == {**draft, "version": 2, "edit": None}
            assert len((await client.get("spec-items")).json()) == 1
    asyncio.run(run())


def test_stale_window_cannot_replace_or_delete_a_note_being_edited():
    async def run():
        async with async_session_factory() as session:
            session.add(User(id=20))
            await session.flush()
            session.add(Project(id=1, name="Test", owner_id=20))
            await session.commit()
        owner = {"Authorization": f"Bearer {auth._access_token(20)}"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://loomis/api/projects/1/", headers=owner) as client:
            note = (await client.post("spec-items", json=dict(text="Original"))).json()
            other = (await client.post("spec-items", json=dict(text="Unrelated"))).json()
            path = "spec-items/" + str(note["id"])
            edit = {"id": note["id"], "content": "My edits"}
            draft = dict(version=0, text="Main", note="Another note", edit=edit)
            assert (await client.put("spec-draft", json=draft)).is_success
            assert (await client.delete("spec-items/" + str(other["id"]))).status_code == 204
            assert (await client.delete(path)).status_code == 409
            assert (await client.patch(path, json={"text": "Stale edit"})).status_code == 409
            assert (await client.get("spec-items")).json() == [note]
            assert (await client.get("spec-draft")).json() == {**draft, "version": 1}
            assert (await client.put("spec-draft", json={**draft, "version": 1, "edit": None})).is_success
            assert (await client.delete(path)).status_code == 204
    asyncio.run(run())

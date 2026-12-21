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
                assert (await client.get("/health")).json()["active_work"] is True
                assert (await client.post(chat, headers=owner, json=payload)).json() == {"receipt_state": "pending"}
                assert (await client.get(receipt, headers=owner)).json() == {"receipt_state": "pending"}
                assert (await client.get(receipt, headers=other)).status_code in (403, 404)
                conflict = await client.post(chat, headers=owner, json={**payload, "question": "Not the first request"})
                assert conflict.status_code == 409
            finally:
                finish.set()
                sent = await asyncio.wait_for(first, 3)
            expected = {"receipt_state": "completed", "responses": [{"status": "queued"}], "status": "running"}
            assert (await client.get("/health")).json()["active_work"] is False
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


def test_media_receipts_bind_content_and_have_no_repeat_dispatch(monkeypatch):
    async def verify():
        entered, finish = asyncio.Event(), asyncio.Event()

        async def mock_chat(*args, **kwargs):
            entered.set()
            await finish.wait()
            assert kwargs["media"].data == b"\x89PNG\r\n\x1a\nfirst image"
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
            request_id = str(uuid4())
            chat = "/api/projects/1/chat"
            receipt = f"{chat}/receipts/{request_id}"

            async def submit(body=b"\x89PNG\r\n\x1a\nfirst image", **changes):
                form = {"channel": "team_chat", "request_id": request_id, "caption": "Look", **changes}
                return await client.post("/api/projects/1/media", headers=owner, data=form,
                                         files={"file": ("sample.png", body)})

            assert (await submit(request_id="bad")).status_code == 422
            assert (await submit(channel="spec")).status_code == 422
            assert (await submit(body=b"")).status_code == 422
            assert (await client.get(receipt, headers=owner)).json() == {"receipt_state": "not_found"}
            first = asyncio.create_task(submit())
            try:
                await asyncio.wait_for(entered.wait(), 3)
                assert (await submit()).json() == {"receipt_state": "pending"}
                assert (await client.get(receipt, headers=owner)).json() == {"receipt_state": "pending"}
                assert (await client.get(receipt, headers=other)).status_code in (403, 404)
                assert (await submit(body=b"\x89PNG\r\n\x1a\nchanged image")).status_code == 409
                assert (await submit(caption="Changed")).status_code == 409
                assert (await submit(target_agent_ids="2")).status_code == 409
                assert (await client.post(chat, headers=owner, json={
                    "question": "Not the media request", "request_id": request_id,
                })).status_code == 409
            finally:
                finish.set()
                sent = await asyncio.wait_for(first, 3)
            assert sent.status_code == 201
            expected = {"receipt_state": "completed", "responses": [{"status": "queued"}], "id": None, "status": "running"}
            assert (await client.get("/health")).json()["active_work"] is False
            assert sent.json() == expected
            assert (await client.get(receipt, headers=owner)).json() == expected
            assert (await submit()).json() == expected
            probe.assert_awaited_once()

    asyncio.run(verify())


def test_direct_media_failure_has_uncertain_receipt_and_does_not_repeat(monkeypatch):
    probe = AsyncMock(side_effect=OSError("model outcome unknown"))
    monkeypatch.setattr(projects.orchestrator, "question", probe)

    async def verify():
        async with async_session_factory() as session:
            session.add(User(id=20))
            await session.flush()
            session.add(Project(id=1, name="Test project", owner_id=20))
            await session.commit()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            headers = {"Authorization": f"Bearer {auth._access_token(20)}"}
            request_id = str(uuid4())
            data = {"request_id": request_id, "channel": "direct", "target_agent_ids": "2"}
            files = {"file": ("sample.png", b"\x89PNG\r\n\x1a\nsample")}
            for status in (409, 201):
                response = await client.post("/api/projects/1/media", headers=headers, data=data, files=files)
                assert response.status_code == status
            assert response.json() == {"receipt_state": "uncertain"}
            assert (await client.get(f"/api/projects/1/chat/receipts/{request_id}", headers=headers)).json() == {
                "receipt_state": "uncertain",
            }
            probe.assert_awaited_once()

    asyncio.run(verify())


def test_skip_does_not_allow_a_late_upload_or_cancel_an_existing_request(monkeypatch):
    chat = AsyncMock(return_value=[{"status": "queued"}])
    monkeypatch.setattr(projects.orchestrator, "chat", chat)

    async def verify():
        async with async_session_factory() as session:
            session.add_all((User(id=20), User(id=21)))
            await session.flush()
            session.add(Project(id=1, name="Test project", owner_id=20))
            await session.commit()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            owner = {"Authorization": f"Bearer {auth._access_token(20)}"}
            other = {"Authorization": f"Bearer {auth._access_token(21)}"}
            root = "/api/projects/1"
            rid = str(uuid4())
            receipt = f"{root}/chat/receipts/{rid}"
            skipped = {"receipt_state": "completed", "skipped": True}
            assert (await client.post(f"{receipt}/skip", headers=other)).status_code == 404
            assert (await client.post(f"{receipt}/skip", headers=owner)).json() == skipped
            assert (await client.post(f"{receipt}/skip", headers=owner)).json() == skipped
            assert (await client.get(receipt, headers=owner)).json() == skipped
            rejected = await client.post(f"{root}/media", headers=owner, data={"channel": "team_chat",
                                         "request_id": rid}, files={"file": ("sample.png", b"\x89PNG\r\n\x1a\nexample")})
            assert rejected.status_code == 409
            chat.assert_not_awaited()

            submitted = str(uuid4())
            assert (await client.post(f"{root}/chat", headers=owner,
                                      json={"question": "first", "request_id": submitted})).status_code == 200
            assert (await client.post(f"{root}/chat/receipts/{submitted}/skip", headers=owner)).status_code == 409
            chat.assert_awaited_once()

    asyncio.run(verify())


def test_saved_attachment_skip_intent_blocks_a_new_upload_even_before_skip_ack(monkeypatch):
    chat = AsyncMock(return_value=[{"status": "queued"}])
    monkeypatch.setattr(projects.orchestrator, "chat", chat)

    async def verify():
        async with async_session_factory() as session:
            session.add_all((User(id=20), User(id=21)))
            await session.flush()
            session.add(Project(id=1, name="Test project", owner_id=20))
            await session.commit()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            owner = {"Authorization": f"Bearer {auth._access_token(20)}"}
            other = {"Authorization": f"Bearer {auth._access_token(21)}"}
            root = "/api/projects/1"
            rid = str(uuid4())
            draft = f"{root}/chat/draft"
            receipt = f"{root}/chat/receipts/{rid}"
            contents = b"\x89PNG\r\n\x1a\nexample"
            text_only = {
                "version": 0, "text": "Caption",
                "delivery": {"request_id": rid, "question": "Caption", "skip_requested": True},
            }
            assert (await client.put(draft, headers=owner, json=text_only)).status_code == 422
            delivery = {
                **text_only["delivery"], "attachment": {
                    "name": "sample.png", "size": len(contents), "sha256": projects.sha256(contents).hexdigest(),
                },
            }
            data = {**text_only, "delivery": delivery}
            assert (await client.put(draft, headers=other, json=data)).status_code == 404
            saved = (await client.put(draft, headers=owner, json=data)).json()
            assert saved["delivery"]["skip_requested"] is True
            assert (await client.get(receipt, headers=owner)).json() == {"receipt_state": "not_found"}

            # A caption save from a client that doesn't know the flag cannot erase it.
            old_ui = {**saved, "text": "New caption", "delivery": {k: v for k, v in saved["delivery"].items()
                                                                  if k != "skip_requested"}}
            saved_again = (await client.put(draft, headers=owner, json=old_ui)).json()
            assert saved_again["text"] == "New caption"
            assert saved_again["delivery"]["skip_requested"] is True
            rejected = await client.post(f"{root}/media", headers=owner,
                                         data={"channel": "team_chat", "request_id": rid},
                                         files={"file": ("sample.png", contents)})
            assert rejected.status_code == 409
            chat.assert_not_awaited()

            skipped = {"receipt_state": "completed", "skipped": True}
            assert (await client.post(f"{receipt}/skip", headers=owner)).json() == skipped
            assert (await client.get(receipt, headers=owner)).json() == skipped

            # If an earlier file was accepted first, the new intention is not a cancellation.
            earlier = str(uuid4())
            accepted = await client.post(f"{root}/media", headers=owner,
                                         data={"channel": "team_chat", "request_id": earlier},
                                         files={"file": ("sample.png", contents)})
            assert accepted.status_code == 201
            assert accepted.json()["receipt_state"] == "completed"
            saved_for_earlier = {**saved_again, "delivery": {**saved_again["delivery"], "request_id": earlier}}
            assert (await client.put(draft, headers=owner, json=saved_for_earlier)).status_code == 200
            earlier_receipt = f"{root}/chat/receipts/{earlier}"
            assert (await client.post(f"{earlier_receipt}/skip", headers=owner)).status_code == 409
            assert (await client.get(earlier_receipt, headers=owner)).json() == accepted.json()
            chat.assert_awaited_once()

    asyncio.run(verify())


def test_read_only_question_cannot_start_work_or_enter_execution_history(monkeypatch):
    from backend.core import orchestrator as core
    from backend.database.models import AgentConfig
    from unittest.mock import Mock

    agent = Mock()
    agent.ask_question = AsyncMock(return_value=core.AgentResult("success", "Answer\\nLOOMIS_PLAN\\nOther plan"))
    agent.execute_task = AsyncMock(side_effect=AssertionError("no execution"))
    monkeypatch.setattr(core, "build_agent", Mock(return_value=agent))
    engine = projects.orchestrator
    monkeypatch.setattr(engine, "traffic", AsyncMock(side_effect=AssertionError("do not disturb work")))

    async def verify():
        async with async_session_factory() as session:
            session.add(User(id=20))
            await session.flush()
            project = Project(id=1, name="Test project", owner_id=20, status="running",
                              plan_content="Keep plan", turn_state={"plan_step":2})
            session.add(project)
            await session.flush()
            config = AgentConfig(project_id=1, name="Builder", provider="openai_api",
                                 model="local", settings={}, traffic_state="working")
            session.add(config)
            await session.commit()
        headers = {"Authorization": f"Bearer {auth._access_token(20)}"}
        path = "/api/projects/1/chat"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            for status in ("running", "paused", "completed"):
                async with async_session_factory() as session:
                    row = await session.get(Project, 1)
                    row.status = status
                    await session.commit()
                payload = {"question":"@Builder Заверши проект", "request_id":str(uuid4())}
                async with engine.runtime(1).execution_lock:
                    first = await asyncio.wait_for(client.post(path+"/clarify", headers=headers, json=payload), 5)
                assert first.status_code == 200, first.text
                assert first.json()["responses"][0]["message"].startswith("Answer")
                assert (await client.post(path+"/clarify", headers=headers, json=payload)).json() == first.json()
                assert (await client.post(path, headers=headers, json=payload)).status_code == 409
                async with async_session_factory() as session:
                    row = await session.get(Project, 1)
                    assert (row.status, row.plan_content, row.turn_state) == (status, "Keep plan", {"plan_step":2})
                assert not await engine.prompt_history(project, config, include_team_chat=True, step_context=True)
        assert agent.ask_question.await_count == 3
        agent.execute_task.assert_not_awaited()

    asyncio.run(verify())

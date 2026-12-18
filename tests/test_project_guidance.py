"""Guidance is durable, scoped to the run, and never starts another request."""
import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx

from backend.api import auth, projects
from backend.core import guidance
from backend.core.orchestrator import Orchestrator, Runtime
from backend.database.db import async_session_factory
from backend.database.models import Project, User
from backend.main import app


def test_guidance_api_retry_and_scope(monkeypatch):
    chat = AsyncMock(side_effect=AssertionError("guidance must not call chat"))
    monkeypatch.setattr(projects.orchestrator, "chat", chat)

    async def run():
        scope, other_scope = str(uuid4()), str(uuid4())
        runtime = Runtime(guidance_scope=scope)
        async with async_session_factory() as session:
            session.add_all((User(id=20), User(id=21)))
            await session.flush()
            session.add(Project(id=1, name="Test", owner_id=20, status="running",
                                turn_state=runtime.snapshot()))
            await session.commit()
        path = "/api/projects/1/guidance"
        owner = {"Authorization": f"Bearer {auth._access_token(20)}"}
        other = {"Authorization": f"Bearer {auth._access_token(21)}"}
        payload = {"request_id": str(uuid4()), "scope": scope, "text": "Keep the first chapter intact"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            assert (await client.post(path, headers=other, json=payload)).status_code in (403, 404)
            assert (await client.get(path, headers=other)).status_code in (403, 404)
            assert (await client.post(path, headers=owner, json={**payload, "scope": other_scope})).status_code == 409
            assert (await client.post(path, headers=owner, json={**payload, "text": "   "})).status_code == 422
            accepted = (await client.post(path, headers=owner, json=payload)).json()
            assert accepted["state"] == "queued"
            assert (await client.post(path, headers=owner, json=payload)).json() == accepted
            assert (await client.post(path, headers=owner, json={**payload, "text": "Different"})).status_code == 409
            assert (await client.get(path, headers=owner)).json() == {"scope": scope, "items": [accepted]}
            restarted = Orchestrator()
            project, _ = await restarted.load(1)
            restored = restarted.runtime(1)
            restored.restore(project)
            assert restored.guidance_scope == scope
            ids, prompt = await guidance.for_step(1, restored.guidance_scope, 2)
            assert len(ids) == 1 and payload["text"] in prompt
            assert (await client.get(path, headers=owner)).json()["items"][0]["state"] == "queued"
            restored.plan_step = 2
            await restarted.save_turn(1, restored, guidance_ids=ids)
            delivered = (await client.get(path, headers=owner)).json()["items"][0]
            assert delivered["state"] == "delivered" and delivered["step"] == 3
            assert await guidance.for_step(1, scope, 3) == ([], "")
            assert (await guidance.prior_decisions(1, scope, 3)).count(payload["text"]) == 1
            assert not await guidance.prior_decisions(1, scope, 2)
            assert not await guidance.prior_decisions(1, other_scope, 3)
            assert payload["text"] in (await guidance.for_step(1, scope, 2))[1]
            late = {**payload, "request_id": str(uuid4()), "text": "Late note"}
            assert (await client.post(path, headers=owner, json=late)).json()["state"] == "queued"
            async with async_session_factory() as session:
                project = await session.get(Project, 1)
                project.turn_state = Runtime(guidance_scope=other_scope).snapshot()
                await session.commit()
            assert await guidance.for_step(1, other_scope, 0) == ([], "")
            assert (await client.post(path, headers=owner, json=late)).json()["state"] == "not_delivered"
            assert (await client.post(path, headers=owner,
                                      json={**late, "request_id": str(uuid4())})).status_code == 409
        chat.assert_not_awaited()

    asyncio.run(run())


def test_busy_step_keeps_earlier_constraints_and_last_choice():
    from backend.database.models import ProjectGuidance

    async def run():
        scope = str(uuid4())
        async with async_session_factory() as session:
            session.add(User(id=99))
            await session.flush()
            session.add(Project(id=11, owner_id=99, status="running", name="Brief"))
            await session.flush()
            notes = [("Miami", 0), ("Use simple code", 1), ("Mono", 1), ("Miami", None)]
            notes += [(f"note {index}", None) for index in range(8)]
            for text, step in notes:
                session.add(ProjectGuidance(project_id=11, request_id=str(uuid4()), scope=scope,
                                            text=text, delivered_step=step))
            await session.commit()
        ids, prompt = await guidance.for_step(11, scope, 1, include_prior=True)
        assert len(ids) == 8 and "note 7" not in prompt
        assert prompt.count("Miami") == 1
        assert prompt.index("Use simple code") < prompt.index("Mono") < prompt.index("Miami")
        assert not await guidance.prior_decisions(11, str(uuid4()), 2)
        assert "note 0" not in await guidance.prior_decisions(11, scope, 2)
    asyncio.run(run())

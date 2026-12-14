"""Embedded GameDev persists design and token usage exactly once."""
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from backend.api import auth, gamedev
from backend.database.db import async_session_factory
from backend.database.models import GameDesignReceipt, User, UserModelPreset
from backend.main import app
from worker.adapters.base import AgentResult, TokenUsage
from worker.adapters.provider_errors import ProviderOutcomeUnknown

SAMPLE = Path(__file__).resolve().parents[1] / "docs/examples/godot-parkour.json"


@pytest.mark.parametrize(("outcome", "engine"), [("ready", "godot4"), ("ready", "roblox-studio"),
                                               ("outcome_unknown", "godot4"), ("invalid_design", "godot4")])
def test_scoped_game_receipt(monkeypatch, outcome, engine):
    monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")

    async def verify():
        entered, release = asyncio.Event(), asyncio.Event()
        spec = json.loads(SAMPLE.read_text())
        for key in ("version", "game_id", "assets"):
            spec.pop(key, None)

        async def design(preset, brief):
            assert preset.id == 1
            assert brief.get("engine", "godot4") == engine
            assert brief["material_roles"] == ["background"]
            entered.set()
            await release.wait()
            if outcome == "outcome_unknown":
                raise ProviderOutcomeUnknown()
            answer = spec if outcome == "ready" else {"path": "untrusted"}
            return AgentResult("success", json.dumps(answer), tokens=35, usage=TokenUsage(35))

        probe = AsyncMock(side_effect=design)
        monkeypatch.setattr(gamedev, "model_result", probe)
        async with async_session_factory() as session:
            session.add_all((User(id=20, central_account_id=111), User(id=21, central_account_id=222),
                             User(id=22)))
            await session.flush()
            session.add_all((
                UserModelPreset(id=1, owner_id=20, name="A", adapter_type="openai",
                                config_json={"model": "fixture", "base_url": "https://api.example.invalid/v1"}),
                UserModelPreset(id=2, owner_id=20, name="Local", adapter_type="api",
                                config_json={"model": "local", "base_url": "http://127.0.0.1:11434"}),
            ))
            await session.commit()
        base = "/api/desktop/game-designs"
        def headers(owner):
            return {"Authorization": f"Bearer {auth._access_token(owner)}"}
        data = {"request_id": str(uuid4()), "preset_id": 1, "game_id": "sample", "request": "Test",
                "material_roles": ["background"], "engine": engine}
        url = f'{base}/{data["request_id"]}'
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            assert (await client.get(f"{base}/models", headers=headers(20))).json() == [{"id": 1, "name": "A"}]
            assert (await client.get(f"{base}/models", headers=headers(22))).status_code == 403
            assert (await client.post(base, headers=headers(21), json=data)).status_code == 422
            receipt = (await client.post(base, headers=headers(20), json=data)).json()
            assert receipt["state"] == "running"
            await asyncio.wait_for(entered.wait(), 2)
            task = gamedev.active[(20, data["request_id"])]
            try:
                assert (await client.get(url, headers=headers(21))).status_code == 404
                assert (await client.post(base, headers=headers(20), json=data)).json() == receipt
                assert (await client.post(base, headers=headers(20), json={**data, "request": "different"})).status_code == 409
            finally:
                release.set()
                await asyncio.wait_for(task, 2)
            final = (await client.get(url, headers=headers(20))).json()
            assert final["state"] == outcome and final["engine"] == engine
            assert final["known_tokens"] == (0 if outcome == "outcome_unknown" else 35)
            assert final["usage_unknown"] == (outcome == "outcome_unknown")
            if outcome == "ready":
                assert final["design"]["assets"] == {"background": "background.png"}
            else:
                assert final["design"] is None
            assert (await client.post(base, headers=headers(20), json=data)).json() == final
            async with async_session_factory() as session:
                assert (await session.get(UserModelPreset, 1)).total_tokens_used == final["known_tokens"]
                saved = await session.get(GameDesignReceipt, (20, data["request_id"]))
                assert saved.brief["request"] == "Test"
            probe.assert_awaited_once()

    asyncio.run(verify())


def test_interrupted_backend_does_not_repeat_existing_claim(monkeypatch):
    monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")
    probe = AsyncMock(side_effect=AssertionError("Must not send an existing request"))
    monkeypatch.setattr(gamedev, "model_result", probe)

    async def verify():
        from hashlib import sha256
        request_id = str(uuid4())
        brief = {"request": "Test", "game_id": "sample", "material_roles": []}
        async with async_session_factory() as session:
            session.add(User(id=20, central_account_id=111))
            await session.flush()
            session.add(GameDesignReceipt(
                owner_id=20, request_id=request_id, preset_id=1,
                fingerprint=sha256(gamedev.canonical([1, brief]).encode()).hexdigest(), brief=brief,
                known_tokens=9,
            ))
            await session.commit()
        base = "/api/desktop/game-designs"
        headers = {"Authorization": f"Bearer {auth._access_token(20)}"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            saved = (await client.get(f"{base}/{request_id}", headers=headers)).json()
            assert saved["state"] == "outcome_unknown"
            assert saved["usage_unknown"] and saved["known_tokens"] == 9
            assert (await client.post(base, headers=headers,
                                      json={"request_id": request_id, "preset_id": 1, **brief})).json() == saved
        probe.assert_not_awaited()

    asyncio.run(verify())

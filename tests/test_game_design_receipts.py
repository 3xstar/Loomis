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
                                               ("outcome_unknown", "godot4"), ("invalid_design", "godot4"),
                                               ("channel_unavailable", "roblox-studio")])
def test_scoped_game_receipt(monkeypatch, outcome, engine):
    monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")

    async def verify():
        entered, release = asyncio.Event(), asyncio.Event()
        spec = json.loads(SAMPLE.read_text(encoding="utf-8"))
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
            if outcome == "channel_unavailable":
                response = httpx.Response(503, request=httpx.Request("POST", "https://example.invalid"),
                                          text="No channel is available for model test in group default right now.")
                response.raise_for_status()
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
            assert (await client.get(f"{base}/models", headers=headers(20))).json() == [{"id": 1, "name": "A", "provider": "openai", "model": "fixture"}]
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
            assert final["known_tokens"] == (0 if outcome in {"outcome_unknown", "channel_unavailable"} else 35)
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


def test_model_connection_is_owned_and_does_not_dispatch_model(monkeypatch):
    monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")
    probe = AsyncMock(return_value={"state": "tls"})
    monkeypatch.setattr(gamedev, "provider_connection", probe)

    async def verify():
        async with async_session_factory() as session:
            session.add_all((User(id=20, central_account_id=111), User(id=21, central_account_id=222),
                             User(id=22)))
            await session.flush()
            session.add_all((
                UserModelPreset(id=1, owner_id=20, name="A", adapter_type="openai",
                                config_json={"model": "fixture", "base_url": "https://api.example.invalid/secret-path"}),
                UserModelPreset(id=2, owner_id=20, name="Local", adapter_type="api",
                                config_json={"model": "local", "base_url": "http://127.0.0.1:11434"}),
            ))
            await session.commit()
        base = "/api/desktop/game-designs/models"
        def headers(owner):
            return {"Authorization": f"Bearer {auth._access_token(owner)}"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            response = await client.get(f"{base}/1/connection", headers=headers(20))
            assert response.headers["Cache-Control"] == "no-store"
            assert response.json() == {"state": "tls"}
            assert (await client.get(f"{base}/1/connection", headers=headers(21))).status_code == 404
            assert (await client.get(f"{base}/1/connection", headers=headers(22))).status_code == 403
            assert (await client.get(f"{base}/2/connection", headers=headers(20))).status_code == 404
        assert probe.await_args.args[0].id == 1
        probe.assert_awaited_once()

    asyncio.run(verify())


@pytest.mark.parametrize(("http_status", "state"), [
    (200, "responded"), (403, "responded"), (307, "redirect"),
    (407, "proxy"), (429, "limited"), (451, "restricted"), (503, "service_error"),
])
def test_probe_checks_only_the_saved_https_origin(monkeypatch, http_status, state):
    from types import SimpleNamespace
    client_type = httpx.AsyncClient
    requests = []

    async def route(request):
        requests.append(request)
        return httpx.Response(http_status, headers={"Location": "https://not-called.example.invalid/"})

    def client(**kwargs):
        return client_type(transport=httpx.MockTransport(route), **kwargs)

    monkeypatch.setattr(gamedev.httpx, "AsyncClient", client)
    preset = SimpleNamespace(adapter_type="openai", config_json={
        "base_url": "https://provider.test/v1/private-route", "api_key": "must-not-send",
    })
    result = asyncio.run(gamedev.provider_connection(preset))
    assert result == {"state": state, "http_status": http_status}
    [sent] = requests
    assert sent.method == "HEAD"
    assert str(sent.url) == "https://provider.test/"
    assert "authorization" not in sent.headers and not sent.content


@pytest.mark.parametrize("interrupt", [False, True])
def test_game_team_accounts_each_stage_and_never_replays_claim(monkeypatch, interrupt):
    monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")
    calls = []

    async def verify():
        entered, release = asyncio.Event(), asyncio.Event()
        spec = json.loads(SAMPLE.read_text(encoding="utf-8"))
        for key in ("version", "game_id", "assets"):
            spec.pop(key, None)

        async def advice(preset, brief):
            calls.append(preset.id)
            assert brief.get("team_advice") is None
            if preset.id == 3:
                entered.set()
                await release.wait()
                if interrupt:
                    raise ProviderOutcomeUnknown()
            return AgentResult("success", f"idea {preset.id}", tokens=10 * preset.id, usage=TokenUsage(10 * preset.id))

        async def lead(preset, brief):
            calls.append(preset.id)
            assert brief["team_advice"] == ["idea 2", "idea 3"]
            return AgentResult("success", json.dumps(spec), tokens=35, usage=TokenUsage(35))

        monkeypatch.setattr(gamedev, "review_result", advice)
        monkeypatch.setattr(gamedev, "model_result", lead)
        async with async_session_factory() as session:
            session.add_all((User(id=20, central_account_id=111), User(id=21, central_account_id=222)))
            await session.flush()
            session.add_all([
                UserModelPreset(id=n, owner_id=20 if n <= 3 else 21, name=f"Model {n}", adapter_type="openai",
                    config_json={"model": f"fixture-{n}", "base_url": "https://api.example.invalid/v1"})
                for n in range(1, 5)
            ])
            await session.commit()
        base = "/api/desktop/game-designs"
        headers = {"Authorization": f"Bearer {auth._access_token(20)}"}
        data = {"request_id": str(uuid4()), "preset_id": 1, "reviewer_ids": [2, 3], "game_id": "sample", "request": "Test"}
        url = f'{base}/{data["request_id"]}'
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            for ids in ([4], [1], [2, 2], [True]):
                bad = await client.post(base, headers=headers, json={**data, "reviewer_ids": ids})
                assert bad.status_code == 422
            receipt = (await client.post(base, headers=headers, json=data)).json()
            assert receipt["state"] == "running" and receipt["team_size"] == 3
            await asyncio.wait_for(entered.wait(), 2)
            task = gamedev.active[(20, data["request_id"])]
            try:
                progress = (await client.get(url, headers=headers)).json()
                assert progress["known_tokens"] == 20 and progress["team_completed"] == 1
                assert "idea 2" not in json.dumps(progress)
                assert (await client.post(base, headers=headers, json=data)).json() == progress
                assert (await client.post(base, headers=headers, json={**data, "reviewer_ids": [3, 2]})).status_code == 409
            finally:
                release.set()
                await asyncio.wait_for(task, 2)
            final = (await client.get(url, headers=headers)).json()
            assert final["state"] == ("outcome_unknown" if interrupt else "ready")
            assert final["usage_unknown"] is interrupt
            assert final["known_tokens"] == (20 if interrupt else 85)
            assert (await client.post(base, headers=headers, json=data)).json() == final
        assert calls == ([2, 3] if interrupt else [2, 3, 1])
        async with async_session_factory() as session:
            counts = [(await session.get(UserModelPreset, n)).total_tokens_used for n in range(1, 5)]
            assert counts == ([0, 20, 0, 0] if interrupt else [35, 20, 30, 0])

    asyncio.run(verify())

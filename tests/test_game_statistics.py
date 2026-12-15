"""Embedded desktop game stats are read-only and use confirmed request accounting."""
import asyncio
import json
from uuid import uuid4

import httpx
import pytest

from backend.api import auth, gamedev
from backend.database.db import async_session_factory
from backend.database.models import GameDesignReceipt, User, UserModelPreset
from backend.main import app
from worker.adapters.base import AgentResult, TokenUsage
from worker.adapters.provider_errors import ProviderOutcomeUnknown

from test_desktop_game_dev_bridge import design, desktop, model_reply  # noqa: F401


BASE = "/api/desktop/game-designs"


def headers(owner):
    return {"Authorization": f"Bearer {auth._access_token(owner)}"}


@pytest.mark.parametrize("interrupt", [False, True])
def test_statistics_record_each_completed_call_in_the_original_receipt(monkeypatch, interrupt):
    monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")
    clock = iter((0.0, 1.5, 2.0, 5.5, 12.0, 18.0, 19.0))
    monkeypatch.setattr(gamedev, "perf_counter", lambda: next(clock))
    calls = []

    async def advice(preset, brief):
        assert preset.id == 2
        calls.append(preset.id)
        return AgentResult("success", "One idea", tokens=20, usage=TokenUsage(20))

    async def lead(preset, brief):
        assert preset.id == 1
        calls.append(preset.id)
        if interrupt:
            raise ProviderOutcomeUnknown()
        return AgentResult("success", json.dumps(design("Game")), tokens=35, usage=TokenUsage(35))

    monkeypatch.setattr(gamedev, "review_result", advice)
    monkeypatch.setattr(gamedev, "model_result", lead)

    async def verify():
        async with async_session_factory() as session:
            session.add_all((User(id=20, central_account_id=111), User(id=21, central_account_id=222),
                             User(id=22)))
            await session.flush()
            session.add_all([
                UserModelPreset(id=n, owner_id=20, name=f"Model {n}", adapter_type="openai",
                    config_json={"model": f"fixture-{n}", "base_url": "https://api.example.invalid/v1"})
                for n in (1, 2)
            ])
            await session.commit()
        rid = str(uuid4())
        data = {"request_id": rid, "preset_id": 1, "reviewer_ids": [2], "game_id": "sample", "request": "Test"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            start = await client.post(BASE, headers=headers(20), json=data)
            assert start.status_code == 200
            assert start.json()["state"] == "running"
            task = gamedev.active.get((20, rid))
            if task:
                await asyncio.wait_for(task, 4)
            receipt = (await client.get(f"{BASE}/{rid}", headers=headers(20))).json()
            assert (await client.post(BASE, headers=headers(20), json=data)).json() == receipt
            stats = await client.get(f"{BASE}/stats/sample", headers=headers(20))
            assert stats.headers["Cache-Control"] == "no-store"
            payload = stats.json()
            assert payload["total_tokens"] == (20 if interrupt else 55)
            assert payload["duration_seconds"] == 5.0
            assert payload["usage_unknown"] is interrupt
            assert payload["duration_incomplete"] is interrupt
            assert payload["completed_steps"] == (1 if interrupt else 2)
            by_id = {agent["agent_id"]: agent for agent in payload["agents"]}
            assert by_id[1]["tokens"] == (None if interrupt else 35)
            assert by_id[1]["tokens_unknown"] is interrupt
            assert by_id[2]["tokens"] == 20
            assert by_id[2]["contribution_percent"] == (100.0 if interrupt else 50.0)
            assert (await client.get(f"{BASE}/stats/sample", headers=headers(21))).json()["agents"] == []
            assert (await client.get(f"{BASE}/stats/other", headers=headers(20))).json()["total_tokens"] == 0
            assert (await client.get(f"{BASE}/stats/sample", headers=headers(22))).status_code == 403
        assert calls == [2, 1]
        async with async_session_factory() as session:
            assert (await session.get(UserModelPreset, 1)).total_tokens_used == (0 if interrupt else 35)
            assert (await session.get(UserModelPreset, 2)).total_tokens_used == 20

    asyncio.run(verify())


def test_legacy_statistics_do_not_split_unknown_team_cost_or_guess_elapsed_time(monkeypatch):
    monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")

    async def verify():
        async with async_session_factory() as session:
            session.add(User(id=20, central_account_id=111))
            await session.flush()
            session.add(GameDesignReceipt(
                owner_id=20, request_id=str(uuid4()), preset_id=1, fingerprint="f" * 64,
                brief={"request": "Private brief", "game_id": "sample", "reviewer_ids": [2],
                    "_reviews": [{"preset_id": 2, "note": "Private note"}]},
                state="ready", known_tokens=88,
            ))
            await session.commit()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            stats = await client.get(f"{BASE}/stats/sample", headers=headers(20))
            assert "Private" not in stats.text
            assert stats.json()["total_tokens"] == 88
            assert stats.json()["usage_unknown"] is False
            assert stats.json()["duration_incomplete"]
            assert stats.json()["duration_seconds"] is None
            assert stats.json()["completed_steps"] == 2
            assert all(agent["tokens"] is None for agent in stats.json()["agents"])

    asyncio.run(verify())


def test_native_game_stats_include_local_builds_without_counting_a_restore(desktop, monkeypatch):
    api, _ = desktop
    calls = []

    def fixture(token, method, suffix, data=None):
        calls.append((token, method, suffix))
        if method == "POST":
            return model_reply(data, design("Game"))
        return {"total_tokens": 99, "duration_seconds": None, "agents": []}

    monkeypatch.setattr(api, "_game_design_request", fixture)
    assert api.game_dev_stats("../private")["code"] == "invalid_input"
    assert api.game_dev_stats("not-found")["code"] == "missing_revision"
    assert calls == []
    built = api.game_dev_generate({"game_id": "sample", "request": "Build", "preset_id": 17})
    assert built["state"] == "ready"
    assert api.game_dev_restore_save("sample", built["revision"]["revision_id"])["ok"]
    assert api.game_dev_stats("sample") == {"ok": True, "total_tokens": 99, "agents": [], "duration_seconds": None,
                                            "builds": 1, "builds_truncated": False}
    assert calls == [("fixture-account", "POST", ""), ("fixture-account", "GET", "stats/sample")]

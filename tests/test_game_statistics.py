"""Embedded desktop game stats are read-only and use confirmed request accounting."""
import asyncio
import json
from pathlib import Path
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
            assert payload["completed_steps"] == 0
            assert payload["attribution_incomplete"]
            by_id = {agent["agent_id"]: agent for agent in payload["agents"]}
            assert by_id[1]["tokens"] == (None if interrupt else 35)
            assert by_id[1]["tokens_unknown"] is interrupt
            assert by_id[2]["tokens"] == 20
            assert by_id[2]["contribution_percent"] is None
            before_publication = (await client.post(f"{BASE}/stats/sample", headers=headers(20),
                json={"builds": [], "incomplete": False})).json()
            assert before_publication["completed_steps"] == 0
            assert not before_publication["attribution_incomplete"]
            assert all(agent["contribution_percent"] == 0 for agent in before_publication["agents"])
            published = (await client.post(f"{BASE}/stats/sample", headers=headers(20),
                json={"builds": [{"request_id": rid, "engine": "godot4"}]})).json()
            assert published["total_tokens"] == (20 if interrupt else 55)
            assert published["completed_steps"] == (0 if interrupt else 1)
            assert published["attribution_incomplete"] is interrupt
            contribution = {agent["agent_id"]: agent["contribution_percent"] for agent in published["agents"]}
            assert contribution == ({1: None, 2: None} if interrupt else {1: 100.0, 2: 0.0})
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
            assert stats.json()["completed_steps"] == 0
            assert stats.json()["attribution_incomplete"]
            assert all(agent["tokens"] is None for agent in stats.json()["agents"])

    asyncio.run(verify())


def test_native_game_stats_include_local_builds_without_counting_a_restore(desktop, monkeypatch):
    api, _ = desktop
    calls = []

    def fixture(token, method, suffix, data=None):
        calls.append((token, method, suffix, data))
        if not suffix:
            return model_reply(data, design("Game"))
        return {"total_tokens": 99, "duration_seconds": None, "agents": []}

    monkeypatch.setattr(api, "_game_design_request", fixture)
    assert api.game_dev_stats("../private")["code"] == "invalid_input"
    assert api.game_dev_stats("not-found")["code"] == "missing_revision"
    assert calls == []
    built = api.game_dev_generate({"game_id": "sample", "request": "Build", "preset_id": 17})
    assert built["state"] == "ready"
    first = built["revision"]
    next_build = api.game_dev_generate({"game_id": "sample", "request": "Revise", "preset_id": 17,
                                       "prior_revision": first["revision_id"]})
    second = next_build["revision"]
    empty_metrics = {"ok": True, "total_tokens": 99, "agents": [], "duration_seconds": None,
                     "builds": 2, "builds_truncated": False}
    assert api.game_dev_stats("sample") == empty_metrics
    assert api.game_dev_restore_save("sample", first["revision_id"])["ok"]
    assert api.game_dev_stats("sample") == empty_metrics
    payloads = [data for _, method, suffix, data in calls if method == "POST" and suffix == "stats/sample"]
    assert payloads[0] == payloads[1]
    assert payloads[0]["incomplete"] is False
    assert {item["request_id"] for item in payloads[0]["builds"]} == {first["request_id"], second["request_id"]}

    with monkeypatch.context() as limited:
        limited.setattr("desktop.game_dev._MAX_RECENT", 1)
        assert api.game_dev_stats("sample")["builds_truncated"]
        assert calls[-1][-1] == {"builds": [{"request_id": second["request_id"], "engine": "godot4"}],
                                "incomplete": True}

    # A legacy build stays in the catalogue but cannot be attributed by guesswork.
    manifest = Path(first["project_path"]).with_name("loomis-build.json")
    metadata = json.loads(manifest.read_text())
    metadata.pop("request_id")
    manifest.write_text(json.dumps(metadata))
    assert api.game_dev_stats("sample")["builds"] == 2
    assert calls[-1][-1] == {"builds": [{"request_id": second["request_id"], "engine": "godot4"}],
                            "incomplete": True}


def test_only_unique_matching_ready_receipts_count_as_published_steps(monkeypatch):
    monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")

    async def verify():
        async with async_session_factory() as session:
            session.add_all((User(id=20, central_account_id=111), User(id=21, central_account_id=222)))
            await session.flush()
            receipts = [
                (20, "sample", 1, "ready"), (20, "sample", 2, "ready"), (20, "sample", 2, "ready"),
                (20, "sample", 3, "unsupported"), (20, "sample", 3, "rejected"),
                (20, "sample", 3, "running"), (21, "sample", 1, "ready"), (20, "other", 1, "ready"),
                (20, "sample", 3, "ready"),  # Ready backend design without local publication.
            ]
            ids = [str(uuid4()) for _ in receipts]
            session.add_all([
                GameDesignReceipt(owner_id=owner, request_id=rid, preset_id=model, fingerprint="f" * 64,
                    brief={"request": "Test", "game_id": game, "reviewer_ids": [11],
                           "_reviews": [{"preset_id": 11, "note": "Potential changes"}]},
                    state=state, known_tokens=20)
                for rid, (owner, game, model, state) in zip(ids, receipts, strict=True)
            ])
            await session.commit()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            url = f"{BASE}/stats/sample"
            proof = [{"request_id": ids[i], "engine": "godot4"} for i in (0, 1, 2, 0)]
            async def get_stats(builds, incomplete=False):
                result = await client.post(url, headers=headers(20), json={"builds": builds, "incomplete": incomplete})
                assert result.status_code == 200 and result.headers["Cache-Control"] == "no-store"
                return result.json()

            complete = await get_stats(proof)
            assert complete["completed_steps"] == 3
            assert complete["total_tokens"] == 140
            assert not complete["attribution_incomplete"]
            agents = {agent["agent_id"]: agent for agent in complete["agents"]}
            assert {id: (agent["completed_tasks"], agent["contribution_percent"]) for id, agent in agents.items()} == {
                1: (1, 33.33), 2: (2, 66.67), 3: (0, 0.0), 11: (0, 0.0),
            }

            # Incomplete local history, a wrong engine, and receipts for
            # unsuccessful jobs, other games or users cannot fill missing work.
            incomplete_inputs = [(proof, True),
                (proof + [{"request_id": ids[0], "engine": "roblox-studio"}], False)]
            incomplete_inputs += [(proof + [{"request_id": ids[i], "engine": "godot4"}], False)
                                  for i in (3, 4, 5, 6, 7)]
            for builds, flag in incomplete_inputs:
                partial = await get_stats(builds, flag)
                assert partial["attribution_incomplete"]
                assert all(agent["contribution_percent"] is None for agent in partial["agents"])
            assert (await client.post(url, headers=headers(20), json={"builds": proof * 26})).status_code == 422

    asyncio.run(verify())

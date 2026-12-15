"""Per-agent progress uses the real request receipt, not synthetic UI timers."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
from threading import Event
from uuid import uuid4

import httpx
import pytest

from backend.api import auth
from backend.api import gamedev
from backend.database.db import async_session_factory
from backend.database.models import GameDesignReceipt, User, UserModelPreset
from backend.main import app
from desktop import game_dev
from test_desktop_game_dev_bridge import design, desktop, model_reply  # noqa: F401
from worker.adapters.base import AgentResult, TokenUsage
from worker.adapters.provider_errors import ProviderOutcomeUnknown


BASE = "/api/desktop/game-designs"


def headers(owner):
    return {"Authorization": f"Bearer {auth._access_token(owner)}"}


def states(body):
    return {entry["id"]: entry["status"] for entry in body["agents"]}


@pytest.mark.parametrize("fail", [False, True])
def test_agent_progress_tracks_real_dispatch_and_terminal_response(monkeypatch, fail):
    monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")

    async def verify():
        started, allow = {n: asyncio.Event() for n in (1, 2, 3)}, {n: asyncio.Event() for n in (1, 2, 3)}
        order = []

        async def answer(preset, brief):
            order.append(preset.id)
            started[preset.id].set()
            await allow[preset.id].wait()
            if fail and preset.id == 3:
                raise ProviderOutcomeUnknown("secret provider content")
            response = json.dumps(design("Game design")) if preset.id == 1 else "Secret model advice"
            return AgentResult("success", response, tokens=11, usage=TokenUsage(11))

        monkeypatch.setattr(gamedev, "review_result", answer)
        monkeypatch.setattr(gamedev, "model_result", answer)
        async with async_session_factory() as session:
            session.add_all((User(id=20, central_account_id=111), User(id=21, central_account_id=222),
                             User(id=22)))
            await session.flush()
            session.add_all([
                UserModelPreset(id=n, owner_id=20, name=f"Model {n}", adapter_type="openai",
                    config_json={"model": f"fixture-{n}", "base_url": "https://api.example.invalid/v1"})
                for n in (1, 2, 3)
            ])
            await session.commit()
        rid = str(uuid4())
        options = {"game_id": "sample", "request_id": rid, "preset_id": 1, "reviewer_ids": [2, 3],
                   "request": "Private instructions"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            url = f"{BASE}/progress/sample"
            empty = {"request_id": None, "state": None, "agents": []}
            assert (await client.get(url, headers=headers(20))).json() == empty
            assert (await client.post(BASE, headers=headers(20), json=options)).status_code == 200
            task = gamedev.active[(20, rid)]
            try:
                await asyncio.wait_for(started[2].wait(), 2)
                poll = await client.get(url, headers=headers(20))
                first = poll.json()
                assert poll.headers["Cache-Control"] == "no-store"
                assert first["request_id"] == rid
                assert (await client.get(url, headers=headers(21))).json() == empty
                assert (await client.get(f"{BASE}/progress/other?request_id={rid}", headers=headers(20))).json() == {
                    **empty, "request_id": rid,
                }
                assert (await client.get(url, headers=headers(22))).status_code == 403
                assert states(first) == {1: "waiting", 2: "working", 3: "waiting"}
                assert (await client.get(f"{url}?request_id={rid}", headers=headers(20))).json() == first
                for item in first["agents"]:
                    assert datetime.fromisoformat(item["last_action_at"]).utcoffset().total_seconds() == 0
                    assert item["last_error"] is None
                allow[2].set()
                await asyncio.wait_for(started[3].wait(), 2)
                second = (await client.get(url, headers=headers(20))).json()
                assert states(second) == {1: "waiting", 2: "completed", 3: "working"}
                assert next(item["last_action_at"] for item in second["agents"] if item["id"] == 2) >= (
                    next(item["last_action_at"] for item in first["agents"] if item["id"] == 2))
                allow[3].set()
                if not fail:
                    await asyncio.wait_for(started[1].wait(), 2)
                    assert states((await client.get(url, headers=headers(20))).json()) == {
                        1: "working", 2: "completed", 3: "completed",
                    }
            finally:
                for event in allow.values():
                    event.set()
                await asyncio.wait_for(task, 2)
            final = await client.get(url, headers=headers(20))
            saved = final.json()
            assert "Private" not in final.text and "Secret" not in final.text and "secret" not in final.text
            assert saved["state"] == ("outcome_unknown" if fail else "ready")
            assert states(saved) == ({1: "sleeping", 2: "completed", 3: "error"} if fail else {
                1: "completed", 2: "completed", 3: "completed",
            })
            if fail:
                failed = next(item for item in saved["agents"] if item["id"] == 3)
                assert failed["last_error"] and failed["last_action_at"]
            assert (await client.get(url, headers=headers(20))).json() == saved
        assert order == ([2, 3] if fail else [2, 3, 1])

    asyncio.run(verify())


def test_read_interrupted_or_legacy_progress_never_invents_a_failure_timestamp(monkeypatch):
    monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")

    async def verify():
        at = "2026-01-02T03:04:05+00:00"
        async with async_session_factory() as session:
            session.add(User(id=20, central_account_id=111))
            await session.flush()
            session.add_all([
                GameDesignReceipt(owner_id=20, request_id=str(uuid4()), preset_id=1,
                    fingerprint="a" * 64, state="running", brief={"game_id": "interrupted", "reviewer_ids": [2, 3],
                        "_runtime": {"1": gamedev.runtime_status("waiting", at=at),
                                     "2": gamedev.runtime_status("completed", at=at),
                                     "3": gamedev.runtime_status("working", at=at)}}),
                GameDesignReceipt(owner_id=20, request_id=str(uuid4()), preset_id=1,
                    fingerprint="b" * 64, state="ready", brief={"game_id": "legacy", "reviewer_ids": [2],
                        "_reviews": [{"preset_id": 2, "note": "Private prior advice"}]}),
            ])
            await session.commit()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            saved = (await client.get(f"{BASE}/progress/interrupted", headers=headers(20))).json()
            assert saved["state"] == "outcome_unknown"
            assert states(saved) == {1: "sleeping", 2: "completed", 3: "error"}
            assert saved["agents"][-1]["last_action_at"] == at
            old = (await client.get(f"{BASE}/progress/legacy", headers=headers(20))).json()
            assert states(old) == {1: "completed", 2: "completed"}
            assert all(item["last_action_at"] is None for item in old["agents"])

    asyncio.run(verify())


def test_native_progress_is_read_only_during_build_and_survives_retirement(desktop, monkeypatch):
    api, _ = desktop
    received, release = Event(), Event()
    requests = []
    job = {}

    def fixture(token, method, suffix, data=None):
        requests.append((method, suffix))
        if method == "POST":
            job.update(data)
            received.set()
            assert release.wait(5)
            return model_reply(data, design("Game"))
        if suffix.startswith("progress/"):
            return {"request_id": job["request_id"], "state": "running" if "?" in suffix else "ready",
                    "agents": [{"id": 17, "status": "working" if "?" in suffix else "completed",
                                "last_action_at": None, "last_error": None}]}
        pytest.fail("Progress must not read or retry model execution")

    monkeypatch.setattr(api, "_game_design_request", fixture)
    assert api.game_dev_progress("../other")["code"] == "invalid_input"
    assert api.game_dev_progress("another-game")["code"] == "missing_revision"
    assert requests == []
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(api.game_dev_generate, {"game_id": "sample", "request": "Build", "preset_id": 17})
        try:
            assert received.wait(5)
            assert states(api.game_dev_progress("sample")) == {17: "working"}
            def denied(*_args):
                raise game_dev.GameDevBridgeError("connection", "Simulated link loss")
            with monkeypatch.context() as offline:
                offline.setattr(api, "_game_design_request", denied)
                assert api.game_dev_progress("sample")["code"] == "connection"
        finally:
            release.set()
        assert future.result(timeout=5)["state"] == "ready"
    assert states(api.game_dev_progress("sample")) == {17: "completed"}
    assert requests == [("POST", ""), ("GET", "progress/sample?request_id=" + job["request_id"]),
                        ("GET", "progress/sample")]

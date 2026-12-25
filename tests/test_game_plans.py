"""Plan discussion has its own durable receipts, exact approval, and accounting."""

import asyncio
import json
from uuid import uuid4

import httpx
import pytest

from backend.api import auth, game_plans, gamedev
from backend.database.db import async_session_factory
from backend.database.models import GamePlanReceipt, User, UserModelPreset
from backend.main import app
from desktop import game_dev
from test_desktop_game_dev_bridge import design, desktop, model_reply, ready_editors  # noqa: F401
from worker.adapters.base import AgentResult, TokenUsage
from worker.adapters.provider_errors import ProviderOutcomeUnknown


BASE = "/api/desktop/game-designs"
IDEA = "Build a simple game with blue start and end platforms."
FIRST_TEXT = "1. Add three platforms.\n2. Test the checkpoint by falling.\n3. Verify that Play reaches the exit."
UPDATED_TEXT = "1. Add three blue platforms.\n2. Verify keyboard controls and the checkpoint.\n3. Test the finish."
ADVICE = "Keep the first jump short to teach the controls."


def headers(owner):
    return {"Authorization": f"Bearer {auth._access_token(owner)}"}


async def models():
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


@pytest.mark.parametrize("engine", ["godot4", "unity", "unreal"])
def test_plan_revision_and_exact_approval_reach_game_builder_once(monkeypatch, engine):
    monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")
    plan_calls = []
    design_calls = []

    async def verify():
        await models()
        entered, release = asyncio.Event(), asyncio.Event()

        async def discuss(preset, **context):
            plan_calls.append((preset.id, context))
            if len(plan_calls) == 1:
                entered.set()
                await release.wait()
            content = (ADVICE if context["role"] == "advisor" else
                       UPDATED_TEXT if context["feedback"] else FIRST_TEXT)
            return AgentResult("success", content, tokens=preset.id * 10, usage=TokenUsage(preset.id * 10))

        async def build(model, brief):
            design_calls.append(brief)
            layout = design("Game design")
            if engine != "godot4":
                layout = {"kind": "parkour", "design": layout}
            return AgentResult("success", json.dumps(layout), tokens=7, usage=TokenUsage(7))

        async def review(_model, _brief):
            return AgentResult("success", ADVICE, tokens=3, usage=TokenUsage(3))

        monkeypatch.setattr(game_plans, "plan_answer", discuss)
        monkeypatch.setattr(gamedev, "model_result", build)
        monkeypatch.setattr(gamedev, "review_result", review)
        url = f"{BASE}/plan/sample"
        initial_id, revised_id = str(uuid4()), str(uuid4())
        initial = {"request_id": initial_id, "brief": IDEA, "engine": engine, "model_ids": [1, 2]}
        if engine == "unity":
            initial["dimension"] = "3D"
        revision = {**initial, "request_id": revised_id, "parent_request_id": initial_id, "feedback": "Use blue platforms."}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            owner = headers(20)
            assert (await client.get(url, headers=owner)).json() == {"plan": None}
            assert (await client.post(url, headers=headers(21), json=initial)).status_code == 422
            started = await client.post(url, headers=owner, json=initial)
            assert started.json()["plan"]["state"] == "running"
            await asyncio.wait_for(entered.wait(), 2)
            task = game_plans.active[(20, initial_id)]
            try:
                assert (await client.get("/health")).json()["active_work"] is True
                assert (await client.post(url, headers=owner, json=initial)).json() == started.json()
                assert (await client.post(url, headers=owner, json=revision)).status_code == 409
                assert (await client.post(url, headers=owner, json={**initial, "brief": "Changed."})).status_code == 409
                assert (await client.get(url, headers=headers(21))).json() == {"plan": None}
                assert (await client.get(url, headers=headers(22))).status_code == 403
                progress = (await client.get(f"{BASE}/progress/sample", headers=owner)).json()
                assert {item["id"]: item["status"] for item in progress["agents"]} == {1: "waiting", 2: "working"}
                assert progress["request_id"] == initial_id
            finally:
                release.set()
                await asyncio.wait_for(task, 2)
            assert (await client.get("/health")).json()["active_work"] is False
            first = (await client.get(url, headers=owner)).json()["plan"]
            assert (first["revision"], first["state"], first["text"]) == (1, "ready", FIRST_TEXT)
            assert first["responses"] == [{"id": 2, "text": ADVICE}]
            assert first["known_tokens"] == 30
            old_ref = {"request_id": initial_id, "digest": first["digest"]}
            assert (await client.post(url + "/approve", headers=headers(21), json=old_ref)).status_code == 409
            revised = await client.post(url, headers=owner, json=revision)
            assert revised.status_code == 200 and revised.json()["plan"]["revision"] == 2
            task = game_plans.active.get((20, revised_id))
            if task:
                await asyncio.wait_for(task, 2)
            latest = (await client.get(url, headers=owner)).json()["plan"]
            assert latest["state"] == "ready" and latest["text"] == UPDATED_TEXT
            ref = {"request_id": revised_id, "digest": latest["digest"]}
            assert (await client.post(url + "/approve", headers=owner, json=old_ref)).status_code == 409
            assert (await client.post(url + "/approve", headers=owner, json={**ref, "digest": "a" * 64})).status_code == 409
            data = {"request_id": str(uuid4()), "game_id": "sample", "preset_id": 1, "reviewer_ids": [2],
                    "request": IDEA, "approved_plan": ref}
            if engine == "unity":
                data["dimension"] = "3D"
                assert latest["dimension"] == "3D"
                assert all(context["dimension"] == "3D" for _, context in plan_calls)
            if engine != "godot4":
                data.update(engine=engine, universal=True)
            rejected = await client.post(BASE, headers=owner, json=data)
            assert rejected.status_code == 409 and rejected.json()["detail"]["code"] == "plan_required"
            assert (await client.post(BASE, headers=owner,
                                      json={k: v for k, v in data.items() if k != "approved_plan"})).status_code == 409
            approved = await client.post(url + "/approve", headers=owner, json=ref)
            assert approved.status_code == 200 and approved.json()["plan"]["state"] == "approved"
            assert (await client.post(url + "/approve", headers=owner, json=ref)).json() == approved.json()
            assert (await client.post(BASE, headers=owner, json={**data, "request": "Not the approved brief"})).status_code == 409
            assert (await client.post(BASE, headers=owner, json={**data, "reviewer_ids": []})).status_code == 409
            assert (await client.post(BASE, headers=owner, json={**data, "engine": "roblox-studio"})).status_code == 409
            assert (await client.post(BASE, headers=owner, json={**data, "game_id": "other"})).status_code == 409
            assert (await client.post(BASE, headers=owner, json={**data, "dimension": "2D"})).status_code == 409
            assert (await client.post(BASE, headers=owner, json={**data, "dimension": "4D"})).status_code == 422
            posted = await client.post(BASE, headers=owner, json=data)
            assert posted.status_code == 200
            build_task = gamedev.active.get((20, data["request_id"]))
            if build_task:
                await asyncio.wait_for(build_task, 2)
            assert design_calls[0].get("dimension") == data.get("dimension")
            assert design_calls[0]["approved_plan"] == UPDATED_TEXT
            assert design_calls[0]["owner_feedback"] == ["Use blue platforms."]
            current = (await client.get(f"{BASE}/{data['request_id']}", headers=owner)).json()
            assert current["state"] == "ready" and current["engine"] == engine
            assert (await client.post(BASE, headers=owner, json=data)).json() == current
            latest_progress = (await client.get(f"{BASE}/progress/sample", headers=owner)).json()
            assert latest_progress["request_id"] == data["request_id"]
            assert all(item["status"] == "completed" for item in latest_progress["agents"])
            without_build = (await client.post(f"{BASE}/stats/sample", headers=owner, json={"builds": []})).json()
            assert (without_build["total_tokens"], without_build["completed_steps"]) == (70, 0)
            assert {a["agent_id"]: a["tokens"] for a in without_build["agents"]} == {1: 27, 2: 43}
            build_stats = (await client.post(f"{BASE}/stats/sample", headers=owner,
                            json={"builds": [{"request_id": data["request_id"], "engine": engine}]})).json()
            assert (build_stats["total_tokens"], build_stats["completed_steps"]) == (70, 1)
            assert {a["agent_id"]: a["contribution_percent"] for a in build_stats["agents"]} == {1: 100.0, 2: 0.0}
            assert plan_calls[-1][1]["previous_plan"] == FIRST_TEXT
            assert plan_calls[-1][1]["feedback"] == "Use blue platforms."
            assert plan_calls[-1][1]["advice"] == [{"id": 2, "text": ADVICE}]
            new_id = str(uuid4())
            assert (await client.post(url, headers=owner, json={**initial, "request_id": new_id})).status_code == 200
            new_task = game_plans.active.get((20, new_id))
            if new_task:
                await asyncio.wait_for(new_task, 2)
            # Snapshot revalidation cannot cause a previously claimed build to replay.
            assert (await client.post(BASE, headers=owner, json=data)).json() == current
            assert (await client.post(BASE, headers=owner, json={**data, "request_id": str(uuid4())})).status_code == 409
        assert [x[0] for x in plan_calls] == [2, 1, 2, 1, 2, 1]
        assert len(design_calls) == 1
        async with async_session_factory() as session:
            first_receipt = await session.get(GamePlanReceipt, (20, initial_id))
            assert first_receipt.text == FIRST_TEXT and first_receipt.digest == old_ref["digest"]
            assert (await session.get(UserModelPreset, 1)).total_tokens_used == 37
            assert (await session.get(UserModelPreset, 2)).total_tokens_used == 63

    asyncio.run(verify())


@pytest.mark.parametrize("outcome", ["outcome_unknown", "channel_unavailable"])
def test_plan_lost_provider_result_is_durable_and_not_retried(monkeypatch, outcome):
    monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")

    async def verify():
        await models()
        calls = []

        async def answer(preset, **_):
            calls.append(preset.id)
            if preset.id == 1:
                if outcome == "channel_unavailable":
                    response = httpx.Response(503, request=httpx.Request("POST", "https://example.invalid"),
                                              json={"error": {"message": "No channel is available for model "
                                                                         "secret in group default right now."}})
                    response.raise_for_status()
                raise ProviderOutcomeUnknown()
            return AgentResult("success", ADVICE, tokens=8, usage=TokenUsage(8))

        monkeypatch.setattr(game_plans, "plan_answer", answer)
        rid = str(uuid4())
        data = {"request_id": rid, "brief": IDEA, "engine": "godot4", "model_ids": [1, 2]}
        url = f"{BASE}/plan/sample"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            assert (await client.post(url, headers=headers(20), json=data)).status_code == 200
            task = game_plans.active.get((20, rid))
            if task:
                await asyncio.wait_for(task, 2)
            result = await client.get(url, headers=headers(20))
            saved = result.json()["plan"]
            assert saved["state"] == outcome and saved["usage_unknown"] == (outcome == "outcome_unknown")
            assert saved["known_tokens"] == 8 and saved["digest"] is None
            assert "secret" not in result.text
            progress = (await client.get(f"{BASE}/progress/sample", headers=headers(20))).json()
            assert {item["id"]: item["status"] for item in progress["agents"]} == {1: "error", 2: "completed"}
            assert all(item["last_action_at"] for item in progress["agents"])
            assert (await client.post(url, headers=headers(20), json=data)).json()["plan"] == saved
        assert calls == [2, 1]

    asyncio.run(verify())


def test_native_plan_requires_exact_saved_inputs_and_approval(desktop, ready_editors, monkeypatch):
    api, account = desktop
    game = api.game_dev_create_workspace("Plan test", "godot4", [17])["workspace"]["game_id"]
    assert api.game_dev_save_workspace(game, IDEA, [17])["ok"]
    rid, digest = str(uuid4()), "a" * 64
    ref = {"request_id": rid, "digest": digest}
    options = {"game_id": game, "preset_id": 17, "request": IDEA}
    calls = []
    ready = {"request_id": rid, "digest": digest, "brief": IDEA, "state": "ready", "engine": "godot4", "model_ids": [17]}

    def fixture(_, method, suffix, data=None):
        calls.append((method, suffix, data))
        if suffix.endswith("/approve"):
            return {"plan": {**ready, "state": "approved"}}
        if suffix.startswith("plan/"):
            return {"plan": ready}
        assert data["approved_plan"] == ref
        return model_reply(data, design("Game"))

    monkeypatch.setattr(api, "_game_design_request", fixture)
    assert api.game_dev_plan_get("../elsewhere")["code"] == "invalid_input"
    assert api.game_dev_generate(options)["code"] == "plan_required"
    assert api.game_dev_plan_start(game, {"request_id": rid, "brief": IDEA, "model_ids": [99]})["code"] == "plan_stale"
    assert calls == [] and not (account / "pending-design").exists()
    assert api.game_dev_plan_start(game, {"request_id": rid, "brief": IDEA, "model_ids": [17]})["plan"] == ready
    assert api.game_dev_plan_approve(game, rid, digest)["plan"]["state"] == "approved"
    assert api.game_dev_generate({**options, "request": "Different brief", "approved_plan": ref})["code"] == "plan_stale"
    assert api.game_dev_generate({**options, "approved_plan": ref})["state"] == "ready"

    def stale(*_):
        raise game_dev.GameDevBridgeError("plan_required", "Plan changed after approval")
    monkeypatch.setattr(api, "_game_design_request", stale)
    base = api.game_dev_history(game)["active_revision_id"]
    assert api.game_dev_generate({**options, "prior_revision": base, "approved_plan": ref})["code"] == "plan_required"
    assert not (account / "pending-design").exists()


def test_restarted_bridge_checks_tools_before_starting_game_job(desktop, ready_editors, monkeypatch):
    api, account = desktop
    game = api.game_dev_create_workspace("Components", "godot4", [17])["workspace"]["game_id"]
    assert api.game_dev_save_workspace(game, IDEA, [17])["ok"]
    ref = {"request_id": str(uuid4()), "digest": "b" * 64}
    calls = []

    def fixture(_, method, suffix, data=None):
        calls.append((method, suffix))
        assert method == "GET"
        return {"plan": {**ref, "state": "approved", "engine": "godot4", "brief": IDEA,
                         "model_ids": [17], "text": "REQUIRED_TOOLS: cmake"}}

    monkeypatch.setattr(api, "_game_design_request", fixture)
    monkeypatch.setattr("worker.tools.resolve_tool_binary", lambda *_: None)
    data = {"game_id": game, "preset_id": 17, "request": IDEA, "approved_plan": ref}
    for _ in range(2):
        assert api.game_dev_generate(data)["code"] == "components_missing"
    assert calls == [("GET", "plan/" + game)]
    assert not (account / "pending-design").exists()


@pytest.mark.parametrize("dimension", ["2D", "3D"])
def test_format_reaches_each_model_without_changing_the_brief(monkeypatch, dimension):
    calls = []

    class Model:
        async def complete_chat(self, messages, **kwargs):
            calls.append(messages)

    monkeypatch.setattr(gamedev, "game_agent", lambda *a, **kw: Model())

    async def run():
        for role in ("advisor", "lead"):
            await game_plans.plan_answer(None, role=role, engine="unity", dimension=dimension, brief=IDEA,
                                         previous_plan=None, feedback=None, advice=[])
        brief = {"request": IDEA, "engine": "unity", "dimension": dimension, "universal": True}
        await gamedev.review_result(None, brief)
        await gamedev.model_result(None, brief)

    asyncio.run(run())
    assert len(calls) == 4
    for system, user in calls:
        assert f"owner selected {dimension}" in system["content"]
        assert ("2D" if dimension == "3D" else "3D") not in system["content"]
        data = json.loads(user["content"])
        assert data["dimension"] == dimension
        assert data.get("brief", data.get("request")) == IDEA

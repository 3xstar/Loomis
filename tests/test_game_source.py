"""Free-form source generation, version binding and publication tests."""

import asyncio
import json
from uuid import uuid4
from xml.etree import ElementTree

import httpx
import pytest

from backend.api import game_plans, gamedev
from backend.main import app
from test_desktop_game_dev_bridge import approved_build_options, desktop, ready_editors  # noqa: F401
from test_game_plans import BASE, headers, models
from worker.adapters.base import AgentResult, TokenUsage
from worker.gamedev.source_project import MAX_PROJECT, PROJECT_ENTRY, build_source, parse_project
from worker.gamedev.spec import GameSpecError

FILES = {
    "godot4": {"Main.gd": 'extends Node2D\nfunc _ready():\n    print("Turn 1")\n', "Dice.gd": "extends RefCounted\n"},
    "unity": {"LoomisGame.cs": "using UnityEngine;\npublic sealed class LoomisGame : MonoBehaviour {}"},
    "unreal": {"LoomisMode.h": '#include "LoomisMode.generated.h"\nclass ALoomisMode { GENERATED_BODY() };',
               "LoomisMode.cpp": '#include "LoomisMode.h"'},
    "roblox-studio": {"Battle.client.luau": 'print("Turn < 3 & health > 0")', "Dice.luau": "return {}"},
}


def answer(engine):
    return json.dumps({"title": "Orbital Tactics", "files": FILES[engine]})


@pytest.mark.parametrize("engine", FILES)
def test_game_source_packages_and_replays_without_overwriting(tmp_path, engine):
    spec = parse_project(answer(engine), engine, "tactics")
    request = uuid4()
    project = build_source(spec, tmp_path, editor=None, request_id=request, dimension="3D")
    entry = project / PROJECT_ENTRY[engine]
    assert entry.is_file()
    if engine == "roblox-studio":
        root = ElementTree.parse(entry)
        assert {item.text for item in root.findall(".//ProtectedString")} == set(FILES[engine].values())
    if engine == "unreal":
        assert not (project / "Source/LoomisGame/LoomisArcade.h").exists()
    entry.write_text("my change")
    assert build_source(spec, tmp_path, editor=None, request_id=request, dimension="3D") == project
    assert entry.read_text() == "my change"


@pytest.mark.parametrize("path", ["../Main.gd", "/Main.gd", "res://Main.gd", "sub\\a.gd", "a.gd:stream",
                                  "A.exe", "Main.tscn", "MAIN.gd", "nul.gd", "game.cs", "a.b.gd"])
def test_model_cannot_choose_arbitrary_destinations(path):
    text = json.dumps({"title": "Dice", "files": {**FILES["godot4"], path: "print(1)"}})
    with pytest.raises(GameSpecError):
        parse_project(text, "godot4", "dice")


def test_bad_responses_are_never_replaced_with_a_template():
    for message in ['{"title":"Turn","files":{},"files":{"Main.gd":"extends Node"}}',
                    '{"kind":"parkour","design":{}}', '{"kind":"unsupported","design":null}',
                    '{"title":"Turn","files":{"Main.gd":"extends MissingClass"}}',
                    "x" * (MAX_PROJECT + 1)]:
        with pytest.raises(GameSpecError):
            parse_project(message, "godot4", "dice")


@pytest.mark.parametrize("engine", FILES)
def test_source_history_preview_and_exact_revision_reference(desktop, ready_editors, monkeypatch, engine):
    api, root = desktop
    game = api.game_dev_create_workspace("Tactics", engine, [17], None, "2D")["workspace"]["game_id"]
    calls = []

    def transport(token, method, suffix, data=None):
        calls.append(data)
        if suffix.startswith("plan/"):
            return {"plan": None}
        assert data["source_project"] and "universal" not in data
        return {"state": "ready", "engine": engine, "request_id": data["request_id"],
                "design": parse_project(answer(engine), engine, game).json_value()}

    monkeypatch.setattr(api, "_game_design_request", transport)
    opts = approved_build_options(api, game, "Turn based strategy", engine=engine, source_project=True)
    record = api.game_dev_generate(opts)["revision"]
    assert record["kind"] == "source" and record["playtest"] == "not_run"
    assert api.game_dev_source_preview(game, record["revision_id"])["files"] == FILES[engine]
    assert api.game_dev_export_roblox(game, record["revision_id"])["code"] == "invalid_input"
    second = approved_build_options(api, game, "Change turn order", source_project=True,
                                    prior_revision=record["revision_id"])
    assert api.game_dev_plan_start(game, dict(request_id=str(uuid4()), brief=second["request"],
                                             model_ids=[17], prior_revision=record["revision_id"]))["ok"]
    assert api.game_dev_generate(second)["state"] == "ready"
    assert len(api.game_dev_history(game)["revisions"]) == 2
    assert calls[1]["base_request_id"] == calls[2]["base_request_id"] == calls[0]["request_id"]
    assert "files" not in str(calls[2])


@pytest.mark.parametrize("manual", [False, True])
def test_source_planning_team_and_partial_revision_are_bound_to_receipt(monkeypatch, manual):
    monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")
    prompts = []
    caps = []

    class Model:
        async def complete_chat(self, messages, **kwargs):
            system, message = (item["content"] for item in messages)
            data = json.loads(message)
            prompts.append(data)
            assert not any(word in system.lower() for word in ("parkour", "collectible", "return unsupported"))
            if "task" in data:
                result = "Design a turn-based dice battle, then test the win condition."
            elif "Advise" in system:
                result = "Seed the turn order."
            elif data.get("previous_project"):
                result = json.dumps({"title": "Second turn", "files": {"Dice.gd": "extends RefCounted\nconst D = 6"}})
            else:
                result = answer("godot4")
            return AgentResult("success", result, tokens=5, usage=TokenUsage(5))

    monkeypatch.setattr(gamedev, "game_agent", lambda *args, **kwargs: caps.append(kwargs.get("max_tokens")) or Model())

    async def run():
        await models()
        owner = headers(20)
        url = f"{BASE}/plan/dice"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            base = None
            for idea in ("Turn-based dice battle", "Change the die size"):
                parent = {"base_request_id": base} if base else {}
                rid = str(uuid4())
                plan = dict(request_id=rid, brief=idea, model_ids=[1, 2], engine="godot4", dimension="2D", **parent)
                assert (await client.post(url, headers=owner, json=plan)).status_code == 200
                if task := game_plans.active.get((20, rid)):
                    await asyncio.wait_for(task, 5)
                saved = (await client.get(url, headers=owner)).json()["plan"]
                assert saved["state"] == "ready" and saved["base_request_id"] == base
                ref = dict(request_id=rid, digest=saved["digest"])
                assert (await client.post(url + "/approve", headers=owner, json=ref)).status_code == 200
                req = dict(request_id=str(uuid4()), game_id="dice", preset_id=1, reviewer_ids=[2],
                           source_project=True, dimension="2D", request=idea, approved_plan=ref, **parent)
                if manual and base:
                    req["extended_output"] = True
                    req["source_edits"] = {"Main.gd": "extends Node2D\n# owner edit"}
                    bad = {**req, "source_edits": {"secret.env": "not allowed"}}
                    assert (await client.post(BASE, headers=owner, json=bad)).status_code == 422
                changed = {**req, "base_request_id": str(uuid4())}
                assert (await client.post(BASE, headers=owner, json=changed)).status_code == 409
                assert (await client.post(BASE, headers=owner, json=req)).status_code == 200
                base = req["request_id"]
                if task := gamedev.active.get((20, base)):
                    await asyncio.wait_for(task, 5)
                result = (await client.post(BASE, headers=owner, json=req)).json()
                assert result["state"] == "ready" and result["known_tokens"] == 10
            expected = {**FILES["godot4"], **req.get("source_edits", {})}
            assert result["design"]["files"]["Main.gd"] == expected["Main.gd"]
            if manual:
                req.pop("source_edits")
                assert (await client.post(BASE, headers=owner, json=req)).status_code == 409
            assert "const D = 6" in result["design"]["files"]["Dice.gd"]
            assert len(prompts) == 8
            assert caps[-1] == (16384 if manual else 8192)
            assert all(p["previous_project"]["files"] == FILES["godot4"] for p in prompts[4:6])
            assert all(p["previous_project"]["files"] == expected for p in prompts[6:])
            foreign = {**plan, "request_id": str(uuid4()), "base_request_id": base}
            assert (await client.post(url, headers=headers(21), json=foreign)).status_code == 409
            assert (await client.post(url + "other", headers=owner, json=foreign)).status_code == 409

    asyncio.run(run())


def test_ready_source_survives_unavailable_disk_without_blocking_other_games(desktop, ready_editors, monkeypatch):
    from desktop import game_dev

    api, root = desktop
    game = api.game_dev_create_workspace("Tactics", "godot4", [17])["workspace"]["game_id"]
    second = api.game_dev_create_workspace("Puzzle", "godot4", [17])["workspace"]["game_id"]
    options = approved_build_options(api, game, "First game", source_project=True)
    calls = []

    def transport(token, method, suffix, data=None):
        assert method == "POST"
        calls.append(data)
        return {"state": "ready", "engine": "godot4", "request_id": data["request_id"],
                "design": parse_project(answer("godot4"), "godot4", data["game_id"]).json_value()}

    monkeypatch.setattr(api, "_game_design_request", transport)
    with monkeypatch.context() as disk:
        def unavailable(*args, **kwargs):
            raise OSError("drive disconnected")

        disk.setattr(game_dev, "build_source", unavailable)
        assert api.game_dev_generate(options)["code"] == "result_saved"
        assert api.game_dev_hold_result(str(uuid4()))["code"] == "pending"
        assert api.game_dev_hold_result(calls[0]["request_id"])["ok"]
        assert api.game_dev_bootstrap(True)["pending"] is None
        assert api.game_dev_generate(options)["code"] == "result_held"
        assert not api.game_dev_publish_result(game)["ok"]
        api._game_dev_accounts.clear()
        assert api.game_dev_bootstrap(True)["held_results"] == [game]
    other = approved_build_options(api, second, "Second game", source_project=True)
    assert api.game_dev_generate(other)["state"] == "ready"
    assert not api.game_dev_publish_result(second)["ok"]
    assert not api.game_dev_publish_result("../")["ok"]
    recovered = api.game_dev_publish_result(game)
    assert recovered["revision"]["request_id"] == calls[0]["request_id"]
    assert not api.game_dev_catalog().get("held_results")
    assert not api.game_dev_publish_result(game)["ok"]
    assert len(api.game_dev_history(game)["revisions"]) == 1
    assert [data["game_id"] for data in calls] == [game, second]


def test_rejected_build_does_not_block_next_request(desktop, ready_editors, monkeypatch):
    from desktop.game_dev import GameDevBridgeError

    api, _ = desktop
    game = api.game_dev_create_workspace("Puzzle", "godot4", [17])["workspace"]["game_id"]
    options = approved_build_options(api, game, "First game", source_project=True)

    def rejected(*args):
        raise GameDevBridgeError("invalid_input", "Preset removed")

    monkeypatch.setattr(api, "_game_design_request", rejected)
    assert api.game_dev_generate(options)["code"] == "invalid_input"
    assert api.game_dev_bootstrap(True)["pending"] is None


@pytest.mark.parametrize("engine,dir_name", [
    ("unity", "Assets/Scripts"), ("unreal", "Source/LoomisGame"),
    ("godot4", "."), ("roblox-studio", "Scripts")])
def test_review_changes_are_bound_to_actual_file_and_revision(desktop, ready_editors, monkeypatch, engine, dir_name):
    from pathlib import Path
    api, _ = desktop
    game = api.game_dev_create_workspace("Tactics", engine, [17])["workspace"]["game_id"]
    calls = []

    def transport(token, method, suffix, data=None):
        calls.append(data)
        return {"state": "ready", "engine": engine, "request_id": data["request_id"],
                "design": parse_project(answer(engine), engine, game).json_value()}

    monkeypatch.setattr(api, "_game_design_request", transport)
    opts = approved_build_options(api, game, "First", engine=engine, source_project=True)
    record = api.game_dev_generate(opts)["revision"]
    rid = record["revision_id"]
    folder = Path(record["project_path"])
    scripts = (folder if engine == "unity" else folder.parent) / dir_name
    name = next(iter(FILES[engine]))
    path = scripts / name
    old = path.read_text()
    assert not api.game_dev_source_changes(game, rid)["changes"]
    path.write_text(old + "first edit")
    (scripts / ".env").write_text("never upload this")
    preview = api.game_dev_source_changes(game, rid)
    assert preview["changes"] == {name: {"before": old, "after": old + "first edit"}}
    next_build = approved_build_options(api, game, "Second", engine=engine, source_project=True, prior_revision=rid)
    next_build["review_edits"] = {"digest": preview["digest"], "names": [name]}
    path.write_text(old + "reviewed edit")
    assert api.game_dev_generate(next_build)["code"] == "source_changed"
    next_build["review_edits"]["digest"] = api.game_dev_source_changes(game, rid)["digest"]
    next_build["review_edits"]["names"] = [".env"]
    assert api.game_dev_generate(next_build)["code"] == "source_changed"
    next_build["review_edits"]["names"] = [name]
    assert len(calls) == 1
    assert api.game_dev_generate(next_build)["state"] == "ready"
    assert calls[-1]["source_edits"] == {name: old + "reviewed edit"}
    assert "never upload" not in json.dumps(calls)
    assert path.read_text() == old + "reviewed edit"


def test_large_game_context_and_merge_protect_files_outside_prompt():
    from worker.gamedev.source_project import SOURCE_WINDOW, source_context, with_source_edits
    files = {f"Piece{i}.gd": "extends Node\n# " + "x"*4400 for i in range(150)}
    files["Main.gd"] = "extends Node2D"
    base = parse_project(json.dumps({"title": "Big game", "files": files}), "godot4", "big")
    current = base.editable()
    assert len(json.dumps(current)) > 384 * 1024
    prompt = source_context(current, "Change Piece99.gd", required={"Piece98.gd"})
    assert len(json.dumps(prompt, separators=(",", ":")).encode()) <= SOURCE_WINDOW
    assert {"Piece99.gd", "Piece98.gd", "Main.gd"} <= prompt["files"].keys()
    unseen = prompt["omitted"][0]
    change = {"title": "Big game", "files": {"Piece99.gd": "extends Node2D"}}
    updated = parse_project(json.dumps(change), "godot4", "big", current, omitted=prompt["omitted"])
    assert updated.files == {**files, **change["files"]}
    for bad in [{**change, "remove": [unseen]}, {**change, "files": {unseen: "extends Node"}}]:
        with pytest.raises(GameSpecError):
            parse_project(json.dumps(bad), "godot4", "big", current, omitted=prompt["omitted"])
    with pytest.raises(GameSpecError):
        source_context(current, "too much", required=files)
    with pytest.raises(GameSpecError):
        with_source_edits(base, {"Piece1.gd": "x"*MAX_PROJECT})

def test_recover_held_game_into_new_folder_only(desktop, ready_editors, monkeypatch, tmp_path):
    from pathlib import Path

    api, root = desktop
    import webview
    monkeypatch.setattr(webview.FileDialog, "FOLDER", 11, raising=False)
    created = api.game_dev_create_workspace("Космос", "godot4", [17], None, "3D")
    game = created["workspace"]["game_id"]
    old = Path(created["folder_path"])
    original = old / ".loomis-owner"
    proof = original.read_bytes()
    opts = approved_build_options(api, game, "Build a ship", source_project=True)
    calls = []

    def transport(token, method, suffix, data=None):
        assert method == "POST" and not calls
        calls.append(data["request_id"])
        old.rename(tmp_path / "offline")
        return {"request_id": calls[0], "state": "ready",
                "design": parse_project(answer("godot4"), "godot4", game).json_value()}

    monkeypatch.setattr(api, "_game_design_request", transport)
    assert api.game_dev_generate(opts)["code"] == "result_saved"
    assert api.game_dev_hold_result(calls[0])["ok"]
    api._game_dev_accounts.clear()
    assert api.game_dev_recover_result(game)["cancelled"]
    api._window.selection = [str(tmp_path)]
    new = tmp_path / old.name
    new.mkdir()
    assert api.game_dev_recover_result(game)["code"] == "workspace_exists"
    assert not list(new.iterdir())
    new.rmdir()
    assert api.game_dev_catalog()["held_results"] == [game]
    recovered = api.game_dev_recover_result(game)
    assert recovered["revision"]["request_id"] == calls[0]
    assert Path(recovered["revision"]["project_path"]).is_relative_to(new)
    assert (new / ".loomis-owner").read_bytes() != proof
    assert (tmp_path / "offline/.loomis-owner").read_bytes() == proof
    assert api.game_dev_workspace(game)["workspace"]["brief"] == "Build a ship"
    assert api.game_dev_workspace(game)["workspace"]["dimension"] == "3D"
    assert not api.game_dev_recover_result(game)["ok"]
    assert not api.game_dev_catalog().get("held_results")
    assert len(calls) == 1

def test_full_window_patch_keeps_unseen_bytes_and_checks_exact_limits():
    from worker.gamedev.source_project import SOURCE_WINDOW, source_context, with_source_edits, _encoded
    files = {f"P{i}.gd": "extends Node" for i in range(191)}
    files["Main.gd"] = "extends Node\r\n" + "# кириллица\r\n" * 9000 + "const SPEED = 2\r\n"
    spec = parse_project(json.dumps({"title": "Large", "files": files}), "godot4", "big")
    padding = MAX_PROJECT - len(_encoded(spec.json_value()))
    exact = with_source_edits(spec, {"P0.gd": "x" * padding + files["P0.gd"]})
    assert len(_encoded(exact.json_value())) == MAX_PROJECT
    with pytest.raises(GameSpecError):
        with_source_edits(exact, {"P0.gd": exact.files["P0.gd"] + "x"})
    with pytest.raises(GameSpecError):
        with_source_edits(spec, {"Extra.gd": "extends Node"})
    view = source_context(exact.editable(), "Main.gd:9002", required=["Main.gd"])
    assert len(_encoded(view)) <= SOURCE_WINDOW
    assert "const SPEED" in view["fragments"]["Main.gd"]
    assert "P0.gd" in view["omitted"]
    def apply(before):
        update = {"title": "Large", "files": {}, "patches": {"Main.gd": {"before": before, "after": "SPEED = 3"}}}
        return parse_project(json.dumps(update), "godot4", "big", exact.editable(),
                             omitted=view["omitted"], fragments=view["fragments"])
    result = apply("SPEED = 2")
    assert result.files == {**exact.files, "Main.gd": files["Main.gd"].replace("SPEED = 2", "SPEED = 3")}
    for bad in ["кириллица", "extends Node", ""]:
        with pytest.raises(GameSpecError):
            apply(bad)
    edited = with_source_edits(spec, {"P5.gd": None, "Cloud.tres": "[gd_resource]"})
    assert "P5.gd" not in edited.files and edited.files["Cloud.tres"] == "[gd_resource]"
    with pytest.raises(GameSpecError):
        with_source_edits(spec, {"Main.gd": None})


@pytest.mark.parametrize("failure", ["timeout", "truncated", "disconnect", "http"])
def test_roblox_advisor_failure_does_not_block_lead_or_repeat(monkeypatch, failure):
    from worker.adapters.provider_errors import ProviderOutcomeUnknown
    monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")
    calls = []

    async def advisor():
        if failure == "timeout":
            raise TimeoutError()
        if failure == "truncated":
            return AgentResult("error", "private", tokens=12, usage=TokenUsage(12))
        if failure == "disconnect":
            raise ProviderOutcomeUnknown() from httpx.ReadError("private")
        httpx.Response(504, request=httpx.Request("POST", "https://example.invalid"),
                       text="private").raise_for_status()

    async def plan(preset, **options):
        calls.append(("plan", preset.id))
        if options["role"] == "advisor":
            return await advisor()
        assert not options["advice"]
        return AgentResult("success", "Create a 3D weather station and test changing wind.", 5, usage=TokenUsage(5))

    async def build(preset, brief):
        calls.append(("build", preset.id))
        if preset.id == 2:
            return await advisor()
        assert not brief.get("team_advice")
        return AgentResult("success", answer("roblox-studio"), 5, usage=TokenUsage(5))

    monkeypatch.setattr(game_plans, "plan_answer", plan)
    monkeypatch.setattr(gamedev, "review_result", build)
    monkeypatch.setattr(gamedev, "model_result", build)

    async def run():
        await models()
        owner = headers(20)
        path = BASE + "/plan/weather"
        brief = "Make a weather station"
        req = dict(request_id=str(uuid4()), engine="roblox-studio", dimension="3D", model_ids=[1, 2], brief=brief)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            for route, registry in ((path, game_plans.active), (BASE, gamedev.active)):
                assert (await client.post(route, headers=owner, json=req)).status_code == 200
                if task := registry.get((20, req["request_id"])):
                    await asyncio.wait_for(task, 5)
                receipt = (await client.post(route, headers=owner, json=req)).json()
                result = receipt.get("plan", receipt)
                assert result["state"] == "ready"
                assert result["known_tokens"] == (17 if failure == "truncated" else 5)
                assert result["usage_unknown"] == (failure != "truncated")
                assert [issue["id"] for issue in result["issues"]] == [2]
                assert not result["issues"][0]["lead"]
                assert "private" not in json.dumps(result)
                if route == path:
                    ref = dict(request_id=req["request_id"], digest=result["digest"])
                    assert (await client.post(path + "/approve", headers=owner, json=ref)).status_code == 200
                    req = dict(request_id=str(uuid4()), engine="roblox-studio", game_id="weather",
                               dimension="3D", preset_id=1, reviewer_ids=[2], request=brief,
                               source_project=True, approved_plan=ref)
                else:
                    assert result["design"]["files"] == FILES["roblox-studio"]
                    assert result["team_completed"] == 1
            assert calls == [("plan", 2), ("plan", 1), ("build", 2), ("build", 1)]
    asyncio.run(run())

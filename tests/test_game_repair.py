"""Compiler integration with isolated fixtures and a metered fake model."""
import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from backend.api import game_plans, gamedev
from backend.main import app
from desktop import game_dev
from desktop.source_check import check_godot
from test_desktop_game_dev_bridge import desktop, ready_editors  # noqa: F401
from test_game_plans import BASE, headers, models
from worker.adapters.base import AgentResult, TokenUsage
from worker.gamedev.source_project import SourceProject

BROKEN = "extends Node2D\nfunc _ready():\n    bad_call()\n"
FIXED = "extends Node2D\nfunc _ready():\n    pass\n"
GODOT = shutil.which("godot4") or shutil.which("godot")


@pytest.mark.parametrize("engine,issue,expected", [
    ("unity", "LoomisGame.cs:5: CS0246", "using System.Collections.Generic;"),
    ("unity", "LoomisGame.cs:5: CS1002", None),
    ("unreal", "LoomisMode.h:8: C2079", "remove LOOMIS_API"),
    ("roblox-studio", "Sky.server.luau:4: SyntaxError", "WaitForChild"),
])
def test_repair_context_is_scoped_to_engine_and_diagnostic(monkeypatch, engine, issue, expected):
    class Model:
        async def complete_chat(self, messages, **kwargs):
            payload = json.loads(messages[-1]["content"])
            assert payload["compiler_issues"] == [issue]
            assert ("studio_context" in payload) == (engine == "roblox-studio")
            if engine == "unreal":
                assert expected in messages[0]["content"]
            elif expected:
                assert expected in payload["repair_hint"]
            else:
                assert "repair_hint" not in payload

    monkeypatch.setattr(gamedev, "game_agent", lambda *args, **kwargs: Model())
    asyncio.run(gamedev.model_result(None, dict(engine=engine, source_project=True, compiler_issues=[issue])))


def test_hung_and_failed_checks_never_report_success(monkeypatch):
    spec = SourceProject("game", "godot4", "Game", {"Main.gd": BROKEN})

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("Godot", 1)

    monkeypatch.setattr(subprocess, "run", timeout)
    assert check_godot("godot", spec, {})["status"] == "incomplete"
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess("fake", 0))
    assert check_godot("godot", spec, {})["status"] == "incomplete"


@pytest.mark.parametrize("engine", ["godot4", "unity", "unreal", "roblox-studio"])
def test_checkpoint_and_single_repair(desktop, ready_editors, monkeypatch, engine):
    from desktop import source_check
    from test_game_source import FILES

    if engine == "godot4":
        if not GODOT:
            pytest.skip("Requires an installed Godot 4 executable")
        monkeypatch.setattr(game_dev.DesktopGameDev, "_installed_editor", lambda self, engine: Path(GODOT).resolve())
        filename, issue = "Main.gd", "Main.gd:3: Parse Error"
        files = {"Main.gd": BROKEN, "Ship.gd": "extends Node"}
        fixed, subdir = FIXED, ""
    elif engine == "roblox-studio":
        from test_desktop_game_dev_bridge import editor_fixture
        api, root = desktop
        compiler = root.parents[3] / "luau-compile.exe"
        editor_fixture(compiler)
        api._window.selection = [str(compiler)]
        monkeypatch.setattr(game_dev, "_windows_desktop", lambda: True)
        filename, issue = "Battle.client.luau", "Battle.client.luau:1: SyntaxError"
        files = {**FILES[engine], filename: "local x = )"}
        fixed, subdir = FILES[engine][filename], "Scripts"
        def compile_luau(path, project, env):
            assert path == compiler
            if project.files[filename] == fixed:
                return {"status": "passed", "checked": len(files), "total": len(files), "issues": []}
            return {"status": "failed", "issues": [issue]}
        monkeypatch.setattr(source_check, "check_luau", compile_luau)
    else:
        filename = "LoomisGame.cs" if engine == "unity" else "LoomisMode.cpp"
        issue = filename + (":3: CS1002" if engine == "unity" else ":3: C2065")
        files = {**FILES[engine], filename: FILES[engine][filename] + "\nmissing_semicolon"}
        fixed = FILES[engine][filename]
        subdir = "Assets/Scripts" if engine == "unity" else "Source/LoomisGame"
        monkeypatch.setattr(source_check, "check_native", lambda *args: {"status": "failed", "issues": [issue]})

    monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")
    api, root = desktop
    prompts, limits = [], []

    class Model:
        async def complete_chat(self, messages, **kwargs):
            payload = json.loads(messages[-1]["content"])
            prompts.append(payload)
            if "task" in payload:
                answer = "Implement a spaceship in Godot 4 and test basic flight."
            elif "compiler_issues" in payload:
                answer = json.dumps({"title": "Orbital", "files": {filename: fixed}})
            else:
                answer = json.dumps({"title": "Orbital", "files": files})
            return AgentResult("success", answer, tokens=9, usage=TokenUsage(9))

    def model(*args, **kwargs):
        limits.append(kwargs.get("max_tokens"))
        return Model()

    monkeypatch.setattr(gamedev, "game_agent", model)
    game = api.game_dev_create_workspace("Orbital", engine, [1], None, "2D")["workspace"]["game_id"]
    brief = "Pilot an orbital ship"
    api.game_dev_save_workspace(game, brief, [1])
    owner = headers(20)
    requests = []

    async def call(method, suffix, body=None):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            response = await client.request(method, BASE + ("/" + suffix if suffix else ""), headers=owner, json=body)
            assert response.status_code == 200, response.text
            if method == "POST":
                for task in list(game_plans.active.values()) + list(gamedev.active.values()):
                    await asyncio.wait_for(task, 4)
            return response.json()

    with asyncio.Runner() as loop:
        loop.run(models())
        def transport(token, method, suffix, data=None):
            if method == "POST" and not suffix:
                requests.append(data)
            return loop.run(call(method, suffix, data))

        monkeypatch.setattr(api, "_game_design_request", transport)
        url = "plan/" + game
        rid = str(uuid4())
        loop.run(call("POST", url, dict(request_id=rid, brief=brief, model_ids=[1], engine=engine, dimension="2D")))
        plan = loop.run(call("GET", url))["plan"]
        ref = dict(request_id=rid, digest=plan["digest"])
        loop.run(call("POST", url + "/approve", ref))
        result = api.game_dev_generate(dict(game_id=game, request=brief, preset_id=1, engine=engine,
                                           approved_plan=ref, source_project=True))
        assert result["state"] == "running"
        first = api.game_dev_resume_design()["revision"]
        revision = first["revision_id"]
        def code_file(record):
            project = Path(record["project_path"])
            return (project if engine == "unity" else project.parent) / subdir / filename
        path = code_file(first)
        report = api.game_dev_check_scripts(game, revision)
        assert report["status"] == "failed" and report["issues"] == [issue]
        assert api.game_dev_repair_scripts(game, revision, "bad")["code"] == "source_changed"
        path.write_text(fixed)
        assert api.game_dev_repair_scripts(game, revision, report["ticket"])["code"] == "source_changed"
        path.write_text(files[filename])
        report = api.game_dev_check_scripts(game, revision)
        repair = api.game_dev_repair_scripts(game, revision, report["ticket"])
        assert repair["state"] == "running", repair
        assert api.game_dev_repair_scripts(game, revision, report["ticket"])["code"] == "pending"
        final = api.game_dev_resume_design()
        if engine == "godot4":
            assert final["script_check"] == {"status": "passed", "checked": 2, "total": 2, "issues": []}
        elif engine == "roblox-studio":
            assert final["script_check"]["status"] == "passed"
        else:
            assert "script_check" not in final
        assert final["revision"]["playtest"] == "not_run"
        assert path.read_text() == files[filename]
        assert code_file(final["revision"]).read_text() == fixed
        assert prompts[-1]["compiler_issues"] == [issue] and limits[-1] == 4096
        assert len(requests) == 2
        replay = loop.run(call("POST", "", requests[-1]))
        assert replay["known_tokens"] == 9 and replay["state"] == "ready"
        assert len(prompts) == 3
        again = api.game_dev_check_scripts(game, revision)
        assert api.game_dev_repair_scripts(game, revision, again["ticket"])["code"] == "repair_done"


@pytest.mark.parametrize("engine,filename,code", [("unity", "LoomisGame.cs", "CS1002"),
                                                  ("unreal", "LoomisMode.cpp", "C2065")])
def test_native_compiler_check_regenerates_only_templates_and_reports_locations(tmp_path, monkeypatch, engine, filename, code):
    from desktop import source_check
    from test_game_source import FILES

    editor = tmp_path / ("Unity.exe" if engine == "unity" else "Engine/Binaries/Win64/UnrealEditor.exe")
    editor.parent.mkdir(parents=True, exist_ok=True)
    editor.touch()
    tool = tmp_path / "Engine/Binaries/DotNET/UnrealBuildTool/UnrealBuildTool.exe"
    tool.parent.mkdir(parents=True)
    tool.touch()
    seen = []

    def fixture_compiler(command, work, env, output, timeout):
        seen.append(work)
        scripts = work / ("Assets/Scripts" if engine == "unity" else "Source/LoomisGame")
        assert (scripts / filename).read_text() == FILES[engine][filename]
        assert command[0] == (editor if engine == "unity" else tool)
        assert not list(work.rglob("*.bat"))
        assert timeout in (300, 600)
        if len(seen) == 1:
            output.write_text(f"C:/private/{filename}(23,2): error {code}: secret\n")
            return 1
        if len(seen) == 3:
            marker = work / ("Library/LoomisCompile.ok" if engine == "unity"
                             else "Binaries/Win64/UnrealEditor-LoomisGame.dll")
            marker.parent.mkdir(parents=True)
            marker.write_bytes(b"ok")
        return 0
    monkeypatch.setattr(source_check, "_run_native", fixture_compiler)
    spec = SourceProject("game", engine, "Test", FILES[engine])
    report = source_check.check_native(editor, spec, {})
    assert report["status"] == "failed" and report["issues"] == [f"{filename}:23: {code}"]
    assert "secret" not in repr(report) and "private" not in repr(report)
    assert source_check.check_native(editor, spec, {})["status"] == "incomplete"
    assert source_check.check_native(editor, spec, {})["status"] == "passed"
    assert not any(path.exists() for path in seen)


def test_luau_runtime_warnings_are_not_compiler_failures(tmp_path, monkeypatch):
    from desktop import source_check
    compiler = tmp_path / "luau-compile.exe"
    def compile_files(command, root, env, output, timeout):
        output.write_text("Compiled 0 KLOC into 1 KB bytecode (read 0.00s, parse 0.00s, compile 0.00s)\n")
        return 0
    monkeypatch.setattr(source_check, "_run_native", compile_files)
    files = {"Main.server.luau": '''-- game.Players.LocalPlayer
local part = Instance.new("Part")
part.BrickColor = Color3.new(1,0,0)
local user = game:GetService("Players").LocalPlayer
local x = Instance.new("Baseplate")
--[=[ game.Players.LocalPlayer
part.BrickColor = Color3.new(1,0,1) ]=]
local s = "game.Players.LocalPlayer"
local u = 'private'
''', "Input.client.luau": "local player = game.Players.LocalPlayer"}
    report = source_check.check_luau(compiler, SourceProject("game", "roblox-studio", "Test", files), {})
    assert report["status"] == "passed" and report["issues"] == []
    assert report["warnings"] == ["Main.server.luau:3: BrickColorType",
                                  "Main.server.luau:4: ServerLocalPlayer",
                                  "Main.server.luau:5: InvalidBaseplate"]
    assert "private" not in repr(report)


def test_luau_warns_on_indexed_color3_until_reassignment():
    from desktop.source_check import luau_warnings
    script = """local colors = {Color3.new(1, 0, 0), Color3.new(0, 0, 1)}
part.BrickColor = colors[i]
part.Color = colors[i]
colors = {BrickColor.new("Bright red")}
part.BrickColor = colors[i]
"""
    assert luau_warnings({"Sky.server.luau": script}) == ["Sky.server.luau:2: BrickColorType"]


def test_luau_warns_on_empty_place_dependencies_only_when_unresolved():
    from desktop.source_check import luau_warnings
    assert luau_warnings({"Main.server.luau": '''game.Workspace:WaitForChild("Floor")
game.ReplicatedStorage.SkyRed.ClickDetector.MouseClick:Connect(f)
'''}) == ["Main.server.luau:1: MissingWorldObject", "Main.server.luau:2: MissingSharedObject"]
    assert not luau_warnings({
        "Loader.server.luau": 'local f = Instance.new("Part")\nf.Name = "Floor"\nf.Parent = workspace',
        "Main.server.luau": 'workspace:WaitForChild("Floor")\nlocal sky = require(game.ReplicatedStorage.Sky)',
        "Sky.luau": 'return {}',
    })


def test_recheck_refuses_changed_compiler(tmp_path, monkeypatch):
    from desktop import source_check
    from test_desktop_game_dev_bridge import editor_fixture
    compiler = tmp_path / "luau-compile.exe"
    editor_fixture(compiler)
    monkeypatch.setattr(game_dev, "_windows_desktop", lambda: True)
    checker = game_dev.DesktopGameDev(tmp_path, lambda _: pytest.fail("No new selection expected"))
    spec = SourceProject("game", "roblox-studio", "Test", {"Main.server.luau": "print(1)"})
    monkeypatch.setattr(checker, "_checked_snapshot", lambda *args: ({}, spec, "digest"))
    monkeypatch.setattr(source_check, "check_luau", lambda *args: pytest.fail("Compiler changed"))
    assert checker._inspect_scripts("game", "rev", offer=False, compiler=(compiler, b"old")) == {
        "status": "incomplete"
    }


def test_native_localized_diagnostics():
    from desktop.source_check import native_report
    for engine, file, code in (("unity", "Ship.cs", "CS1002"), ("unreal", "Ship.cpp", "C2059")):
        line = f"Диск/Игры/{file}(4,1): ошибка {code}: private details"
        assert native_report(engine, [file], line, 1, False)["issues"] == [f"{file}:4: {code}"]
        assert native_report(engine, [file], "ошибка LNK1104", 0, True)["status"] == "incomplete"


@pytest.mark.parametrize("prefix", ["", "./", ".\\"])
def test_luau_check_filters_files_and_never_runs_studio(tmp_path, monkeypatch, prefix):
    from desktop import source_check
    files = {"Main.server.luau": "print(1)", "Move.client.luau": "print(2)", "Shared.luau": "return {}"}
    spec = SourceProject("game", "roblox-studio", "Test", files)
    compiler = tmp_path / "luau-compile.exe"
    seen = []
    replies = iter([(0, ""), (1, "private.luau(2,2): SyntaxError: detail\n../Shared.luau(1,1): CompileError: secret"),
                    (1, f"{prefix}Main.server.luau(4,1): SyntaxError: secret\n{prefix}Move.client.luau(2,1): CompileError: detail"),
                    (0, "Compiled 0 KLOC into 1 KB bytecode (read 0.00s, parse 0.00s, compile 0.00s)\n")])

    def compile_files(command, root, env, output, timeout):
        assert command == [compiler, "--null", *sorted(files)]
        assert timeout == 35
        assert {f.name: f.read_text() for f in root.iterdir()} == files
        seen.append(root)
        code, text = next(replies)
        output.write_text(text)
        return code

    monkeypatch.setattr(source_check, "_run_native", compile_files)
    assert source_check.check_luau(compiler, spec, {})["status"] == "incomplete"
    assert source_check.check_luau(compiler, spec, {})["status"] == "incomplete"
    assert source_check.check_luau(compiler, spec, {})["issues"] == [
        "Main.server.luau:4: SyntaxError", "Move.client.luau:2: CompileError"]
    assert source_check.check_luau(compiler, spec, {})["checked"] == 3
    assert not any(p.exists() for p in seen)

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


def test_hung_and_failed_checks_never_report_success(monkeypatch):
    spec = SourceProject("game", "godot4", "Game", {"Main.gd": BROKEN})

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("Godot", 1)

    monkeypatch.setattr(subprocess, "run", timeout)
    assert check_godot("godot", spec, {})["status"] == "incomplete"
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess("fake", 0))
    assert check_godot("godot", spec, {})["status"] == "incomplete"


@pytest.mark.parametrize("engine", ["godot4", "unity", "unreal"])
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

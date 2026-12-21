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


@pytest.mark.skipif(not GODOT, reason="Requires an installed Godot 4 executable")
def test_real_godot_checkpoint_and_single_repair(desktop, ready_editors, monkeypatch):
    monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")
    monkeypatch.setattr(game_dev.DesktopGameDev, "_installed_editor", lambda self, engine: Path(GODOT).resolve())
    api, root = desktop
    prompts, limits = [], []

    class Model:
        async def complete_chat(self, messages, **kwargs):
            payload = json.loads(messages[-1]["content"])
            prompts.append(payload)
            if "task" in payload:
                answer = "Implement a spaceship in Godot 4 and test basic flight."
            elif "compiler_issues" in payload:
                answer = json.dumps({"title": "Orbital", "files": {"Main.gd": FIXED}})
            else:
                answer = json.dumps({"title": "Orbital", "files": {"Main.gd": BROKEN, "Ship.gd": "extends Node"}})
            return AgentResult("success", answer, tokens=9, usage=TokenUsage(9))

    def model(*args, **kwargs):
        limits.append(kwargs.get("max_tokens"))
        return Model()

    monkeypatch.setattr(gamedev, "game_agent", model)
    game = api.game_dev_create_workspace("Orbital", "godot4", [1], None, "2D")["workspace"]["game_id"]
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
        loop.run(call("POST", url, dict(request_id=rid, brief=brief, model_ids=[1], engine="godot4", dimension="2D")))
        plan = loop.run(call("GET", url))["plan"]
        ref = dict(request_id=rid, digest=plan["digest"])
        loop.run(call("POST", url + "/approve", ref))
        result = api.game_dev_generate(dict(game_id=game, request=brief, preset_id=1,
                                           approved_plan=ref, source_project=True))
        assert result["state"] == "running"
        first = api.game_dev_resume_design()["revision"]
        revision = first["revision_id"]
        path = Path(first["project_path"]).with_name("Main.gd")
        report = api.game_dev_check_scripts(game, revision)
        assert report["status"] == "failed" and report["issues"] == ["Main.gd:3: Parse Error"]
        assert api.game_dev_repair_scripts(game, revision, "bad")["code"] == "source_changed"
        path.write_text(FIXED)
        assert api.game_dev_repair_scripts(game, revision, report["ticket"])["code"] == "source_changed"
        path.write_text(BROKEN)
        report = api.game_dev_check_scripts(game, revision)
        repair = api.game_dev_repair_scripts(game, revision, report["ticket"])
        assert repair["state"] == "running", repair
        assert api.game_dev_repair_scripts(game, revision, report["ticket"])["code"] == "pending"
        final = api.game_dev_resume_design()
        assert final["script_check"] == {"status": "passed", "checked": 2, "total": 2, "issues": []}
        assert final["revision"]["playtest"] == "not_run"
        assert path.read_text() == BROKEN
        assert Path(final["revision"]["project_path"]).with_name("Main.gd").read_text() == FIXED
        assert prompts[-1]["compiler_issues"] == ["Main.gd:3: Parse Error"] and limits[-1] == 4096
        assert len(requests) == 2
        replay = loop.run(call("POST", "", requests[-1]))
        assert replay["known_tokens"] == 9 and replay["state"] == "ready"
        assert len(prompts) == 3
        again = api.game_dev_check_scripts(game, revision)
        assert api.game_dev_repair_scripts(game, revision, again["ticket"])["code"] == "repair_done"

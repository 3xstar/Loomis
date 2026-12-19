"""Two Git commits through the real final checks, with local provider responses."""
import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from backend.core import orchestrator as core
from worker import dotnet_check, quality_gate
from worker.git_bridge import WorkspaceConflict
from test_first_step import (
    APP, CACHE, PROJECT, GitBridge, Repo, api_adapter, call, desktop,
    run_agent_command, tree_files, write,
)


@pytest.mark.parametrize("embedded", [True, False])
@pytest.mark.parametrize("solution,external_edit", [
    ("Stock.sln", False), ("Stock.slnx", False), ("Stock.slnx", True),
])
def test_inventory(desktop, monkeypatch, solution, embedded, external_edit):
    d = desktop
    d.engine.notify = AsyncMock(return_value=None)
    # Unlike the base fixture, exercise the real verification matrix and owner decisions.
    monkeypatch.setattr(core, "verify_workspace", quality_gate.verify_workspace)
    monkeypatch.setattr(dotnet_check, "sdk", AsyncMock(return_value="fake-dotnet"))

    async def build(argv, *, directory, **kwargs):
        assert argv[1] == "build" and (directory / argv[2]).exists()
        assert (directory / "src/Demo/Product.cs").exists()
        return 0, "OK", ""

    monkeypatch.setattr(dotnet_check, "run_process", build)
    approvals = []
    defer = solution.endswith(".slnx")

    async def approve(project_id, event):
        if event["type"] == "approval":
            approvals.append(event["kind"])
            d.engine.decide(d.project, event["id"], not (defer and len(approvals) == 2))

    monkeypatch.setattr(core.manager, "broadcast", approve)
    if embedded:
        monkeypatch.setattr(GitBridge, "system_git", AsyncMock(return_value=None))
    monkeypatch.setattr(api_adapter, "run_agent_command", run_agent_command)
    # A real local Python process creates synthetic CRLF files without .NET or SQL Server.
    files = {
        solution: "<Solution />",
        PROJECT: '<Project Sdk="Microsoft.NET.Sdk">\r\n</Project>\r\n',
        APP: "namespace Demo;\r\npublic partial class App {}\r\n",
        "src/Demo/MainWindow.xaml": "<Window />", CACHE: "{}",
        "src/Demo/bin/Debug/Demo.dll": "synthetic",
    }
    script = ("from pathlib import Path\nfor name, text in " + repr(files) + ".items():\n"
              "    p=Path(name)\n    p.parent.mkdir(parents=True,exist_ok=True)\n    p.write_bytes(text.encode())\n")

    async def run():
        (d.tmp_path / "generate.py").write_text(script)
        (d.tmp_path / "notes.txt").write_bytes(b"private")
        await d.start()
        await d.run(
            write(".gitignore", "bin/\nobj/\n"), call("run_command", command="python generate.py"),
            call("edit_file", path=PROJECT, old_text="</Project>",
                 new_text="<PropertyGroup><UseWPF>true</UseWPF></PropertyGroup></Project>"),
            call("edit_file", path=APP, old_text="class App {}", new_text="class App : Application {}"),
            write("database/stock.sql", "CREATE TABLE Product(Id int PRIMARY KEY);"),
        )
        first = await d.bridge.head()
        assert first, d.engine.status.call_args
        expected = {solution, APP, PROJECT, "src/Demo/MainWindow.xaml", ".gitignore", "database/stock.sql"}
        with Repo(d.tmp_path) as repo:
            assert set(tree_files(repo, "HEAD")) == expected
        assert d.runtime.plan_step == 1
        await d.engine.begin_turn(d.project, d.runtime, "turn")
        await d.run(
            write("src/Demo/Product.cs", "namespace Demo; public record Product(int Id);"),
            call("edit_file", path="database/stock.sql", old_text="Id int PRIMARY KEY",
                 new_text="Id int PRIMARY KEY, Quantity int NOT NULL"),
        )
        runtime = d.runtime
        if defer:
            assert d.engine.status.await_args.kwargs["pause_code"] == "verification_not_run"
            assert await d.bridge.head() == first
            assert not d.script
            state = json.loads(json.dumps(runtime.snapshot()))
            runtime = core.Runtime()
            runtime.restore(core.Project(turn_state=state))
            d.engine.runtimes[d.project.id] = runtime
            d.engine.wake = Mock()
            d.engine.require_plan = Mock(return_value="local")
            d.project.status = "paused"
            if external_edit:
                product = d.tmp_path / "src/Demo/Product.cs"
                product.write_bytes(b"edited by user before resume")
                with pytest.raises(WorkspaceConflict):
                    await d.engine.resume_turn(d.project, [d.agent], runtime)
                assert product.read_bytes() == b"edited by user before resume"
                assert await d.bridge.head() == first
                assert (d.tmp_path / "notes.txt").read_bytes() == b"private"
                assert b"Quantity" in (d.tmp_path / "database/stock.sql").read_bytes()
                d.engine.wake.assert_not_called()
                return
            assert await d.engine.resume_turn(d.project, [d.agent], runtime) == "running"
            d.project.status = "running"
            # No additional model replies supplied. Resume must reuse generated code.
            await d.engine.turn(d.project, [d.agent], runtime)
        assert (d.tmp_path / "notes.txt").read_bytes() == b"private"
        assert runtime.plan_step == 2, d.engine.status.call_args
        assert approvals == ["dotnet_build", "sql_review"] * (2 if defer else 1)
        assert runtime.verification_status == "passed"
        with Repo(d.tmp_path) as repo:
            assert set(tree_files(repo, "HEAD")) == expected | {"src/Demo/Product.cs"}
            assert repo[repo.head()].parents == [first.encode()]

    asyncio.run(run())

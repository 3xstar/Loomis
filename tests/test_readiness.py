"""Offline component checks, installation consent and stale pause protection."""
import asyncio
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock
import os

import pytest

from backend.core.orchestrator import Orchestrator, project_environment_plan
from desktop import components
from worker.adapters import api_adapter
from worker.processes import ToolBlocked
from worker.tools import declared_tools


def test_markdown_aliases_deduplicate_and_preserve_plan():
    plan = "**REQUIRED_TOOLS:** Node.js, npm, node.exe, Python3\n- REQUIRED_TOOLS: .NET SDK"
    p = SimpleNamespace(plan_content=plan, turn_state={"recovery": {
        "pause_code": "tool_blocked", "missing_tool": "cmake"}})
    assert list(declared_tools(project_environment_plan(p))) == ["node", "npm", "python", "dotnet", "cmake"]
    assert p.plan_content == plan
    p.turn_state["recovery"]["pause_code"] = "manual"
    assert "cmake" not in declared_tools(project_environment_plan(p))


def test_missing_cli_during_work_pauses(tmp_path, monkeypatch):
    monkeypatch.setattr(api_adapter, "resolve_tool_binary", lambda *a, **k: None)
    monkeypatch.setattr(api_adapter.shutil, "which", lambda *a, **k: None)
    with pytest.raises(ToolBlocked, match="Не найден компонент: cmake"):
        asyncio.run(api_adapter.run_agent_command(tmp_path, "cmake --version"))


def test_previous_pause_never_resumes_another_run(monkeypatch):
    instance = Orchestrator()
    project = SimpleNamespace(status="paused", turn_state={"recovery": {
        "pause_code": "tool_blocked", "component_pause": "fresh"}})
    monkeypatch.setattr(instance, "load", AsyncMock(return_value=(project, [])))
    action = AsyncMock()
    monkeypatch.setattr(instance, "action_locked", action)
    with pytest.raises(ValueError, match="Состояние проекта изменилось"):
        asyncio.run(instance.action(1, "resume", component_pause="expired"))
    project.turn_state["recovery"]["pause_code"] = "manual"
    with pytest.raises(ValueError):
        asyncio.run(instance.action(1, "resume", component_pause="fresh"))
    action.assert_not_awaited()


@pytest.mark.parametrize("names", [[], None, ["node", "x"], ["pip install x"], [{}], ["unity"]])
def test_no_unknown_installers(names):
    assert components.install(names, None, None)["code"] == "unsupported"


@pytest.mark.skipif(os.name != "nt", reason="Windows package manager")
def test_consent_before_install_and_timeout_no_retry(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    path = tmp_path / "Microsoft/WindowsApps/winget.exe"
    path.parent.mkdir(parents=True)
    path.touch()
    calls = []

    def run(argv, **kw):
        assert not kw["shell"] and argv[0] == str(path) and "--exact" in argv
        calls.append(argv[argv.index("--id") + 1])
        if len(calls) == 2:
            raise subprocess.TimeoutExpired(argv, 2)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(components.subprocess, "run", run)
    names = ["node", "npm", "dotnet", "git"]
    assert components.install(names, lambda *_: False, lambda: True)["code"] == "cancelled"
    assert components.install(names, lambda *_: True, lambda: False)["code"] == "cancelled"
    assert not calls
    assert components.install(names, lambda *_: True, lambda: True)["code"] == "timeout"
    assert calls == ["OpenJS.NodeJS.LTS", "Microsoft.DotNet.SDK.10"]


def test_language_tooling_uses_fixed_packages_and_no_install_scripts(tmp_path, monkeypatch):
    binary = tmp_path / "node.exe"
    cli = tmp_path / "node_modules/npm/bin/npm-cli.js"
    cli.parent.mkdir(parents=True)
    cli.touch()
    monkeypatch.setattr(components, "resolve_tool_binary", lambda tool, **kw: tmp_path / (tool + ".exe"))
    command = components.installation_command(components.PACKAGES["tsc"], None, tmp_path)
    assert command[:2] == [str(binary), str(cli)]
    assert "--ignore-scripts" in command and command[-1] == "typescript"
    command = components.installation_command(components.PACKAGES["pytest"], None, tmp_path)
    assert "--only-binary=:all:" in command and "--user" in command and command[-1] == "pytest"
    assert list(declared_tools("REQUIRED_TOOLS: pytest, TypeScript")) == ["python", "pytest", "node", "tsc"]


def test_missing_test_tool_requires_specific_diagnostic():
    from worker.quality_gate import missing_check_tool
    assert missing_check_tool("npm run build", "vite: not found") is None
    assert missing_check_tool("python -m pytest", "No module named pytest") == "pytest"
    assert missing_check_tool("tsc --noEmit", "'tsc' is not recognized as an internal") == "tsc"
    assert missing_check_tool("npm test", "Access denied") is None


def test_late_tool_pause_survives_snapshot_and_recheck(monkeypatch):
    from backend.api import projects
    from backend.core.orchestrator import Runtime
    from unittest.mock import Mock
    engine = Orchestrator()
    engine.status = AsyncMock()
    engine.notify_project_telegram = Mock(return_value=None)
    engine.background_reply = Mock()
    monkeypatch.setattr(projects, "project_agents", AsyncMock(return_value=[]))
    monkeypatch.setattr(projects, "required_slots", AsyncMock(return_value=[]))
    monkeypatch.setattr(projects, "saved_tool_paths", AsyncMock(return_value={}))
    monkeypatch.setattr("backend.core.orchestrator.resolve_tool_binary", lambda *args: None)

    async def run():
        runtime = Runtime(recovery={"phase": "turn"})
        assert await engine.pause_for_tool(17, runtime, "Не найден компонент: cmake.") == "paused"
        state = engine.status.await_args.kwargs["turn_state"]
        project = SimpleNamespace(id=17, plan_content="REQUIRED_TOOLS: none", status="paused", turn_state=state)
        check = await projects.project_preflight(project, None)
        assert not check["ready"]
        assert check["component_pause"] == runtime.recovery["component_pause"]
        assert [r["tool"] for r in check["tools"] if not r.get("optional")] == ["cmake"]
        runtime.recovery["in_flight"] = "generation"
        await engine.pause_for_tool(17, runtime, "Не найден компонент: cmake.")
        assert "component_pause" not in runtime.recovery

    asyncio.run(run())


def test_preflight_recognizes_old_and_new_build_pauses(monkeypatch):
    from backend.api import projects
    monkeypatch.setattr(projects, "project_agents", AsyncMock(return_value=[]))
    monkeypatch.setattr(projects, "required_slots", AsyncMock(return_value=[]))
    monkeypatch.setattr(projects, "saved_tool_paths", AsyncMock(return_value={}))
    monkeypatch.setattr(projects, "environment_preflight", lambda *a: {"ready": True, "tools": [{"tool": "git"}]})

    async def run():
        data = {"pause_code": "verification_not_run", "pause_reason": "dotnet build: Сборка не разрешена."}
        project = SimpleNamespace(id=7, plan_content="", status="paused", turn_state={"recovery": data})
        assert (await projects.project_preflight(project, None))["build_approval_required"]
        data["pause_reason"] = "SQL: Ручная проверка SQL не подтверждена"
        assert "build_approval_required" not in await projects.project_preflight(project, None)
        data["awaiting_dotnet"] = True
        assert (await projects.project_preflight(project, None))["build_approval_required"]
        data["in_flight"] = "verification"
        check = await projects.project_preflight(project, None)
        assert check["uncertain"] and "build_approval_required" not in check
    asyncio.run(run())

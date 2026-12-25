"""Offline Desktop fixtures. Only the Windows template test calls dotnet."""
import asyncio
import json
import os
import shutil
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from openai import APIStatusError
from dulwich.repo import Repo
from openai.types.chat import ChatCompletion

from backend.core import orchestrator as core
from backend.database.models import User
from backend.services.project_workspace import write_manifest
from worker.adapters import api_adapter
from worker.adapters.api_adapter import run_agent_command
from worker.git_bridge import GitBridge, WorkspaceConflict
from worker.git_embedded import tree_files


PROJECT = "src/Demo/Demo.csproj"
APP = "src/Demo/App.xaml.cs"
CACHE = "src/Demo/obj/project.assets.json"


def call(name, **args):
    return {"id": f"tool_{name}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


def write(path, content):
    return call("write_file", path=path, content=content)


def command():
    return call("run_command", command="dotnet new wpf -o src/Demo")


async def scaffold(workspace, command, **kwargs):
    assert command == "dotnet new wpf -o src/Demo"
    for path, data in [(APP, "class App {}"), (PROJECT, "<Project />"),
                       (CACHE, "{}"), ("Demo.sln", "demo")]:
        target = workspace / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data.encode())
    return "Exit code 0\nOK"


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    engine = core.Orchestrator()
    project = core.Project(id=17, owner_id=1, name="Demo", workspace_path=str(tmp_path),
                           status="running", spec_content="Создать проект",
                           plan_content="- [loomis] @Builder | - | Подготовить каркас проекта\n"
                                        "- [loomis] @Builder | - | Добавить логику приложения",
                           auto_commit=True, target_commit_count=2, commit_mode="exact_count")
    agent = core.AgentConfig(project_id=17, name="Builder", provider="openai_api",
                             model="local", settings={}, traffic_state="waiting")
    engine.require_plan = Mock()
    for name in ("traffic", "save_turn", "notify", "status", "message", "announce_review",
                 "save_commit_state", "publish_github_step", "prompt_history", "spec_images"):
        setattr(engine, name, AsyncMock(return_value=[]))
    monkeypatch.setattr(core, "verify_workspace", AsyncMock(return_value=("local", None)))
    monkeypatch.setattr(core.manager, "publish_status", AsyncMock())
    monkeypatch.setattr(core.manager, "broadcast", AsyncMock())
    monkeypatch.setattr(api_adapter, "run_agent_command", scaffold)
    bridge = GitBridge(tmp_path, project.id)
    runtime = engine.runtime(project.id)
    script = []

    @asynccontextmanager
    async def transport():
        async def respond(**kwargs):
            item = script.pop(0)
            if callable(item):
                item = item()
            if isinstance(item, BaseException):
                raise item
            tool = isinstance(item, dict)
            return ChatCompletion.model_validate({
                "id": "test", "created": 0, "model": "offline", "object": "chat.completion",
                "choices": [{"index": 0, "finish_reason": "tool_calls" if tool else "stop",
                             "message": {"role": "assistant", "content": None if tool else item,
                                         "tool_calls": [item] if tool else []}}],
            })
        yield respond

    local = api_adapter.ApiAgent("test", "https://example.invalid")
    monkeypatch.setattr(local, "_completion", transport)
    monkeypatch.setattr(core, "build_agent", lambda *args, **kwargs: local)

    async def start(manifest_first=True):
        async with core.async_session_factory() as session:
            session.add_all([User(id=1), project, agent])
            await session.commit()
        if not manifest_first:
            await bridge.initialize()
        write_manifest(tmp_path.resolve(), project)
        await engine.begin_turn(project, runtime, "turn")
        assert await bridge.head() == ""

    async def run(*actions):
        script[:] = [*actions, "Сделано: подготовлен каркас.\nCOMMIT_MSG: feat: добавлен каркас проекта"]
        await engine.turn(project, [agent], runtime)

    return SimpleNamespace(engine=engine, project=project, agent=agent, bridge=bridge, tmp_path=tmp_path,
                           runtime=runtime, script=script, start=start, run=run)


@pytest.mark.parametrize("embedded", [False, True])
@pytest.mark.parametrize("kind", ["manifest", "git-first", "app", "project"])
def test_first_step(desktop, monkeypatch, kind, embedded):
    d = desktop
    if embedded:
        monkeypatch.setattr(GitBridge, "system_git", AsyncMock(return_value=None))

    async def run():
        await d.start(kind != "git-first")
        path = {"app": APP, "project": PROJECT}.get(kind, ".gitignore")
        if path == ".gitignore":
            await d.run(write(path, "obj/\nbin/\n"))
        else:
            await d.run(command(), call("edit_file", path=path,
                                        old_text="App" if path == APP else "Project",
                                        new_text="App2" if path == APP else "Project Sdk='Example'"))
        assert await d.bridge.head(), d.engine.status.call_args
        with Repo(d.tmp_path) as repo:
            assert not repo[repo.head()].parents
            files = tree_files(repo, "HEAD")
            expected = {path} if path == ".gitignore" else {PROJECT, APP, "Demo.sln"}
            assert set(files) == expected
            actual = (d.tmp_path / path).read_bytes()
            assert repo[files[path][1].encode()].data == actual
            expected_bytes = {APP: b"class App2 {}", PROJECT: b"<Project Sdk='Example' />"}
            assert actual == expected_bytes.get(path, b"obj/\nbin/\n")
        assert d.runtime.plan_step == 1
        assert not d.runtime.pending_files
    asyncio.run(run())


@pytest.mark.parametrize("allow", [False, True])
@pytest.mark.parametrize("command", ["dotnet build", "sqlcmd -i database/stock.sql"])
def test_step_by_step_api_command_consent(desktop, monkeypatch, command, allow):
    from worker.adapters import build_agent

    d = desktop
    d.project.autonomy_mode = "step_by_step"
    original = core.build_agent
    runner = AsyncMock(return_value="Exit code 0\nOK")
    monkeypatch.setattr(api_adapter, "run_agent_command", runner)

    def local(provider, model, settings, approval, **options):
        agent = build_agent(provider, model, settings, approval, **options)
        agent._completion = original()._completion
        return agent

    async def decision(project_id, text):
        assert not runner.await_count
        assert command in text
        return allow

    monkeypatch.setattr(core, "build_agent", local)
    d.engine.request_approval = AsyncMock(side_effect=decision)

    async def run():
        await d.start()
        attempt = d.run(write("Product.cs", "class Product {}"), call("run_command", command=command))
        if allow:
            await attempt
            assert await d.bridge.head()
        else:
            with pytest.raises(core.ToolBlocked, match="не разрешена"):
                await attempt
            assert not await d.bridge.head()
        assert (d.tmp_path / "Product.cs").read_bytes() == b"class Product {}"
        assert runner.await_count == int(allow)
        d.engine.request_approval.assert_awaited_once()

    asyncio.run(run())


def assert_conflict(d, path):
    pause = d.engine.status.await_args.kwargs
    assert pause["pause_code"] == "workspace_conflict"
    assert path in pause["pause_reason"]
    assert d.runtime.plan_step == 0
    assert not d.runtime.ready.is_set()
    return pause["pause_reason"]


@pytest.mark.parametrize("kind", ["untracked", "looks-generated", "staged", "during", "command", "late"])
def test_protect_user_input(desktop, kind, monkeypatch):
    d = desktop

    async def run():
        name = PROJECT if kind == "command" else ".gitignore"
        path = d.tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        mine = b".loomis/\n" if kind == "looks-generated" else b"user content\n"
        if kind in {"untracked", "looks-generated", "staged"}:
            path.write_bytes(mine)
        await d.start()
        if kind == "staged":
            path.write_bytes(b"keep staged")
            await d.bridge.git("add", "--", name)
            path.write_bytes(mine)
        if kind == "command":
            async def concurrent(private, command, **options):
                await scaffold(private, command)
                path.write_bytes(mine)
                return "Exit code 0\n"
            monkeypatch.setattr(api_adapter, "run_agent_command", concurrent)
        if kind == "late":
            commit = GitBridge.commit

            async def intervening(bridge, *args, **kwargs):
                path.write_bytes(mine)
                return await commit(bridge, *args, **kwargs)
            monkeypatch.setattr(GitBridge, "commit", intervening)

        def second_write():
            if kind == "during":
                path.write_bytes(mine)
            return write(name, "new rule\n")

        await d.run(*([command()] if kind == "command" else [write(name, "first\n"), second_write]))
        reason = assert_conflict(d, name)
        assert not await d.bridge.head()
        assert path.read_bytes() == mine
        if kind == "staged":
            assert await d.bridge.git("show", ":" + name) == "keep staged"
        if kind != "late":
            [saved] = (d.tmp_path / ".git").glob("loomis-conflict-*")
            assert str(saved) in reason
            assert (saved / name).read_bytes() == (b"<Project />" if kind == "command" else b"new rule\n")
        assert not (d.tmp_path / "Demo.sln").exists()
    asyncio.run(run())


def test_unrelated_files_never_enter_first_commit(desktop):
    d = desktop

    async def run():
        await d.start()
        neighbor = d.tmp_path / "notes.md"
        neighbor.write_bytes(b"staged")
        await d.bridge.git("add", "--", "notes.md")
        neighbor.write_bytes(b"working")

        def during():
            (d.tmp_path / "outside.txt").write_bytes(b"created during agent call")
            return write(".gitignore", "bin/\nobj/\n")

        await d.run(command(), during)
        with Repo(d.tmp_path) as repo:
            assert set(tree_files(repo, "HEAD")) == {APP, PROJECT, "Demo.sln", ".gitignore"}
        assert await d.bridge.git("show", ":notes.md") == "staged"
        assert neighbor.read_bytes() == b"working"
        assert (d.tmp_path / "outside.txt").read_bytes() == b"created during agent call"
    asyncio.run(run())


@pytest.mark.parametrize("change", ["none", "user", "head", "unrelated"])
def test_pause_after_command_and_resume(desktop, change):
    d = desktop

    async def run():
        await d.start()

        def stop():
            d.runtime.cancelled.set()
            return asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            await d.run(command(), stop)
        assert set(d.runtime.pending_files) == {PROJECT, APP, "Demo.sln"}
        assert not await d.bridge.head()
        snapshot = json.loads(json.dumps(d.runtime.snapshot()))
        resumed = core.Runtime()
        resumed.restore(core.Project(turn_state=snapshot))
        d.runtime = resumed
        d.engine.runtimes[d.project.id] = resumed
        d.engine.wake = Mock()
        d.engine.require_plan = Mock(return_value="local")
        d.project.status = "paused"
        project = d.tmp_path / PROJECT
        assert project.read_bytes() == b"<Project />"
        if change == "head":
            await d.bridge.git("add", "--", PROJECT)
            await d.bridge.git("commit", "-m", "manual first commit")
        elif change == "user":
            project.write_bytes(b"user changed before resume")
        elif change == "unrelated":
            (d.tmp_path / "user.txt").write_bytes(b"keep")
        before, head = project.read_bytes(), await d.bridge.head()
        if change in {"head", "user"}:
            with pytest.raises(WorkspaceConflict):
                await d.engine.resume_turn(d.project, [d.agent], resumed)
            assert_conflict(d, "HEAD" if change == "head" else PROJECT)
            d.engine.wake.assert_not_called()
            assert project.read_bytes() == before and await d.bridge.head() == head
            assert (d.tmp_path / APP).read_bytes() == b"class App {}"
            return
        assert await d.engine.resume_turn(d.project, [d.agent], resumed) == "running"
        assert project.read_bytes() == before
        d.project.status = "running"
        d.script[:] = [call("edit_file", path=PROJECT, old_text="Project", new_text="Updated"),
                       "Сделано: обновлён проект."]
        await d.engine.turn(d.project, [d.agent], resumed)
        assert project.read_bytes() == b"<Updated />"
        with Repo(d.tmp_path) as repo:
            assert set(tree_files(repo, "HEAD")) == {PROJECT, APP, "Demo.sln"}
        if change == "unrelated":
            assert (d.tmp_path / "user.txt").read_bytes() == b"keep"
        assert resumed.plan_step == 1
    asyncio.run(run())


def test_unrelated_first_commit_is_not_rolled_back(desktop):
    d = desktop

    async def run():
        await d.start()
        (d.tmp_path / "user.txt").write_text("keep")
        await d.bridge.git("add", "--", "user.txt")
        await d.bridge.git("commit", "-m", "manual first commit")
        head = await d.bridge.head()
        with pytest.raises(WorkspaceConflict, match="HEAD"):
            await d.engine.restore_checkpoint(d.project, d.runtime)
        assert await d.bridge.head() == head
        assert (d.tmp_path / "user.txt").read_text() == "keep"
    asyncio.run(run())


def test_command_then_other_executor_edits_same_step(desktop):
    d = desktop

    async def run():
        await d.start(False)
        other = core.AgentConfig(project_id=d.project.id, name="Next", provider="openai_api",
                                 model="local2", settings={}, traffic_state="waiting")
        async with core.async_session_factory() as session:
            session.add(other)
            await session.commit()
        d.project.failover_mode = "auto"
        agents = [d.agent, other]
        d.engine.rank_successors = AsyncMock(return_value=[other])
        d.script[:] = [command(), RuntimeError("local test interruption")]
        await d.engine.turn(d.project, agents, d.runtime)
        assert d.runtime.handoff[0] == other.id
        assert d.runtime.handoff[1].startswith("HANDOFF_PACKET")
        assert await d.bridge.head() == ""
        assert (d.tmp_path / PROJECT).read_bytes() == b"<Project />"
        d.script[:] = [call("edit_file", path=PROJECT, old_text="Project", new_text="Updated"),
                       write(".gitignore", "obj/\n"), "Сделано: подготовлен проект."]
        await d.engine.turn(d.project, agents, d.runtime)
        assert await d.bridge.head(), d.engine.status.await_args
        assert (d.tmp_path / PROJECT).read_bytes() == b"<Updated />"
        with Repo(d.tmp_path) as repo:
            assert set(tree_files(repo, "HEAD")) == {APP, PROJECT, "Demo.sln", ".gitignore"}
    asyncio.run(run())


def test_real_local_command_and_subsequent_edit(desktop, monkeypatch):
    d = desktop
    monkeypatch.setattr(api_adapter, "run_agent_command", run_agent_command)

    async def run():
        script = d.tmp_path / "generate.py"
        script.write_text("from pathlib import Path\nPath('demo.txt').write_bytes(b'one')\n")
        await d.start()
        await d.run(call("run_command", command="python generate.py"),
                    call("edit_file", path="demo.txt", old_text="one", new_text="two"))
        assert (d.tmp_path / "demo.txt").read_bytes() == b"two"
        with Repo(d.tmp_path) as repo:
            assert set(tree_files(repo, "HEAD")) == {"demo.txt"}
        assert script.exists()
    asyncio.run(run())


@pytest.mark.parametrize("when", ["before", "during", "clean", "at-move", "during-add"])
def test_tracked_file_race(desktop, monkeypatch, when):
    d = desktop

    async def run():
        await d.start()
        name = "app.txt"
        path = d.tmp_path / name
        path.write_bytes(b"base")
        await d.bridge.git("add", "--", name)
        await d.bridge.git("commit", "-m", "existing")
        previous = await d.bridge.head()
        if when == "before":
            path.write_bytes(b"mine")
        d.runtime.recovery = None
        await d.engine.begin_turn(d.project, d.runtime, "turn")
        stamp = path.stat().st_mtime_ns

        def intervene():
            if when == "during":
                path.write_bytes(b"mine")
                os.utime(path, ns=(stamp, stamp))
            return write(name, "edit")

        if when == "at-move":
            original = type(path).rename

            def concurrent_save(src, dst):
                if src == path:
                    path.write_bytes(b"mine")
                return original(src, dst)
            monkeypatch.setattr(type(path), "rename", concurrent_save)
        if when == "during-add":
            original_results = GitBridge.step_results

            async def save_before_capture(bridge, *args):
                path.write_bytes(b"mine")
                return await original_results(bridge, *args)
            monkeypatch.setattr(GitBridge, "step_results", save_before_capture)
        await d.run(write(name, "first"), intervene)
        if when == "clean":
            assert await d.bridge.head() != previous
            assert await d.bridge.git("show", "HEAD:app.txt") == "edit"
        else:
            assert_conflict(d, name)
            assert path.read_bytes() == b"mine"
            assert await d.bridge.head() == previous
            assert await d.bridge.git("show", ":app.txt") == "base"
        assert not list(d.tmp_path.glob(".loomis-save-*"))
    asyncio.run(run())


def test_stop_during_publication_waits_for_receipt(desktop, monkeypatch):
    from worker import step_workspace

    d = desktop
    original = step_workspace.install
    started, release = threading.Event(), threading.Event()

    def hold(*args):
        started.set()
        assert release.wait(10)
        original(*args)

    monkeypatch.setattr(step_workspace, "install", hold)

    async def run():
        await d.start()
        task = asyncio.create_task(d.run(command()))
        assert await asyncio.to_thread(started.wait, 10)
        d.runtime.cancelled.set()
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert set(d.runtime.pending_files) == {PROJECT, APP, "Demo.sln"}
        assert (d.tmp_path / PROJECT).read_bytes() == b"<Project />"
        assert not await d.bridge.head()
    asyncio.run(run())


@pytest.mark.skipif(os.name != "nt", reason="Windows directory sharing semantics")
def test_windows_step_cleanup_after_publication(desktop, monkeypatch):
    import win32con
    import win32file
    from worker import step_workspace

    original = step_workspace.install
    children = []

    def install(root, private, *args):
        original(root, private, *args)
        # Simulate a child still holding the scratch directory just after a command.
        handle = win32file.CreateFile(
            str(private), win32con.GENERIC_READ, win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE,
            None, win32con.OPEN_EXISTING, win32con.FILE_FLAG_BACKUP_SEMANTICS, None,
        )
        release = threading.Timer(1, handle.Close)
        children.append((private, release))
        release.start()

    monkeypatch.setattr(step_workspace, "install", install)

    async def run():
        await desktop.start()
        await desktop.run(write("Product.cs", "class Product {}"))
        assert await desktop.bridge.head(), desktop.engine.status.call_args
        assert (desktop.tmp_path / "Product.cs").read_bytes() == b"class Product {}"
        assert len(children) == 1 and not children[0][0].exists()

    try:
        asyncio.run(run())
    finally:
        for _, release in children:
            release.join()


@pytest.mark.skipif(os.name != "nt" or not shutil.which("dotnet"), reason="Requires Windows with .NET SDK")
def test_windows_wpf_template_without_restore(desktop, monkeypatch):
    d = desktop
    monkeypatch.setattr(api_adapter, "run_agent_command", run_agent_command)
    monkeypatch.setenv("DOTNET_CLI_TELEMETRY_OPTOUT", "1")
    monkeypatch.setenv("DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE", "1")
    monkeypatch.setenv("DOTNET_CLI_HOME", str(d.tmp_path.parent / "sdk-home"))

    async def run():
        await d.start()
        await d.run(call("run_command", command="dotnet new wpf --no-restore -o src/Demo"),
                    call("edit_file", path=PROJECT, old_text="</Project>", new_text="<!-- local -->\n</Project>"),
                    write(".gitignore", "bin/\nobj/\n"))
        assert b"<!-- local -->" in (d.tmp_path / PROJECT).read_bytes()
        with Repo(d.tmp_path) as repo:
            files = tree_files(repo, "HEAD")
            assert {APP, PROJECT, ".gitignore"} <= files.keys()
            assert not any("/obj/" in path or "/bin/" in path for path in files)
    asyncio.run(run())


def test_sql_pause_persists_receipt_and_resumes_from_sqlite(desktop, monkeypatch):
    d = desktop
    # Exercise the actual state and manifest writers, still using pytest's
    # temporary SQLite database, project folder and local transport.
    del d.engine.status, d.engine.save_turn
    d.engine.wake = Mock()
    d.engine.require_plan = Mock(return_value="local")
    d.engine.notify_project_telegram = AsyncMock()
    d.project.approved_plan_digest = "local"

    async def commands(directory, command, **options):
        if command.startswith("sqlcmd"):
            api_adapter.check_sqlcmd(1, "Sqlcmd: Login timeout expired")
        return await scaffold(directory, command)

    monkeypatch.setattr(api_adapter, "run_agent_command", commands)

    async def run():
        await d.start()
        with pytest.raises(core.ToolBlocked) as error:
            await d.run(command(), call("run_command", command="sqlcmd -Q SELECT"))
        await d.engine.pause_for_tool(d.project.id, d.runtime, str(error.value))
        row, agents = await d.engine.load(d.project.id)
        assert row.status == "paused"
        assert row.turn_state["recovery"]["pause_code"] == "tool_blocked"
        assert "SQL Server" in row.turn_state["recovery"]["pause_reason"]
        assert set(row.turn_state["pending_files"]) == {PROJECT, APP, "Demo.sln"}
        assert not (d.tmp_path / ".gitignore").exists()
        restored = core.Runtime()
        restored.restore(row)
        d.engine.runtimes[row.id] = restored
        await d.engine.resume_turn(row, agents, restored)
        row, agents = await d.engine.load(d.project.id)
        assert row.status == "running"
        d.script[:] = [write(".gitignore", "obj/\n"), write(PROJECT, "<Updated />"), "Сделано: готово."]
        await d.engine.turn(row, agents, restored)
        assert (d.tmp_path / PROJECT).read_bytes() == b"<Updated />"
        with Repo(d.tmp_path) as repo:
            assert set(tree_files(repo, "HEAD")) == {APP, PROJECT, "Demo.sln", ".gitignore"}
    asyncio.run(run())


@pytest.mark.parametrize("concurrent", [False, True])
def test_local_cli_retry_preserves_command_output(desktop, monkeypatch, concurrent):
    d = desktop
    d.agent.provider = "cli"
    attempts = []

    async def execute(prompt, directory, timeout):
        attempts.append(directory)
        if len(attempts) == 1:
            await scaffold(directory, "dotnet new wpf -o src/Demo")
            # Only an explicit zero-cost rejection permits S62 to retry.
            return core.AgentResult("rate_limit", "HTTP 429", usage=core.TokenUsage())
        assert (directory / PROJECT).read_bytes() == b"<Project />"
        (directory / PROJECT).write_bytes(b"<Updated />")
        return core.AgentResult("success", "Сделано: подготовлен каркас проекта.")

    async def retry(*args):
        if concurrent:
            (d.tmp_path / PROJECT).write_bytes(b"edited during retry delay")

    d.engine.retry_notice = retry
    monkeypatch.setattr(core, "build_agent", lambda *a, **k: SimpleNamespace(execute_task=execute))

    async def run():
        await d.start()
        await d.run()
        assert (d.tmp_path / APP).read_bytes() == b"class App {}"
        if concurrent:
            assert_conflict(d, PROJECT)
            assert not await d.bridge.head()
            assert (d.tmp_path / PROJECT).read_bytes() == b"edited during retry delay"
            assert len(attempts) == 1
        else:
            assert len(attempts) == 2
            assert await d.bridge.head(), d.engine.status.await_args
            assert (d.tmp_path / PROJECT).read_bytes() == b"<Updated />"
            with Repo(d.tmp_path) as repo:
                assert set(tree_files(repo, "HEAD")) == {APP, PROJECT, "Demo.sln"}
    asyncio.run(run())


@pytest.mark.parametrize("concurrent", [False, True])
def test_cli_unknown_outcome_preserves_guidance_and_scaffold(desktop, monkeypatch, concurrent):
    """S62 must not replay an uncertain CLI call, even after local writes."""
    d = desktop
    d.agent.provider = "cli"
    prompts = []
    notice = d.engine.retry_notice = AsyncMock()
    note = "keep the main window unchanged"
    monkeypatch.setattr(core.guidance, "for_step", AsyncMock(return_value=([37], "\n" + note)))

    async def execute(prompt, directory, timeout):
        prompts.append(prompt)
        if len(prompts) == 1:
            await scaffold(directory, "dotnet new wpf -o src/Demo")
            return core.AgentResult("transient_error", "HTTP 524")
        assert (directory / PROJECT).read_bytes() == b"<Project />"
        (directory / PROJECT).write_bytes(b"<Updated />")
        return core.AgentResult("success", "Сделано: подготовлен каркас проекта.")

    monkeypatch.setattr(core, "build_agent", lambda *a, **k: SimpleNamespace(execute_task=execute))

    async def run():
        await d.start()
        await d.run()
        assert len(prompts) == 1 and note in prompts[0]
        notice.assert_not_awaited()
        status = d.engine.status.await_args.kwargs
        assert status["pause_code"] == "provider_outcome_unknown"
        assert not await d.bridge.head()
        assert set(d.runtime.pending_files) == {PROJECT, APP, "Demo.sln"}
        assert not any(c.kwargs.get("guidance_ids") for c in d.engine.save_turn.await_args_list)
        source = d.tmp_path / PROJECT
        assert source.read_bytes() == b"<Project />"
        restored = core.Runtime()
        restored.restore(core.Project(turn_state=json.loads(json.dumps(status["turn_state"]))))
        d.engine.runtimes[d.project.id] = d.runtime = restored
        d.engine.wake = Mock()
        d.engine.require_plan = Mock(return_value="local")
        d.project.status = "paused"
        if concurrent:
            source.write_bytes(b"edited by user")
            with pytest.raises(WorkspaceConflict):
                await d.engine.resume_turn(d.project, [d.agent], restored)
            assert_conflict(d, PROJECT)
            assert source.read_bytes() == b"edited by user"
            assert len(prompts) == 1 and not await d.bridge.head()
            d.engine.wake.assert_not_called()
            return
        assert await d.engine.resume_turn(d.project, [d.agent], restored) == "running"
        d.project.status = "running"
        await d.engine.turn(d.project, [d.agent], restored)
        assert len(prompts) == 2 and note in prompts[-1]
        assert [c.kwargs["guidance_ids"] for c in d.engine.save_turn.await_args_list
                if c.kwargs.get("guidance_ids")] == [[37]]
        assert await d.bridge.head() and source.read_bytes() == b"<Updated />"
        with Repo(d.tmp_path) as repo:
            assert set(tree_files(repo, "HEAD")) == {APP, PROJECT, "Demo.sln"}
    asyncio.run(run())


@pytest.mark.parametrize("case", ["auto", "manual", "alone", "partial", "ambiguous", "exhausted", "cooldown", "third"])
def test_unrouted_model_on_first_step(desktop, case):
    d = desktop
    body = {"error": {"message": "No channel is available for model local in group default right now."}}
    if case == "ambiguous":
        body["usage"] = {"total_tokens": 12}
    response = httpx.Response(503, request=httpx.Request("POST", "https://example.invalid"),
                              json=body, headers={"Retry-After": "75"})
    error = APIStatusError("unavailable", response=response, body=body)

    async def run():
        d.project.failover_mode = "manual" if case == "manual" else "auto"
        await d.start(False)
        d.runtime.ready.set()
        agents = [d.agent]
        if case != "alone":
            other = core.AgentConfig(project_id=17, name="Second", provider="openai_api",
                                     model="reserve", settings={}, traffic_state="waiting")
            async with core.async_session_factory() as session:
                session.add(other)
                await session.commit()
            agents.append(other)
            if case == "third":
                third = core.AgentConfig(project_id=17, name="Third", provider="openai_api",
                                         model="third", settings={}, traffic_state="waiting")
                async with core.async_session_factory() as session:
                    session.add(third)
                    await session.commit()
                agents.append(third)
        d.engine.rank_successors = AsyncMock(side_effect=lambda _, items, __: items)
        d.engine.pause_for_approval = AsyncMock()
        d.script[:] = ([write("README.md", "draft\n")] if case == "partial" else []) + [error]
        if case == "cooldown":
            d.agent.cooldown_until = core.datetime.now(core.timezone.utc) + core.timedelta(seconds=60)
            d.agent.last_error = core.CHANNEL_UNAVAILABLE
            d.script.clear()
        await d.engine.turn(d.project, agents, d.runtime)
        assert not d.script and d.runtime.plan_step == 0 and not await d.bridge.head()
        if case in {"partial", "ambiguous"}:
            assert d.engine.status.await_args.kwargs["pause_code"] == "provider_outcome_unknown"
            d.engine.rank_successors.assert_not_awaited()
            if case == "partial":
                assert (d.tmp_path / "README.md").read_bytes() == b"draft\n"
            return
        if case == "alone":
            assert d.engine.status.await_args.kwargs["pause_code"] == "failover_unavailable"
            assert not d.runtime.ready.is_set()
            return
        assert d.runtime.handoff[0] == other.id
        assert d.runtime.recovery["failed_agents"] == [d.agent.id]
        if case == "manual":
            d.engine.pause_for_approval.assert_awaited_once()
            assert "@Second" in d.runtime.pending_failover
            return
        d.engine.pause_for_approval.assert_not_awaited()
        assert d.runtime.ready.is_set()
        if case == "third":
            d.script[:] = [error]
            await d.engine.turn(d.project, agents, d.runtime)
            assert d.runtime.handoff[0] == third.id
            assert d.runtime.recovery["failed_agents"] == [d.agent.id, other.id]
        d.script[:] = [error] if case == "exhausted" else [write("README.md", "ok\n"), "Сделано: готово."]
        await d.engine.turn(d.project, agents, d.runtime)
        assert not d.script
        if case == "exhausted":
            assert not d.runtime.ready.is_set()
            assert d.runtime.recovery["failed_agents"] == [d.agent.id, other.id]
            assert d.engine.status.await_args.kwargs["pause_code"] == "failover_unavailable"
        else:
            assert (d.tmp_path / "README.md").read_bytes() == b"ok\n"
            assert d.runtime.plan_step == 1 and await d.bridge.head()

    asyncio.run(run())


def test_progress_on_six_files_preserves_exact_commit_count(desktop):
    d = desktop

    async def run():
        await d.start(False)
        actions = []
        files = {f"src/Data/File{i}.cs": "// demo\n" * lines
                 for i, lines in enumerate([84, 272, 36, 38, 149, 41])}
        for path, content in files.items():
            actions.extend([write(path, content), "STEP_CONTINUE: Сверить слой данных"])
        await d.run(*actions)
        assert not d.script and d.runtime.plan_step == 1, d.engine.status.await_args
        with Repo(d.tmp_path) as repo:
            assert set(tree_files(repo, "HEAD")) == set(files)
            assert not repo[repo.head()].parents
        for path, content in files.items():
            assert (d.tmp_path / path).read_text() == content
    asyncio.run(run())


def test_replayed_versions_do_not_extend_step():
    data = {}
    assert core.continuation_limit(data, ["v1", "v2"]) > 3
    assert core.continuation_limit(data, None) > 3
    assert core.continuation_limit(data, None) == 3
    assert core.continuation_limit(data, ["v2"]) == 3
    assert core.continuation_limit(data, ["v2", "v1"]) == 3


@pytest.mark.parametrize(("finish", "sequential"), [(True, False), (False, False), (True, True)])
def test_limit_hands_off_same_checkpoint_and_does_not_cycle(desktop, finish, sequential):
    d = desktop

    async def run():
        if sequential:
            d.project.commit_mode = "sequential"
        d.project.plan_content = d.project.plan_content.replace("| - |", "| README.md |", 1)
        await d.start(False)
        d.runtime.ready.set()
        others = [core.AgentConfig(project_id=17, name=name, provider="openai_api",
                                   model=name, settings={}, traffic_state="waiting")
                  for name in ("Second", "Third", "Fourth")]
        async with core.async_session_factory() as session:
            session.add_all(others)
            await session.commit()
        d.project.failover_mode = "auto"
        agents = [d.agent, *others]
        d.engine.rank_successors = AsyncMock(side_effect=lambda _, items, __: items)
        remaining = float("inf")
        attempted = []
        for n in range(3):
            d.script[:] = ([write("README.md", "Draft\n")] if not n else []) + [
                "STEP_CONTINUE: Проверить раздел запуска"] * 4
            if n and finish:
                d.script[-1] = "Сделано: проверен раздел запуска."
            await d.engine.turn(d.project, agents, d.runtime)
            assert not d.script, d.engine.status.await_args
            assert (d.tmp_path / "README.md").read_bytes() == b"Draft\n"
            if n and finish:
                assert await d.bridge.head() and d.runtime.plan_step == 1, d.engine.status.await_args
                return
            assert bool(await d.bridge.head()) == sequential
            state = d.runtime.recovery
            assert 0 < state["remaining_seconds"] < remaining
            remaining = state["remaining_seconds"]
            attempted.append(state["failed_agents"][-1])
            if n < 2:
                assert d.runtime.ready.is_set() and d.runtime.continuations == 0
                assert d.runtime.handoff[0] not in attempted
                assert "Проверить раздел запуска" in d.runtime.handoff[1]
        assert len(set(attempted)) == 3
        assert not d.runtime.ready.is_set()
        assert d.engine.status.await_args.kwargs["pause_code"] == "failover_unavailable"
        assert "предел передач" in d.engine.message.await_args.args[4]
    asyncio.run(run())


def test_missing_owner_input_preserves_work_and_does_not_switch(desktop):
    d = desktop

    async def run():
        await d.start(False)
        await d.run(write("README.md", "Draft\n"), "LOOMIS_BLOCKED: [input] Укажите автора.")
        assert d.engine.status.await_args.kwargs["pause_code"] == "input_required"
        assert "Укажите автора" in d.engine.status.await_args.kwargs["pause_reason"]
        assert not d.runtime.ready.is_set() and not await d.bridge.head()
        assert "README.md" in d.runtime.pending_files
        await d.engine.restore_checkpoint(d.project, d.runtime)
        assert (d.tmp_path / "README.md").read_bytes() == b"Draft\n"
        d.runtime.ready.set()
        await d.run(call("edit_file", path="README.md", old_text="Draft", new_text="Author: Demo"))
        assert await d.bridge.head(), d.engine.status.await_args
        assert (d.tmp_path / "README.md").read_bytes() == b"Author: Demo\n"
    asyncio.run(run())

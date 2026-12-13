import asyncio
import json
import shutil
from unittest.mock import AsyncMock, Mock
from zipfile import ZipFile

import pytest
from dulwich import porcelain
from dulwich.repo import Repo

from backend.bot.delivery import archive_workspace
from backend.core import orchestrator as module
from backend.database.models import User
from worker.adapters.api_adapter import run_file_tool
from worker.git_bridge import GitBridge, WorkspaceConflict
from worker.git_embedded import index_files, tree_files


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr("worker.git_bridge.preflight_check_tool", AsyncMock())
    root = tmp_path / "repo"
    root.mkdir()
    with porcelain.init(root) as repo:
        for name in ("README.md", "app.py", "check_balance.py", "PLAN.md", "partial.txt", "staged.txt"):
            (root / name).write_bytes(b"original\n")
        (root / ".gitignore").write_bytes(b"out.txt\n")
        repo.get_worktree().stage([p.name for p in root.iterdir() if p.is_file()])
        ident = b"Loomis Test <test@example.invalid>"
        porcelain.commit(repo, message=b"initial", author=ident, committer=ident)
        for name in ("partial.txt", "staged.txt"):
            (root / name).write_bytes(b"index\n")
        repo.get_worktree().stage(["partial.txt", "staged.txt"])
        for name in ("partial.txt", "draft-notes.md", "out.txt", "check_user.py", "README.md"):
            (root / name).write_bytes(b"local\n")
    return root


def local_state(root):
    with Repo(root) as repo:
        index = index_files(repo)
        index.pop("app.py")
        status = porcelain.status(repo, ignored=True, untracked_files="all")
        files = {p.name: p.read_bytes() for p in root.iterdir() if p.is_file() and p.name != "app.py"}
        return index, files, status


@pytest.mark.parametrize("embedded", [True, False], ids=["embedded", "system"])
@pytest.mark.parametrize("profile", ["local", "override", "global", "mixed", "empty", "blank"])
def test_autocommit_repository_identity(workspace, tmp_path, monkeypatch, embedded, profile):
    executable = None if embedded else shutil.which("git")
    if not embedded and executable is None:
        pytest.skip("System Git is unavailable")
    monkeypatch.setattr(GitBridge, "system_git", AsyncMock(return_value=executable))
    global_config = tmp_path / "gitconfig"
    global_config.write_text(
        "[user]\n\tname = Global Author\n\temail = global@example.invalid\n"
        if profile in {"override", "global", "mixed", "blank"} else "",
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for key in ("GIT_CONFIG", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_SYSTEM"):
        monkeypatch.delenv(key, raising=False)
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Environment Author")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "env@example.invalid")

    with Repo(workspace) as repo:
        config = repo.get_config()
        if profile in {"local", "override", "mixed", "blank"}:
            config.set(b"user", b"name", b"" if profile == "blank" else b"Local Author")
            if profile in {"local", "override"}:
                config.set(b"user", b"email", b"local@example.invalid")
            config.write_to_path()

    async def run():
        bridge = GitBridge(workspace, 17)
        index = workspace / ".git" / "index"
        raw = index.read_bytes()
        head = await bridge.head()
        before = local_state(workspace)
        baseline = await bridge.checkpoint()
        (workspace / "app.py").write_bytes(b"result\n")
        results = await bridge.step_results(baseline, ["app.py"], {})
        config_paths = [workspace / ".git" / "config", global_config]
        config_bytes = [path.read_bytes() for path in config_paths]

        if profile in {"empty", "blank"} and not embedded:
            with pytest.raises(RuntimeError, match=r"user\.name.*user\.email"):
                await bridge.commit(results=results)
            assert await bridge.head() == head
            assert index.read_bytes() == raw
            assert local_state(workspace)[:2] == before[:2]
        else:
            assert await bridge.commit(results=results)
            expected = {
                "local": b"Local Author <local@example.invalid>",
                "override": b"Local Author <local@example.invalid>",
                "global": b"Global Author <global@example.invalid>",
                "mixed": b"Local Author <global@example.invalid>",
                "empty": b"Loomis <loomis@localhost>",
                "blank": b"Loomis <global@example.invalid>",
            }[profile]
            with Repo(workspace) as repo:
                commit = repo[repo.head()]
                assert commit.parents == [head.encode()]
                assert commit.author == commit.committer == expected
                old, new = tree_files(repo, head), tree_files(repo, "HEAD")
                assert {path for path in old.keys() | new.keys() if old.get(path) != new.get(path)} == {"app.py"}
            assert local_state(workspace) == before
        assert (workspace / "app.py").read_bytes() == b"result\n"
        assert not index.with_suffix(".lock").exists()
        assert [path.read_bytes() for path in config_paths] == config_bytes

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["sequential", "exact_count", "single_preset", "disabled"])
@pytest.mark.parametrize("embedded", [True, False])
def test_update_app_only(workspace, monkeypatch, mode, embedded):
    async def run():
        if embedded:
            monkeypatch.setattr(GitBridge, "system_git", AsyncMock(return_value=None))
        bridge = GitBridge(workspace, 17)
        await bridge.prepare()
        initial = await bridge.head()
        before = local_state(workspace)
        index = workspace / ".git" / "index"
        raw = index.read_bytes()
        engine = module.Orchestrator()
        project = module.Project(id=17, owner_id=1, name="Test", workspace_path=str(workspace),
                                 status="running", spec_content="Обновить app.py",
                                 plan_content="- [loomis] @Architect | app.py | Обновить app.py",
                                 auto_commit=mode != "disabled", target_commit_count=1,
                                 commit_mode="sequential" if mode == "disabled" else mode)
        agent = module.AgentConfig(project_id=17, name="Architect", provider="openai",
                                   model="model", settings={}, traffic_state="waiting")
        async with module.async_session_factory() as session:
            session.add(User(id=1))
            await session.flush()
            session.add_all([project, agent])
            await session.commit()
        engine.require_plan = Mock()
        for name in ("traffic", "save_turn", "notify", "status", "message", "announce_review",
                     "save_commit_state", "publish_github_step"):
            setattr(engine, name, AsyncMock())
        engine.spec_images = AsyncMock(return_value=[])
        monkeypatch.setattr(module, "record_step_result", AsyncMock())
        monkeypatch.setattr(module, "verify_workspace", AsyncMock(return_value=("pytest", None)))
        monkeypatch.setattr(module.manager, "publish_status", AsyncMock())
        monkeypatch.setattr(module.manager, "broadcast", AsyncMock())

        async def execute(*args, **kwargs):
            assert index.read_bytes() == raw
            (workspace / "app.py").write_bytes(b"updated\n")
            return module.AgentResult("success", "Сделано: приложение обновлено.")

        monkeypatch.setattr(module.ProjectAgent, "run_with_spec_images", execute)
        runtime = module.Runtime()
        await engine.begin_turn(project, runtime, "turn")
        await engine.turn(project, [agent], runtime)
        assert runtime.result_files == ["app.py"]
        assert runtime.export_file is None
        assert (workspace / "app.py").read_bytes() == b"updated\n"
        with Repo(workspace) as repo:
            old = tree_files(repo, initial)
            new = tree_files(repo, "HEAD")
        if mode == "disabled":
            assert index.read_bytes() == raw
            assert await bridge.head() == initial
            assert b"app.py" in porcelain.status(workspace).unstaged
            before[2].unstaged.append(b"app.py")
            before[2].unstaged.sort()
        else:
            assert {p for p in old.keys() | new.keys() if new.get(p) != old.get(p)} == {"app.py"}
        assert local_state(workspace) == before

    asyncio.run(run())


@pytest.mark.parametrize("embedded", [True, False])
def test_cleanup_export_and_cancel(workspace, tmp_path, embedded):
    async def run():
        bridge = GitBridge(workspace, 17)
        if embedded:
            bridge.system_git = AsyncMock(return_value=None)
        index = workspace / ".git" / "index"
        raw = index.read_bytes()
        before = local_state(workspace)
        checkpoint = await bridge.checkpoint()
        bridge.clean_workspace()
        await bridge.clean_project_metadata()
        assert local_state(workspace) == before
        (workspace / "app.py").write_bytes(b"result")
        results = await bridge.step_results(checkpoint, ["app.py"], {})
        (workspace / "temp_late").write_bytes(b"local")
        assert ("M", "app.py") in await bridge.changed_project_files(checkpoint)
        bridge.clean_workspace(final=True, deliverable="app.py")
        archive = tmp_path / "result.zip"
        export = module.Orchestrator.sole_deliverable("Только один файл app.py", [])
        archive_workspace(workspace, archive, export)
        with ZipFile(archive) as output:
            assert output.namelist() == ["app.py"]
            assert output.read("app.py") == b"result"
        await bridge.restore_results(checkpoint, results)
        assert index.read_bytes() == raw
        assert (workspace / "app.py").read_bytes() == b"original\n"
        assert (workspace / "temp_late").read_bytes() == b"local"
        assert local_state(workspace)[0] == before[0]
        for name, content in before[1].items():
            assert (workspace / name).read_bytes() == content

    asyncio.run(run())


def test_conflicts_before_writing(workspace):
    async def run():
        bridge = GitBridge(workspace, 17)
        baseline = await bridge.checkpoint()
        before = local_state(workspace)
        with bridge.protect_writes(baseline, {}), pytest.raises(WorkspaceConflict, match="partial.txt"):
            run_file_tool(workspace, "write_file", "partial.txt", content="unexpected")
        for name in ("partial.txt", "staged.txt", "draft-notes.md", "out.txt", "README.md"):
            with pytest.raises(WorkspaceConflict, match=name):
                bridge.check_targets(baseline, [name], {})
        (workspace / "app.py").write_bytes(b"result")
        results = await bridge.step_results(baseline, ["app.py"], {})
        (workspace / "app.py").write_bytes(b"late edit")
        head = await bridge.head()
        with pytest.raises(WorkspaceConflict, match="app.py"):
            await bridge.commit(results=results)
        with pytest.raises(WorkspaceConflict, match="app.py"):
            await bridge.restore_results(baseline, results)
        assert (workspace / "app.py").read_bytes() == b"late edit"
        assert await bridge.head() == head
        assert local_state(workspace)[:2] == before[:2]

    asyncio.run(run())

@pytest.mark.parametrize("embedded", [True, False])
def test_cancel_during_commit_preserves_index(workspace, embedded):
    async def run():
        bridge = GitBridge(workspace, 17)
        if embedded:
            bridge.system_git = AsyncMock(return_value=None)
        index = workspace / ".git" / "index"
        head = await bridge.head()
        before = local_state(workspace)
        raw = index.read_bytes()
        baseline = await bridge.checkpoint()
        (workspace / "app.py").write_bytes(b"result")
        results = await bridge.step_results(baseline, ["app.py"], {})
        started = asyncio.Event()

        async def wait_for_cancel(*args):
            started.set()
            await asyncio.Event().wait()

        bridge.write_commit = wait_for_cancel
        task = asyncio.create_task(bridge.commit(results=results))
        await asyncio.wait_for(started.wait(), timeout=10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not (workspace / ".git" / "index.lock").exists()
        await bridge.restore_results(baseline, results)
        assert await bridge.head() == head
        assert index.read_bytes() == raw
        assert local_state(workspace) == before

    asyncio.run(run())


def test_deferred_results_survive_restart_and_exclude_unrelated_edits(workspace):
    async def run():
        bridge = GitBridge(workspace, 17)
        bridge.system_git = AsyncMock(return_value=None)
        baseline = await bridge.checkpoint()
        (workspace / "app.py").write_bytes(b"first")
        first = await bridge.step_results(baseline, ["app.py"], {})
        runtime = module.Runtime(pending_files=first)
        restored = module.Runtime()
        restored.restore(module.Project(turn_state=runtime.snapshot()))
        second = await bridge.checkpoint()
        bridge.check_targets(second, ["check_balance.py"], restored.pending_files)
        (workspace / "check_balance.py").write_bytes(b"second")
        (workspace / "another.txt").write_bytes(b"outside")
        (workspace / "output").mkdir()
        (workspace / "output" / "user.md").write_bytes(b"outside")
        restored.pending_files.update(await bridge.step_results(
            second, ["check_balance.py", "output/"], restored.pending_files,
        ))
        head = await bridge.head()
        await bridge.commit(results=restored.pending_files, fixed_count=True)
        with Repo(workspace) as repo:
            old = tree_files(repo, head)
            new = tree_files(repo, "HEAD")
            assert {p for p in old.keys() | new.keys() if new.get(p) != old.get(p)} == {"app.py", "check_balance.py"}
            assert b"another.txt" not in repo.open_index()
            assert b"output/user.md" not in repo.open_index()

    asyncio.run(run())


@pytest.mark.parametrize("embedded", [True, False])
def test_recovery_after_publication_keeps_user_index(workspace, embedded):
    async def run():
        bridge = GitBridge(workspace, 17)
        if embedded:
            bridge.system_git = AsyncMock(return_value=None)
        head = await bridge.head()
        before = local_state(workspace)
        baseline = await bridge.checkpoint()
        (workspace / "app.py").write_bytes(b"result")
        results = await bridge.step_results(baseline, ["app.py"], {})
        await bridge.commit(results=results, checkpoint=baseline)
        await bridge.undo_step_commit(baseline, await bridge.head(), head)
        assert await bridge.head() == head
        assert (workspace / "app.py").read_bytes() == b"original\n"
        assert local_state(workspace) == before

    asyncio.run(run())

def test_docker_failure_preserves_workspace(tmp_path, monkeypatch):
    from backend.api import projects

    (tmp_path / "docker-compose.yml").touch()
    docker = Mock(return_value=projects.subprocess.CompletedProcess([], 1, "", "daemon unavailable"))
    monkeypatch.setattr(projects.subprocess, "run", docker)
    monkeypatch.setattr(projects, "resolve_tool_binary", Mock(return_value="docker"))
    remove = Mock()
    monkeypatch.setattr(projects.shutil, "rmtree", remove)
    with pytest.raises(OSError):
        projects.delete_workspace(tmp_path, {})
    docker.assert_called_once()
    remove.assert_not_called()


@pytest.mark.parametrize("filename", ["compose.yaml", "compose.yml", "docker-compose.yml", "docker-compose.yaml"])
@pytest.mark.parametrize("outcome", ["owned", "unknown", "stop_failed", "rm_failed"])
def test_workspace_docker_ownership(tmp_path, monkeypatch, filename, outcome):
    from backend.api import projects

    compose = tmp_path / filename
    compose.touch()
    container = "a" * 64
    labels = {
        "com.docker.compose.project": "demo",
        "com.docker.compose.project.working_dir": str(tmp_path),
        "com.docker.compose.project.config_files": str(compose),
    }
    if outcome == "unknown":
        labels["com.docker.compose.project.working_dir"] = str(tmp_path / "foreign")
    commands = {
        "compose": '{"name":"demo"}',
        "ps": container,
        "inspect": f"{container} {json.dumps(labels)}",
        "stop": "",
        "rm": "",
    }

    def run(args, **kwargs):
        command = args[1]
        assert kwargs["cwd"] == tmp_path
        if command == "compose":
            assert args[2:] == ["-f", filename, "config", "--format", "json"]
        if command in {"stop", "rm"}:
            assert args[2:] == [container]
        return projects.subprocess.CompletedProcess(args, int(outcome == f"{command}_failed"), commands[command])

    docker = Mock(side_effect=run)
    monkeypatch.setattr(projects.subprocess, "run", docker)
    monkeypatch.setattr(projects, "resolve_tool_binary", Mock(return_value="docker"))
    remove = Mock()
    monkeypatch.setattr(projects.shutil, "rmtree", remove)
    expected = ["compose", "ps", "inspect"]
    if outcome != "unknown":
        expected.append("stop")
    if outcome in {"owned", "rm_failed"}:
        expected.append("rm")
    if outcome == "owned":
        projects.delete_workspace(tmp_path, {})
        remove.assert_called_once()
    else:
        with pytest.raises((OSError, ValueError)):
            projects.delete_workspace(tmp_path, {})
        remove.assert_not_called()
    assert [call.args[0][1] for call in docker.call_args_list] == expected


def test_project_deletion_can_retry_or_remove_only_record(tmp_path, monkeypatch):
    from backend.api import projects

    async def run():
        (tmp_path / "compose.yaml").touch()
        project = projects.Project(id=17, workspace_path=str(tmp_path))
        session = Mock(scalars=AsyncMock(return_value=[]), execute=AsyncMock(), commit=AsyncMock())
        close = AsyncMock()
        monkeypatch.setattr(projects.orchestrator, "stop", AsyncMock())
        monkeypatch.setattr(projects.manager, "close_project", close)
        monkeypatch.setattr(projects, "saved_tool_paths", AsyncMock(return_value={}))
        monkeypatch.setattr(projects, "resolve_tool_binary", Mock(return_value="docker"))
        remove = Mock()
        monkeypatch.setattr(projects.shutil, "rmtree", remove)
        docker = Mock(side_effect=projects.subprocess.TimeoutExpired("docker", 30))
        monkeypatch.setattr(projects.subprocess, "run", docker)

        result = await projects.remove_project(project, session, User(id=1), delete_local_folder=True)
        assert not result.project_deleted and "повторите удаление" in result.warning
        assert project.deleted_at is None
        session.execute.assert_not_awaited()
        session.commit.assert_not_awaited()
        close.assert_not_awaited()

        result = await projects.remove_project(project, session, User(id=1))
        assert result.project_deleted and result.warning is None
        assert project.deleted_at is not None
        session.execute.assert_awaited_once()
        session.commit.assert_awaited_once()
        close.assert_awaited_once_with(17)
        docker.assert_called_once()
        remove.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize("args", [["compose", "up"], ["run", "test-image"]])
def test_worker_docker_cleanup_preserves_volumes(tmp_path, monkeypatch, args):
    from worker import docker_commands

    container = "a" * 64
    run = AsyncMock(return_value=(0, container, ""))
    monkeypatch.setattr(docker_commands, "run_process", run)
    asyncio.run(docker_commands.run_docker_command("docker", args, directory=tmp_path, timeout=5))
    commands = [call.args[0] for call in run.await_args_list]
    if args[0] == "compose":
        assert commands[-1][-2:] == ("down", "--remove-orphans")
        assert commands[0][3] == commands[-1][3]
    else:
        assert commands[-1] == ("docker", "rm", "-f", container)

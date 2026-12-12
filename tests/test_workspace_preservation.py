import asyncio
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

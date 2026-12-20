import asyncio
from types import SimpleNamespace

import pytest
from dulwich.repo import Repo

from test_first_step import desktop, write
from worker import diagnostic_files as diag
from worker.git_embedded import WorkspaceConflict, tree_files
from worker.quality_gate import workspace_snapshot


@pytest.mark.parametrize("existing", [True, False])
def test_redirect_is_archived_without_claiming_the_owners_path(desktop, existing):
    d = desktop
    log = d.tmp_path / "pull.err"

    async def run():
        await d.start(False)
        if existing:
            log.write_bytes(b"private")
        await d.run(write("pull.err", "agent"), write("Product.cs", "class Product {}"))
        assert await d.bridge.head(), d.engine.status.call_args
        with Repo(d.tmp_path) as repo:
            assert set(tree_files(repo, "HEAD")) == {"Product.cs"}
        assert [p.read_bytes() for p in d.tmp_path.glob(".git/loomis-diagnostics-*/pull.err")] == [b"agent"]
        assert log.read_bytes() == b"private" if existing else not log.exists()

    asyncio.run(run())


@pytest.mark.parametrize("field", ["plan_content", "spec_content", "test_command", "context_content"])
def test_explicit_file_is_not_a_redirect(field, tmp_path):
    p = SimpleNamespace(workspace_path=str(tmp_path), **{field: "Save PULL.ERR"})
    assert "pull.err" not in diag.candidates(p)


def test_nested_files_unknown_extensions_and_hard_links(tmp_path):
    with Repo.init(tmp_path):
        original = tmp_path / "Product.cs"
        original.write_bytes(b"important")
        (tmp_path / "pull.err").hardlink_to(original)
        assert diag.untracked(tmp_path, ["pull.err", "docs/pull.err", "draft.err",
                                        "notes.out", "git-fetch.out", "sqlcmd.err"], diag.OUTPUTS) == {
                                            "git-fetch.out", "sqlcmd.err"}


def test_staged_and_tracked_even_if_removed_from_index(desktop):
    d = desktop
    log = d.tmp_path / "pull.err"

    async def run():
        await d.start(False)
        log.write_bytes(b"owner")
        await d.bridge.git("add", "pull.err")
        assert not diag.untracked(d.tmp_path, ["pull.err"], diag.OUTPUTS)
        await d.bridge.git("commit", "-m", "test")
        await d.bridge.git("rm", "--cached", "pull.err")
        assert not diag.untracked(d.tmp_path, ["pull.err"], diag.OUTPUTS)
        assert "pull.err" in workspace_snapshot(d.tmp_path, diagnostics=diag.OUTPUTS)[1]
        assert log.read_bytes() == b"owner"

    asyncio.run(run())


def test_legacy_agent_blob_kept_separately(desktop):
    d = desktop
    path = d.tmp_path / "pull.err"

    async def run():
        await d.start(False)
        before = await d.bridge.work_tree()
        path.write_bytes(b"agent")
        pending = d.bridge.recorded_changes(before, await d.bridge.work_tree())
        path.write_bytes(b"owner")
        assert diag.detach_legacy(d.tmp_path, d.project, pending, {"step_files": pending}) == {"pull.err"}
        assert [p.read_bytes() for p in d.tmp_path.glob(".git/loomis-diagnostics-*/pull.err")] == [b"agent"]
        assert path.read_bytes() == b"owner"
        assert not await d.bridge.git("ls-files", "pull.err")
        with pytest.raises(WorkspaceConflict):
            diag.detach_legacy(d.tmp_path, d.project, {"pull.err": [33188, "0" * 40]}, {})
        assert path.read_bytes() == b"owner"

    asyncio.run(run())


def test_verification_detects_source_changes_but_ignores_transient_redirect(tmp_path):
    with Repo.init(tmp_path):
        def snapshot():
            return workspace_snapshot(tmp_path, diagnostics=diag.OUTPUTS)

        start = snapshot()
        (tmp_path / "pull.err").write_bytes(b"temporary")
        assert snapshot() == start
        (tmp_path / "pull.err").write_bytes(b"updated")
        assert snapshot() == start
        (tmp_path / "Product.cs").write_bytes(b"change")
        assert snapshot() != start

import asyncio
from types import SimpleNamespace

import pytest
from dulwich.repo import Repo

from test_first_step import call, desktop, write
from worker.adapters import api_adapter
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


@pytest.mark.parametrize("name", ["build.log", "restore.err", "temp.txt", "log/diagnostic 245.txt",
                                  "стенд 15.trace", "новый инструмент.log", "artifacts/logs/qa-42.stderr"])
def test_observed_private_output_does_not_replace_owner(desktop, monkeypatch, name):
    d = desktop
    path = d.tmp_path / name

    async def command(workspace, command, **options):
        assert command.strip() == "dotnet --version"
        options["stdout_file"].write(b"private command")
        path.write_bytes(b"concurrent edit")
        return "Exit code 0\nOK"

    monkeypatch.setattr(api_adapter, "run_agent_command", command)

    async def run():
        await d.start(False)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"owner")
        await d.run(call("run_command", command=f'dotnet --version > "{name}"'),
                    write("Product.cs", "class Product {}"))
        assert path.read_bytes() == b"concurrent edit"
        assert [p.read_bytes() for p in d.tmp_path.glob(".git/loomis-diagnostics-*/" + name)] == [b"private command"]
        with Repo(d.tmp_path) as repo:
            assert set(tree_files(repo, "HEAD")) == {"Product.cs"}
        saved = d.runtime.snapshot()
        assert name.casefold() in saved["command_outputs"]
        project = SimpleNamespace(workspace_path=str(d.tmp_path), turn_state=saved)
        allowed = diag.candidates(project)
        before = workspace_snapshot(d.tmp_path, diagnostics=allowed)
        path.write_bytes(b"another update")
        assert workspace_snapshot(d.tmp_path, diagnostics=allowed) == before
        project.spec_content = f"Создать {name}"
        assert name in workspace_snapshot(d.tmp_path, diagnostics=diag.candidates(project))[1]

    asyncio.run(run())


def test_indirect_command_output_keeps_source_and_unrelated_files(desktop, monkeypatch):
    d = desktop

    async def command(workspace, command, **options):
        (workspace / "generated-714.log").write_bytes(b"diagnostic")
        (workspace / "Product.cs").write_bytes(b"class Product {}")
        (workspace / "report.txt").write_bytes(b"deliverable")
        return "Exit code 0\nOK"

    monkeypatch.setattr(api_adapter, "run_agent_command", command)

    async def run():
        await d.start(False)
        await d.run(call("run_command", command="dotnet build"),
                    write("user-output.log", "intentional"))
        assert not (d.tmp_path / "generated-714.log").exists()
        assert "generated-714.log" in d.runtime.command_outputs
        with Repo(d.tmp_path) as repo:
            assert set(tree_files(repo, "HEAD")) == {"Product.cs", "report.txt", "user-output.log"}

    asyncio.run(run())


@pytest.mark.parametrize("name", ["Product.cs", "database/schema.sql", "report.txt", "temp.txt", "logs/data.err"])
def test_named_delivery_or_non_log_never_excluded(desktop, monkeypatch, name):
    d = desktop

    async def command(workspace, command, **options):
        options["stdout_file"].write(b"deliverable")
        return "Exit code 0\nOK"

    monkeypatch.setattr(api_adapter, "run_agent_command", command)

    async def run():
        if name in ("temp.txt", "logs/data.err"):
            d.project.spec_content += " создать " + name
        await d.start(False)
        if "/" in name:
            (d.tmp_path / name).parent.mkdir(exist_ok=True)
            prefix = [write(name.split("/")[0] + "/info.md", "doc")]
        else:
            prefix = []
        await d.run(*prefix, call("run_command", command=f'dotnet --version > "{name}"'),
                    write("Product.cs" if name != "Product.cs" else "Other.cs", "class Other {}"))
        assert (d.tmp_path / name).read_bytes() == b"deliverable"
        with Repo(d.tmp_path) as repo:
            assert name in tree_files(repo, "HEAD")

    asyncio.run(run())


def test_redirect_does_not_touch_staged_version(desktop, monkeypatch):
    d = desktop
    name = "tool-23.log"

    async def command(workspace, command, **options):
        options["stdout_file"].write(b"diagnostics")
        return "Exit code 0\nOK"

    monkeypatch.setattr(api_adapter, "run_agent_command", command)

    async def run():
        await d.start(False)
        path = d.tmp_path / name
        path.write_bytes(b"staged")
        await d.bridge.git("add", name)
        path.write_bytes(b"working")
        await d.run(call("run_command", command=f"dotnet --version > {name}"),
                    write("Product.cs", "class Product {}"))
        assert path.read_bytes() == b"working"
        assert await d.bridge.git("show", ":" + name) == "staged"
        assert name not in d.runtime.command_outputs
        assert [p.read_bytes() for p in d.tmp_path.glob(".git/loomis-diagnostics-*/" + name)] == [b"diagnostics"]
        with Repo(d.tmp_path) as repo:
            assert set(tree_files(repo, "HEAD")) == {"Product.cs"}

    asyncio.run(run())


@pytest.mark.parametrize("path", ["../x.log", "logs/../x.log", "logs/.git/x.log", "logs/.loomis/x.log",
                                  "/logs/file.log", "log/CON.log", "log/name:stream.log", "ordinary.txt",
                                  "notes.sql", "docs/user.err", "MainWindow.xaml.cs", "logs/./file.log"])
def test_untrusted_or_ambiguous_names_cannot_become_diagnostics(path):
    assert not diag.output_path(path)


def test_redirect_in_new_ignored_directory_is_kept(desktop, monkeypatch):
    d = desktop

    async def command(workspace, command, **options):
        options["stdout_file"].write(b"result")
        return "Exit code 0\nOK"

    monkeypatch.setattr(api_adapter, "run_agent_command", command)

    async def run():
        await d.start(False)
        await d.run(write(".gitignore", "logs/\n"),
                    call("run_command", command="dotnet --version > logs/run-804.log"),
                    call("run_command", command="dotnet --info >> logs/run-804.log"),
                    write("Product.cs", "class Product {}"))
        assert not (d.tmp_path / "logs").exists()
        copies = list(d.tmp_path.glob(".git/loomis-diagnostics-*/logs/run-804.log"))
        assert [p.read_bytes() for p in copies] == [b"resultresult"]
        assert await d.bridge.head()

    asyncio.run(run())

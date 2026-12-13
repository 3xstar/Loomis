"""Verify equal-size writes without a sleep or publishing unrelated staged edits."""
import asyncio
import os
import shutil
import subprocess

from dulwich.index import Index
import pytest

from worker.git_bridge import GitBridge
from worker.git_embedded import WorkspaceConflict


def git(root, *args):
    return subprocess.check_output(["git", "-c", "core.hooksPath=.git/no-hooks", *args],
                                   cwd=root, stderr=subprocess.PIPE).strip()


def init(root, eol, monkeypatch):
    if not shutil.which("git"):
        pytest.skip("Needs Git to create an independent fixture")
    # Deterministic collision in the stat cache; do not rely on clock granularity.
    git(root, "init", "-q")
    for option, value in [("user.name", "Loomis test"), ("user.email", "test@example.invalid"),
                          ("core.autocrlf", "false"), ("core.checkStat", "minimal"),
                          ("core.trustctime", "false")]:
        git(root, "config", option, value)
    if eol == b"\r\n":
        (root / ".gitattributes").write_bytes(b"app.py text eol=crlf\n")
    app = root / "app.py"
    app.write_bytes(b"original" + eol)
    # Force the copied index out of Git's ordinary racy-clean safety window.
    old = 1_700_000_000_000_000_000
    os.utime(app, ns=(old, old))
    other = root / "staged.txt"
    other.write_bytes(b"initial\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    other.write_bytes(b"keep staged\n")
    git(root, "add", "--", "staged.txt")
    other.write_bytes(b"keep unstaged\n")
    return app, old, git(root, "rev-parse", "HEAD").decode()


def replace_same_time(app, old, content):
    app.write_bytes(content)
    os.utime(app, ns=(old, old))


def assert_neighbor(root):
    assert git(root, "show", ":staged.txt") == b"keep staged"
    assert git(root, "show", "HEAD:staged.txt") == b"initial"
    assert (root / "staged.txt").read_bytes() == b"keep unstaged\n"
    assert not (root / ".git/index.lock").exists()


@pytest.mark.parametrize("eol", [b"\n", b"\r\n"])
@pytest.mark.parametrize("phase", ["both", "commit", "intervening"])
def test_same_stat_is_never_proof_of_content(tmp_path, monkeypatch, eol, phase):
    app, old, head = init(tmp_path, eol, monkeypatch)
    bridge = GitBridge(tmp_path, 74)
    before = (tmp_path / ".git/index").read_bytes()
    replace_same_time(app, old, b"modified" + eol)
    expected = git(tmp_path, "hash-object", "--path=app.py", "--", "app.py").decode()

    async def run():
        if phase == "both":
            async with bridge.work_index() as env:
                assert Index(env["GIT_INDEX_FILE"])[b"app.py"].sha.decode() == expected
            results = await bridge.step_results(head, ["app.py"], {})
            assert results == {"app.py": (0o100644, expected)}
        else:
            results = {"app.py": (0o100644, expected)}
        assert (tmp_path / ".git/index").read_bytes() == before
        if phase == "intervening":
            replace_same_time(app, old, b"surprise" + eol)
            with pytest.raises(WorkspaceConflict):
                await bridge.commit(results=results, expected_head=head)
            assert git(tmp_path, "rev-parse", "HEAD").decode() == head
            assert (tmp_path / ".git/index").read_bytes() == before
            assert app.read_bytes() == b"surprise" + eol
        else:
            assert await bridge.commit(results=results, expected_head=head)
            assert git(tmp_path, "rev-parse", "HEAD:app.py").decode() == expected
            assert git(tmp_path, "rev-parse", ":app.py").decode() == expected
            assert app.read_bytes() == b"modified" + eol
            assert git(tmp_path, "diff", "--name-only", head, "HEAD") == b"app.py"
        assert_neighbor(tmp_path)

    asyncio.run(run())


def test_cancellation_between_staging_and_publication_keeps_input(tmp_path, monkeypatch):
    app, old, head = init(tmp_path, b"\n", monkeypatch)
    bridge = GitBridge(tmp_path, 75)
    original = (tmp_path / ".git/index").read_bytes()
    replace_same_time(app, old, b"modified\n")
    expected = git(tmp_path, "hash-object", "app.py").decode()
    async def stop(*args, **kwargs):
        raise asyncio.CancelledError
    monkeypatch.setattr(bridge, "write_commit", stop)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(bridge.commit(results={"app.py": (0o100644, expected)}, expected_head=head))
    assert git(tmp_path, "rev-parse", "HEAD").decode() == head
    assert (tmp_path / ".git/index").read_bytes() == original
    assert app.read_bytes() == b"modified\n"
    assert_neighbor(tmp_path)


def test_ignored_target_never_enters_shadow_index(tmp_path, monkeypatch):
    _, _, head = init(tmp_path, b"\n", monkeypatch)
    (tmp_path / ".gitignore").write_text("ignored.txt\n")
    (tmp_path / "ignored.txt").write_text("not tracked")
    bridge = GitBridge(tmp_path, 76)
    assert asyncio.run(bridge.step_results(head, ["ignored.txt"], {})) == {}
    assert git(tmp_path, "ls-files", "ignored.txt") == b""
    assert_neighbor(tmp_path)

"""Real process loss, live editor saves and double cancellation in disposable workspaces."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

from dulwich.repo import Repo
import pytest

from worker import step_workspace as step
from worker.git_bridge import GitBridge, WorkspaceConflict


def setup(root, private):
    root.mkdir()
    private.mkdir()
    Repo.init(root).close()
    for name in ("one", "два"):
        (root / name).write_bytes(b"before")
        (private / name).write_bytes(b"after")
    return {k: step.version(root / k) for k in ("one", "два")}, {
        k: step.version(private / k) for k in ("one", "два")}


@pytest.mark.parametrize("boundary", range(1, 5))
def test_abrupt_exit_retains_map_and_blocks_restart(tmp_path, boundary):
    root, private = tmp_path / "repo", tmp_path / "attempt"
    setup(root, private)
    script = """
from pathlib import Path
import os, sys
from worker import step_workspace as step
root, private = map(Path, sys.argv[1:3])
rename = Path.rename
n = 0
def crash(self, other):
    global n
    result = rename(self, other)
    if other.name == "original" or self.name == "result":
        n += 1
        if n == int(sys.argv[3]):
            os._exit(39)
    return result
Path.rename = crash
if os.name != "nt":
    step.move_exclusive = crash
names = ("one", "два")
step.install(root, private, {k:step.version(root/k) for k in names}, {k:step.version(private/k) for k in names})
"""
    result = subprocess.run([sys.executable, "-c", script, root, private, str(boundary)],
                            cwd=Path(__file__).resolve().parents[1], timeout=30)
    assert result.returncode == 39
    marker = root / ".git" / step.PENDING
    receipt = step.pending_publication(root)
    files = json.loads((marker / receipt / "files.json").read_text())
    for index, item in files.items():
        old = marker / receipt / index / "original"
        assert (old if old.exists() else root / item["path"]).read_bytes() == b"before"
    with pytest.raises(WorkspaceConflict):
        asyncio.run(GitBridge(root, 1).prepare())
    with pytest.raises(WorkspaceConflict):
        step.acknowledge_publication(root, "0" * 32)
    (root / "one").write_bytes(b"owner")
    step.acknowledge_publication(root, receipt)
    assert not step.pending_publication(root)
    assert (root / "one").read_bytes() == b"owner"
    assert (root / ".git" / ("loomis-kept-" + receipt) / receipt / "0/original").read_bytes() == b"before"


def test_save_while_last_file_is_installed_keeps_both_versions(tmp_path, monkeypatch):
    root, private = tmp_path / "repo", tmp_path / "attempt"
    before, after = setup(root, private)
    move = step.move_exclusive

    def save(src, dest):
        move(src, dest)
        if dest.name == "два" and src.name == "result":
            (root / "one").write_bytes(b"editor")

    monkeypatch.setattr(step, "move_exclusive", save)
    with pytest.raises(WorkspaceConflict) as exc:
        step.install(root, private, before, after)
    assert exc.value.saved.read_bytes() == b"before"
    assert (root / "one").read_bytes() == b"editor"
    assert (root / "два").read_bytes() == b"before"
    assert step.pending_publication(root)


def test_two_cancellations_wait_until_writer_finishes():
    started, release, done = threading.Event(), threading.Event(), threading.Event()

    def write():
        started.set()
        assert release.wait(10)
        done.set()

    async def run():
        task = asyncio.create_task(step.finish(asyncio.to_thread(write)))
        assert await asyncio.to_thread(started.wait, 5)
        try:
            for _ in range(2):
                task.cancel()
                await asyncio.sleep(0.02)
                assert not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert done.is_set()

    asyncio.run(run())

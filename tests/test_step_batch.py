"""Publication failure must leave user data and unrelated paths intact."""
import errno
import os

import pytest

from worker import step_workspace as step
from worker.git_embedded import WorkspaceConflict


def batch(tmp_path):
    root, private = tmp_path / "проект", tmp_path / "private"
    root.mkdir()
    private.mkdir()
    names = ["added.txt", "edited.txt", "deleted.txt", "last.txt"]
    for name in names:
        if name != "added.txt":
            (root / name).write_bytes(b"before\r\n")
        if name != "deleted.txt":
            (private / name).write_bytes(b"after\n")
    (root / "other").write_bytes(b"unrelated")
    return (root, private, {p: step.version(root / p) for p in names},
            {p: step.version(private / p) for p in names})


@pytest.mark.parametrize("failure", ["space", "locked", "concurrent", "deleted"])
def test_failed_batch_preserves_prior_files(tmp_path, monkeypatch, failure):
    root, private, before, changes = batch(tmp_path)
    copy, move = step.copy2, step.move_exclusive

    def copy_result(src, dst):
        if failure == "space" and src.name == "last.txt":
            raise OSError(errno.ENOSPC, "simulated")
        return copy(src, dst)

    def publish(src, dst):
        if dst == root / "last.txt" and src.name == "result":
            if failure == "concurrent":
                (root / "edited.txt").write_bytes(b"editor")
            elif failure == "deleted":
                (root / "edited.txt").unlink()
            raise PermissionError("simulated lock")
        return move(src, dst)

    monkeypatch.setattr(step, "copy2", copy_result)
    monkeypatch.setattr(step, "move_exclusive", publish)
    with pytest.raises(WorkspaceConflict) as caught:
        step.install(root, private, before, changes)
    assert (root / "other").read_bytes() == b"unrelated"
    assert not (root / "added.txt").exists()
    for name in ("last.txt", "deleted.txt"):
        assert (root / name).read_bytes() == b"before\r\n"
    if failure in {"concurrent", "deleted"}:
        path = root / "edited.txt"
        if failure == "deleted":
            assert not path.exists()
        else:
            assert path.read_bytes() == b"editor"
        assert caught.value.saved.read_bytes() == b"before\r\n"
    else:
        assert (root / "edited.txt").read_bytes() == b"before\r\n"
        assert not list(root.glob(".loomis-save-*"))


@pytest.mark.skipif(os.name != "nt", reason="Windows file sharing")
def test_real_open_editor_blocks_batch(tmp_path):
    root, private, before, changes = batch(tmp_path)
    with (root / "last.txt").open("rb") as editor:
        with pytest.raises(WorkspaceConflict):
            step.install(root, private, before, changes)
        assert editor.read() == b"before\r\n"
    step.verify(root, before)


def test_successful_batch(tmp_path):
    root, private, before, changes = batch(tmp_path)
    step.install(root, private, before, changes)
    step.verify(root, changes)
    assert not list(root.glob(".loomis-save-*"))


@pytest.mark.skipif(os.name != "nt", reason="Windows read-only attribute")
def test_read_only_original_is_not_replaced(tmp_path):
    root, private, before, changes = batch(tmp_path)
    locked = root / "last.txt"
    locked.chmod(0o444)
    before["last.txt"] = step.version(locked)
    try:
        with pytest.raises(WorkspaceConflict):
            step.install(root, private, before, changes)
        step.verify(root, before)
    finally:
        if locked.exists():
            locked.chmod(0o666)

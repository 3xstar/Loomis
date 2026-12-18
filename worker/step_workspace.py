"""Private working directory for one local model attempt, including its commands."""
import asyncio
import os
import stat
from contextlib import asynccontextmanager, suppress
from hashlib import file_digest
from pathlib import Path
from shutil import copy2
from tempfile import TemporaryDirectory, mkdtemp

from dulwich.ignore import IgnoreFilterManager
from dulwich.repo import Repo

from worker.git_embedded import WorkspaceConflict, tree_files
from worker.sandbox import workspace_file


def regular(root, name):
    path = root / name
    if (path.is_symlink() or workspace_file(root, name) != path
            or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1))):
        raise WorkspaceConflict(name)
    return path


def version(path):
    if not path.exists():
        return None
    with path.open("rb") as stream:
        return stat.S_IMODE(os.fstat(stream.fileno()).st_mode), file_digest(stream, "sha256").digest()


def verify(root, versions):
    for name, expected in versions.items():
        if version(regular(root, name)) != expected:
            raise WorkspaceConflict(name)


def copy_inputs(root, private, baseline):
    # Use the pass's path list, but preserve working bytes (including CRLF).
    # No links, Git credentials, project metadata or shared index in the copy.
    with Repo(root) as source, Repo.init(private) as repo:
        exclude = Path(source.controldir()) / "info" / "exclude"
        if exclude.is_file() and not exclude.is_symlink():
            copy2(exclude, Path(repo.controldir()) / "info" / "exclude")
        files = tree_files(source, baseline)
    inputs = {}
    for name, (mode, _) in files.items():
        if mode not in (0o100644, 0o100755) or name.split("/")[0].casefold() == ".loomis":
            continue
        target = private / name
        target.parent.mkdir(parents=True, exist_ok=True)
        copy2(regular(root, name), target)
        inputs[name] = version(target)
    return inputs


def outputs(private, inputs):
    after = {}
    with Repo(private) as repo:
        ignored = IgnoreFilterManager.from_repo(repo)

    existing_dirs = {p.as_posix() for name in inputs for p in Path(name).parents}

    def visit(folder):
        dotnet = any(p.suffix.casefold() in {".csproj", ".fsproj", ".vbproj"} for p in folder.iterdir())
        for path in folder.iterdir():
            name = path.relative_to(private).as_posix()
            if path.name.casefold() in {".git", ".loomis"}:
                continue
            directory = path.is_dir()
            if name not in inputs and name not in existing_dirs:
                if directory and dotnet and path.name.casefold() in {"bin", "obj"}:
                    continue
                if ignored.is_ignored(name + "/" if directory else name):
                    continue
            if path.is_symlink() or path.resolve() != path:
                raise WorkspaceConflict(name)
            if directory:
                visit(path)
            else:
                after[name] = version(regular(private, name))

    visit(private)
    return {p: after.get(p) for p in sorted(after.keys() | inputs.keys())
            if inputs.get(p) != after.get(p)}


def move_exclusive(source, target):
    # Windows rename and POSIX link both fail if another writer won the path.
    if os.name == "nt":
        source.rename(target)
    else:
        os.link(source, target)
        source.unlink()


def undo_publication(path, folder, published):
    """Withdraw only our own unchanged result. Never overwrite an editor save."""
    old = folder / "original"
    if published is not None:
        identity, expected = published
        if not os.path.samestat(identity, path.lstat()) or version(path) != expected:
            return
        # A save can still race the rename. Check the displaced file again.
        withdrawn = folder / "withdrawn"
        path.rename(withdrawn)
        if not os.path.samestat(identity, withdrawn.lstat()) or version(withdrawn) != expected:
            move_exclusive(withdrawn, path)
            return
        withdrawn.unlink()
    if old.exists():
        move_exclusive(old, path)


def install(root, private, before, changes):
    verify(root, before)
    folders = {}
    published = {}
    try:
        # Stage every file before touching the first original, including on ENOSPC.
        for name, expected in changes.items():
            path = regular(root, name)
            # Windows can rename a read-only file but cannot remove the backup.
            if os.name == "nt" and before[name] and not before[name][0] & stat.S_IWRITE:
                raise WorkspaceConflict(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            folder = Path(mkdtemp(prefix=".loomis-save-", dir=path.parent))
            folders[name] = folder
            if expected is not None:
                new = folder / "result"
                copy2(regular(private, name), new)
                if version(new) != expected:
                    raise WorkspaceConflict(name)

        for name, expected in changes.items():
            path = regular(root, name)
            old, new = folders[name] / "original", folders[name] / "result"
            if before[name] is not None:
                path.rename(old)
                if version(old) != before[name]:
                    raise WorkspaceConflict(name)
            if expected is not None:
                identity = new.stat()
                move_exclusive(new, path)
                published[name] = identity, expected
            verify(root, {name: expected})
    except (OSError, WorkspaceConflict) as exc:
        saved = None
        for key, folder in reversed(folders.items()):
            try:
                undo_publication(regular(root, key), folder, published.get(key))
            except (OSError, WorkspaceConflict):
                pass  # Keep displaced bytes for manual recovery, continue with other files.
            for candidate in (folder / "original", folder / "withdrawn"):
                if candidate.exists():
                    saved = candidate
        raise WorkspaceConflict(name, saved=saved) from exc
    else:
        for folder in folders.values():
            (folder / "original").unlink(missing_ok=True)
    finally:
        for folder in folders.values():
            with suppress(OSError):
                (folder / "result").unlink(missing_ok=True)
                folder.rmdir()


async def finish(operation):
    # Do not let a copy or publication outlive the private directory on cancel.
    task = asyncio.create_task(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


class LocalStep:
    def __init__(self, bridge, baseline, pending, head):
        self.bridge = bridge
        self.root = bridge.workspace.resolve()
        self.baseline = baseline
        self.pending = pending
        self.head = head
        self.published = None
        self.private = None

    @asynccontextmanager
    async def workdir(self):
        with TemporaryDirectory(prefix="loomis-step-") as folder:
            self.private = private = Path(folder).resolve()
            self.published = {}
            inputs = await finish(asyncio.to_thread(copy_inputs, self.root, private, self.baseline))
            try:
                yield private
            finally:
                self.private = None
                await finish(self.collect(private, inputs))

    async def collect(self, private, inputs):
        changes = await asyncio.to_thread(outputs, private, inputs)
        if not changes:
            return
        try:
            await self.publish(private, inputs, changes)
        except (OSError, WorkspaceConflict) as exc:
            with Repo(self.root) as repo:
                saved = Path(mkdtemp(prefix="loomis-conflict-", dir=repo.controldir()))
            for name, value in changes.items():
                if value:
                    target = saved / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    copy2(regular(private, name), target)
            if isinstance(exc, WorkspaceConflict):
                raise WorkspaceConflict(exc.path, saved=saved, original=exc.saved) from exc
            raise WorkspaceConflict("рабочей папке", saved=saved) from exc
        self.published = changes

    async def publish(self, private, inputs, changes):
        paths = set(changes)
        current = await self.bridge.work_tree(refresh=paths)
        await self.bridge.require_base(self.head)
        # Check both snapshots: a dirty input could have become clean while
        # the model was running. Neither case grants ownership of its contents.
        self.bridge.check_targets(self.baseline, paths, self.pending)
        self.bridge.check_targets(current, paths, self.pending)
        before = {name: inputs.get(name) for name in paths}
        await asyncio.to_thread(install, self.root, private, before, changes)

    def verify(self):
        if self.published:
            verify(self.root, self.published)

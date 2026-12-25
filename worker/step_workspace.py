"""Private working directory for one local model attempt, including its commands."""
import asyncio
import json
from uuid import uuid4
import os
import stat
import time
from contextlib import asynccontextmanager, suppress
from hashlib import file_digest
from pathlib import Path
from shutil import copy2
from tempfile import mkdtemp

from dulwich.ignore import IgnoreFilterManager
from dulwich.repo import Repo

from worker import diagnostic_files
from worker.git_embedded import WorkspaceConflict, tree_files
from worker.sandbox import workspace_file
from worker.scratch import scratch_directory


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


def copy_inputs(root, private, baseline, diagnostics=()):
    # Use the pass's path list, but preserve working bytes (including CRLF).
    # No links, Git credentials, project metadata or shared index in the copy.
    with Repo(root) as source, Repo.init(private) as repo:
        exclude = Path(source.controldir()) / "info" / "exclude"
        if exclude.is_file() and not exclude.is_symlink():
            copy2(exclude, Path(repo.controldir()) / "info" / "exclude")
        files = tree_files(source, baseline)
    excluded = diagnostic_files.untracked(root, files, diagnostics)
    inputs = {}
    for name, (mode, _) in files.items():
        if name in excluded:
            continue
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


PENDING = "loomis-publish-pending"


def publication_store(root):
    # LocalStep always has a repo. Bare directories are also used by standalone tests.
    git = root / ".git"
    if not os.path.lexists(git):
        return root
    if git.is_file() and not git.is_symlink():
        with Repo(root) as repo:
            git = Path(repo.controldir()).absolute()
    if git.resolve(strict=True) != git.absolute() or not git.is_dir():
        raise WorkspaceConflict(".git")
    return git


def pending_publication(root):
    if not (root / ".git").exists():
        return None
    pending = publication_store(root) / PENDING
    if not os.path.lexists(pending):
        return None
    # A marker is evidence of an interrupted write. Never replay paths from a file.
    if not pending.is_dir() or pending.resolve() != pending.absolute():
        raise WorkspaceConflict(PENDING)
    entries = list(pending.iterdir())
    if len(entries) != 1 or len(entries[0].name) != 32 or not all(
            ch in "0123456789abcdef" for ch in entries[0].name):
        raise WorkspaceConflict(PENDING)
    if not entries[0].is_dir() or entries[0].resolve() != entries[0].absolute():
        raise WorkspaceConflict(PENDING)
    return entries[0].name


def require_finished(root):
    if pending_publication(root):
        raise WorkspaceConflict(PENDING, saved=publication_store(root) / PENDING)


def acknowledge_publication(root, expected):
    # Explicit comparison by the owner only. Preserve the entire directory.
    if not expected or pending_publication(root) != expected:
        raise WorkspaceConflict(PENDING)
    store = publication_store(root)
    target = store / ("loomis-kept-" + expected)
    if os.path.lexists(target):
        raise WorkspaceConflict(PENDING)
    (store / PENDING).rename(target)


def _rename_journal(source, target, receipt, recheck=None):
    # Windows readers can briefly hold a new journal directory open. Retry
    # only this metadata operation, never the model, command or file writes.
    for delay in (.025, .05, .1, .2, .4, None):
        try:
            source.rename(target)
            return
        except OSError as exc:
            if delay is None or getattr(exc, "winerror", None) not in {5, 32, 33}:
                raise
            time.sleep(delay)
            folder = source / receipt
            if (os.path.lexists(target) or not folder.is_dir()
                    or folder.resolve() != folder.absolute() or not (folder / "files.json").is_file()):
                raise WorkspaceConflict(PENDING) from exc
            if recheck is not None:
                recheck()


def install(root, private, before, changes):
    if not changes:
        return
    verify(root, before)
    store = publication_store(root)
    receipt = uuid4().hex
    stage = store / ("loomis-staging-" + receipt)
    pending = store / PENDING
    stage.mkdir()
    base = stage / receipt
    base.mkdir()
    folders = {}
    published = {}
    active = False
    name = next(iter(changes))

    def digest(v):
        return v[1].hex() if v is not None else None

    try:
        manifest = {}
        for index, (name, expected) in enumerate(changes.items()):
            path = regular(root, name)
            if os.name == "nt" and before[name] and not before[name][0] & stat.S_IWRITE:
                raise WorkspaceConflict(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            folder = base / str(index)
            folder.mkdir()
            folders[name] = folder
            manifest[str(index)] = {"path": name, "before": digest(before[name]), "after": digest(expected)}
            if expected is not None:
                new = folder / "result"
                copy2(regular(private, name), new)
                if version(new) != expected:
                    raise WorkspaceConflict(name)
        with (base / "files.json").open("x", encoding="utf-8") as stream:
            json.dump(manifest, stream, ensure_ascii=True, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        if os.path.lexists(pending):
            raise WorkspaceConflict(PENDING)
        _rename_journal(stage, pending, receipt, lambda: verify(root, before))
        active = True
        base = pending / receipt
        folders = {key: base / folder.name for key, folder in folders.items()}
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
        # An editor can save an earlier path while the last file is installed.
        def verify_publication():
            verify(root, changes)
            for key, folder in folders.items():
                if before[key] is not None and version(folder / "original") != before[key]:
                    raise WorkspaceConflict(key)

        verify_publication()
        _rename_journal(pending, stage, receipt, verify_publication)
    except (OSError, WorkspaceConflict) as exc:
        saved = None
        if active:
            for key, folder in reversed(folders.items()):
                try:
                    undo_publication(regular(root, key), folder, published.get(key))
                except (OSError, WorkspaceConflict):
                    pass
                for candidate in (folder / "original", folder / "withdrawn"):
                    if candidate.exists():
                        saved = candidate
            if saved:
                # Keep the marker and the path map until the owner has compared the files.
                raise WorkspaceConflict(getattr(exc, "path", name), saved=saved) from exc
            _rename_journal(pending, stage, receipt)
        raise WorkspaceConflict(getattr(exc, "path", name)) from exc
    finally:
        # A hard interruption leaves the active journal intact under .git.
        # Never recursively delete an unknown entry or another transaction.
        if stage.is_dir() and stage.resolve() == stage.absolute():
            base = stage / receipt
            for key, folder in folders.items():
                with suppress(OSError):
                    folder = base / folder.name
                    for part, expected in (("original", before[key]), ("result", changes[key])):
                        target = folder / part
                        if expected is not None and version(target) == expected:
                            target.unlink()
                    folder.rmdir()
            with suppress(OSError):
                if not any(p.name != "files.json" for p in base.iterdir()):
                    (base / "files.json").unlink(missing_ok=True)
                    base.rmdir()
                    stage.rmdir()


async def finish(operation):
    # A second cancellation must not release the temporary directory while a
    # shielded to_thread call is still publishing. Propagate cancellation last.
    task = asyncio.create_task(operation)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


class LocalStep:
    def __init__(self, bridge, baseline, pending, head, *, project=None, observed=None, adaptation=None):
        self.bridge = bridge
        self.project = project
        self.adaptation = adaptation
        self.manual = {}
        self.observed = observed if observed is not None else set()
        self.diagnostics = diagnostic_files.candidates(project, self.observed)
        self.archived = None
        self.root = bridge.workspace.resolve()
        self.baseline = baseline
        self.pending = pending
        self.head = head
        self.published = None
        self.private = None

    @asynccontextmanager
    async def workdir(self):
        async with scratch_directory("loomis-step-") as folder:
            self.private = private = Path(folder).resolve()
            self.published = {}
            inputs = await finish(asyncio.to_thread(copy_inputs, self.root, private, self.baseline, self.diagnostics))
            attempt = diagnostic_files.CommandOutputs(private)
            try:
                with attempt.observe():
                    yield private
            finally:
                self.private = None
                await finish(self.collect(private, inputs, attempt))

    async def collect(self, private, inputs, attempt):
        changes = await asyncio.to_thread(outputs, private, inputs)
        observed = (attempt.names | attempt.redirects.keys()) - attempt.edits
        allowed = diagnostic_files.candidates(self.project, observed)
        redirects = attempt.redirects.keys() & observed & allowed
        # The Git ignore rules of a private workspace can hide redirected logs.
        # Keep their bytes too, but never add them to the published changes.
        ignored = {attempt.redirects[key] for key in redirects
                   if attempt.redirects[key] not in changes and attempt.redirects[key] not in inputs
                   and (private / attempt.redirects[key]).is_file()}
        if not changes and not ignored:
            return
        try:
            self.observed.difference_update(attempt.edits)
            # Old profiles can lack provenance for well-known root logs.
            # A pending source claim must still pass the normal Git checks.
            eligible = {p for p, version in changes.items() if version and p not in self.pending
                        and (p.casefold() in observed or (p not in inputs and p.casefold() in self.diagnostics))}
            separate = await asyncio.to_thread(diagnostic_files.untracked, self.root, eligible, allowed)
            # A direct redirect in the scratch copy must never replace a staged
            # or tracked file either. Archive just that output. The original
            # stays in the source snapshot and keeps all normal Git checks.
            archived = separate | ignored | {p for p in eligible if p.casefold() in redirects}
            if archived:
                self.archived = await asyncio.to_thread(
                    diagnostic_files.archive, self.root, {name: regular(private, name) for name in archived},
                )
                self.observed.update(name.casefold() for name in separate)
                for name in archived:
                    changes.pop(name, None)
            if changes:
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
        if self.adaptation:
            await self.adaptation.refresh()
        current = await self.bridge.work_tree(refresh=paths)
        await self.bridge.require_base(self.head)
        # Check both snapshots: a dirty input could have become clean while
        # the model was running. Neither case grants ownership of its contents.
        before = {name: inputs.get(name) for name in paths}
        manual = set()
        if self.adaptation:
            manual = await asyncio.to_thread(self.adaptation.reconcile, private, changes, before,
                                              self.baseline, current)
        self.bridge.check_targets(self.baseline, paths - manual, self.pending)
        self.bridge.check_targets(current, paths - manual, self.pending)
        await asyncio.to_thread(install, self.root, private, before, changes)
        self.manual = {name: changes.pop(name) for name in manual if name in changes}
        if self.adaptation and self.manual:
            runtime = self.adaptation.runtime
            managed = set(self.manual) & runtime.local_files.keys() - runtime.owner_bases.keys()
            if managed or self.manual.keys() & runtime.owner_bases.keys():
                tree = await self.bridge.work_tree(refresh=set(self.manual))
                with Repo(self.root) as repo:
                    files = tree_files(repo, tree)
                verify(self.root, self.manual)
                self.adaptation.confirm(files, self.manual)
                for name in managed:
                    if files.get(name):
                        runtime.local_files[name] = files[name]
                        self.adaptation.accepted[name] = files[name]

    def verify(self):
        if self.manual:
            verify(self.root, self.manual)
        if self.published:
            verify(self.root, self.published)

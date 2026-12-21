"""Separate observed diagnostic output from deliverables in local attempts."""
from contextlib import contextmanager
from contextvars import ContextVar
import os
import re
from pathlib import Path, PureWindowsPath
from shutil import copyfileobj
from tempfile import mkdtemp

from dulwich.objects import Blob
from dulwich.repo import Repo

from worker.git_embedded import WorkspaceConflict, index_files, tree_files
from worker.sandbox import workspace_file


COMMANDS = {"pull", "push", "fetch", "clone", "sqlcmd", "dotnet", "dotnet-build",
            "build", "restore", "test", "publish", "dotnet-restore", "msbuild"}
OUTPUTS = frozenset(f"{prefix}{command}.{ext}" for command in COMMANDS
                    for prefix in (("", "git-", "git_") if command in {"pull", "push", "fetch", "clone"} else ("",))
                    for ext in ("err", "out", "log"))


# An executor sees a private workspace. Record only paths, never the command
# string, credentials or command output in the persisted project state.
_current = ContextVar("command_outputs", default=None)
_LOG_SUFFIXES = {".log", ".err", ".out", ".tmp", ".trace", ".stdout", ".stderr", ".binlog"}
_LOG_DIRS = {"log", "logs", "tmp", "temp", "diagnostics", ".logs", ".tmp"}
_TEMP_TEXT = re.compile(r"(?:temp|tmp|stdout|stderr|diagnostic|trace)(?:[-_. ][\w.-]+)?\.txt")


def output_path(name):
    """Only log-shaped paths can qualify, even when reloading saved state."""
    if (not isinstance(name, str) or not name or len(name) > 512
            or any(c in name for c in '\\:<>"|?*')):
        return False
    suffix = name.rsplit(".", 1)[-1].casefold()
    if suffix != "txt" and "." + suffix not in _LOG_SUFFIXES:
        return False
    parts = name.casefold().split("/")
    if any(not p or p.endswith((" ", ".")) or p in {".git", ".loomis"} or PureWindowsPath(p).is_reserved()
           or any(ord(c) < 32 for c in p) for p in parts):
        return False
    if len(parts) > 1 and not _LOG_DIRS.intersection(parts[:-1]):
        return False
    basename = parts[-1]
    return (Path(basename).suffix in _LOG_SUFFIXES or bool(_TEMP_TEXT.fullmatch(basename))
            or (len(parts) > 1 and basename.endswith(".txt")))


def candidates(project, observed=None):
    if not getattr(project, "workspace_path", None):
        return frozenset()
    text = "\n".join(getattr(project, key, None) or "" for key in
                     ("description", "spec_content", "plan_content", "test_command", "context_content")).casefold()
    if observed is None:
        observed = (getattr(project, "turn_state", None) or {}).get("command_outputs", ())
    paths = OUTPUTS.union(name.casefold() for name in observed if output_path(name))
    return frozenset(name for name in paths if name.rsplit("/", 1)[-1] not in text)


class CommandOutputs:
    """One private attempt. A later intentional file edit takes priority."""
    def __init__(self, private):
        self.private = private
        self.names = set()
        self.redirects = {}
        self.edits = set()

    @contextmanager
    def observe(self):
        token = _current.set(self)
        try:
            yield
        finally:
            _current.reset(token)


def record_file(target, *, redirect=False):
    attempt = _current.get()
    if attempt is None or not target.is_relative_to(attempt.private):
        return
    name = target.relative_to(attempt.private).as_posix()
    if output_path(name):
        if redirect:
            attempt.redirects[name.casefold()] = name
        else:
            attempt.edits.add(name.casefold())


def create_output_directory(target):
    attempt = _current.get()
    if attempt is not None and target.is_relative_to(attempt.private):
        name = target.relative_to(attempt.private).as_posix()
        if output_path(name):
            target.parent.mkdir(parents=True, exist_ok=True)


def record_command(workspace, before, after):
    attempt = _current.get()
    if attempt is None or attempt.private != workspace.resolve() or before is None or after is None:
        return
    # Compare only the files changed by this invocation. The private directory
    # has no concurrent user writes. A project copied into it is not evidence.
    for name, version in after[1].items():
        if before[1].get(name) != version and output_path(name):
            attempt.names.add(name.casefold())


def untracked(root, names, allowed):
    matches = {name for name in names if name.casefold() in allowed and output_path(name)}
    if not matches or not (root / ".git").exists():
        return set()
    with Repo(root) as repo:
        known = tree_files(repo, repo.refs.follow(b"HEAD")[-1]).keys() | index_files(repo).keys()
    reserved = {name.casefold() for name in known}
    result = set()
    for name in matches:
        path = root / name
        if name.casefold() in reserved or path.is_symlink() or path.resolve() != path.absolute():
            continue
        if not os.path.lexists(path) or (path.is_file() and path.stat().st_nlink == 1):
            result.add(name)
    return result


def archive(root, files):
    """Write into a new private folder. Never move or overwrite a project file."""
    if not files:
        return None
    # Imported here because the step publisher also calls this module.
    from worker.step_workspace import publication_store

    store = publication_store(root)
    if store == root:
        raise WorkspaceConflict(".git")
    folder = Path(mkdtemp(prefix="loomis-diagnostics-", dir=store))
    for name, data in files.items():
        if not output_path(name):
            raise WorkspaceConflict(name)
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if workspace_file(folder, name) != target:
            raise WorkspaceConflict(name)
        with target.open("xb") as stream:
            if isinstance(data, Path):
                with data.open("rb") as source:
                    copyfileobj(source, stream)
            else:
                stream.write(data)
    return folder


def detach_legacy(root, project, pending, recovery):
    """Preserve prior agent blobs before releasing stale claims from older builds."""
    versions = [pending, recovery.get("step_files", {}), recovery.get("pending_before", {})]
    paths = untracked(root, set().union(*versions), candidates(project))
    if not paths:
        return set()
    saved = set()
    with Repo(root) as repo:
        for group in versions:
            for name in paths & group.keys():
                version = group[name]
                if version is None:
                    continue
                oid = version[1]
                if (name, oid) in saved:
                    continue
                if not re.fullmatch("[a-f0-9]{40}", oid):
                    raise WorkspaceConflict(name)
                try:
                    blob = repo[oid.encode()]
                except KeyError as exc:
                    raise WorkspaceConflict(name) from exc
                if not isinstance(blob, Blob):
                    raise WorkspaceConflict(name)
                archive(root, {name: blob.data})
                saved.add((name, oid))
    return paths


def paused_output(project):
    recovery = ((getattr(project, "turn_state", None) or {}).get("recovery") or {})
    if (recovery.get("pause_code") != "workspace_conflict" or recovery.get("in_flight")
            or not recovery.get("step_checkpoint") or "head" not in recovery):
        return None
    match = re.match(r"Конфликт изменений в ([^\r\n]+?)\. ", recovery.get("pause_reason") or "")
    if match and match[1].casefold() in candidates(project):
        return match[1]
    return None

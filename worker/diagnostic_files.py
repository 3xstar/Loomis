"""Keep transient command redirects separate from project changes.

Only untracked root files with known command names are candidates. A named
deliverable, staged file or tracked path always follows normal ownership rules.
"""
import os
import re
from pathlib import Path
from shutil import copyfileobj
from tempfile import mkdtemp

from dulwich.objects import Blob
from dulwich.repo import Repo

from worker.git_embedded import WorkspaceConflict, index_files, tree_files


COMMANDS = {"pull", "push", "fetch", "clone", "sqlcmd", "dotnet", "dotnet-build"}
OUTPUTS = frozenset(f"{prefix}{command}.{ext}" for command in COMMANDS
                    for prefix in (("", "git-", "git_") if command in {"pull", "push", "fetch", "clone"} else ("",))
                    for ext in ("err", "out"))


def candidates(project):
    if not getattr(project, "workspace_path", None):
        return frozenset()
    text = "\n".join(getattr(project, key, None) or "" for key in
                     ("description", "spec_content", "plan_content", "test_command", "context_content")).casefold()
    return frozenset(name for name in OUTPUTS if name not in text)


def untracked(root, names, allowed):
    matches = {name for name in names if name.isascii() and name.lower() in allowed}
    if not matches or not (root / ".git").exists():
        return set()
    with Repo(root) as repo:
        known = tree_files(repo, repo.refs.follow(b"HEAD")[-1]).keys() | index_files(repo).keys()
    reserved = {name.casefold() for name in known}
    result = set()
    for name in matches:
        path = root / name
        if name.lower() in reserved or path.is_symlink() or path.resolve() != path.absolute():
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
        if not name.isascii() or name.lower() not in OUTPUTS:
            raise WorkspaceConflict(name)
        with (folder / name).open("xb") as stream:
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
    match = re.match(r"Конфликт изменений в ([a-zA-Z_.-]+)\. ", recovery.get("pause_reason") or "")
    if match and match[1].lower() in candidates(project):
        return match[1]
    return None

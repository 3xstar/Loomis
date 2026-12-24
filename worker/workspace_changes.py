"""Reconcile local owner edits without staging them or treating them as model output."""
import asyncio
from difflib import SequenceMatcher
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory, mkdtemp

from dulwich.objects import Blob
from dulwich.repo import Repo

from worker.git_embedded import WorkspaceConflict, index_files, tree_files
from worker.step_workspace import install, publication_store, regular, require_finished, version


TEXT = {".cs", ".csproj", ".sln", ".slnx", ".xaml", ".sql", ".md", ".txt", ".py", ".js", ".ts",
        ".jsx", ".tsx", ".html", ".css", ".java", ".cpp", ".h", ".rs", ".go", ".vue", ".fs", ".vb"}
REMOVAL = re.compile(r"удал|переимен|перемест|заменить файл|убрать файл|\b(?:delete|remove|rename|move)\b", re.I)


def suitable(path):
    return (Path(path).suffix.casefold() in TEXT and not any(
        p.startswith(".") or p.casefold() in {"bin", "obj", "vendor", "node_modules", "dist", "build"}
        for p in Path(path).parts))


def blob(repo, entry):
    if not entry or entry[0] != 0o100644 or not re.fullmatch("[0-9a-f]{40}", entry[1]):
        return None
    obj = repo[entry[1].encode()]
    if not isinstance(obj, Blob) or obj.raw_length() > 1024 * 1024:
        return None
    return obj.data


def text_lines(data):
    if data is None or len(data) > 1024 * 1024 or b"\0" in data:
        return None
    try:
        data.decode("utf8")
    except UnicodeError:
        return None
    plain = data.replace(b"\r\n", b"\n")
    if b"\r" in plain or plain.count(b"\n") > 5000:
        return None
    return plain.splitlines(keepends=True)


def edits(base, updated):
    return [(i, j, updated[k:l]) for op, i, j, k, l in
            SequenceMatcher(None, base, updated, autojunk=False).get_opcodes() if op != "equal"]


def project_ranges(old, new, protected, *, owner):
    """Translate line intervals, including zero-width deletion boundaries.

    Owner changes extend protection. Executor edits may shift existing
    intervals but may never consume one. Coordinates refer to the last
    verified publication, not HEAD (which deliberately lacks manual work).
    """
    ranges = []
    for a, b in protected:
        if not 0 <= a <= b <= len(old):
            raise ValueError("Invalid owner interval")
    for op, i, j, k, end in SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if op == "equal":
            for a, b in protected:
                start, stop = max(a, i), min(b, j)
                if start < stop or (a == b and i <= a <= j):
                    ranges.append((start + k - i, stop + k - i))
        elif owner:
            ranges.append((k, end))
        elif any(max(i, a) < min(j, b) or (i == j and a < i < b)
                 or (a == b and i <= a <= j) for a, b in protected):
            return None
    return [list(pair) for pair in sorted(set(ranges))]


def merge_text(original, owner, proposal, *, already_read=False):
    """Keep owner's line endings. Combine independent hunks only, with no conflict markers."""
    base, live, new = map(text_lines, (original, owner, proposal))
    if base is None or not live or not new or not base:
        return None
    if live == new:
        return owner
    if new == base and live != base:
        return None
    crlf = b"\r\n" in owner
    if crlf and b"\n" in owner.replace(b"\r\n", b""):
        return None
    if already_read:
        # The proposal originates from the current file. Permit neighbouring
        # edits only when every owner hunk in that file survives unchanged.
        protected = project_ranges(base, live, [], owner=True)
        if project_ranges(live, new, protected, owner=False) is None:
            return None
        return b"".join(new).replace(b"\n", b"\r\n") if crlf else proposal
    local = edits(base, live)
    changes = local.copy()
    for change in edits(base, new):
        if change in local:
            continue
        i, j, _ = change
        for start, end, _ in local:
            if max(i, start) < min(j, end) or (i == j and start <= i <= end) or (
                    start == end and i <= start <= j):
                return None
        changes.append(change)
    merged = base.copy()
    for i, j, lines in sorted(changes, reverse=True):
        merged[i:j] = lines
    value = b"".join(merged)
    return value.replace(b"\n", b"\r\n") if crlf else value


def keep(root, path, **versions):
    folder = Path(mkdtemp(prefix="loomis-edits-", dir=publication_store(root)))
    for kind, data in versions.items():
        target = regular(folder, f"{kind}/{path}")
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            stream.write(data)
    return folder


class WorkspaceChanges:
    def __init__(self, bridge, runtime, steps):
        self.bridge = bridge
        self.root = bridge.workspace.resolve()
        self.runtime = runtime
        self.steps = steps
        self.messages = []
        self.accepted = {}
        self.overlaps = {}
        self.publications = {}
        self.restored = set()

    def managed(self):
        return (set(self.runtime.result_files) | self.runtime.pending_files.keys()
                | self.runtime.owner_bases.keys() | self.runtime.local_files.keys())

    def check_staged_edits(self, paths):
        attempted = {os.path.normcase(path) for path in paths if isinstance(path, str)}
        affected = [path for path in self.managed() if os.path.normcase(path) in attempted]
        if affected:
            with Repo(self.root) as repo:
                head = tree_files(repo, self.runtime.recovery["head"])
                index = index_files(repo)
                for path in sorted(affected):
                    if index.get(path) != head.get(path):
                        raise WorkspaceConflict(path)

    def required(self, path, feedback):
        n = self.runtime.plan_step
        task = self.steps[n][2] if n < len(self.steps) else ""
        if REMOVAL.search(task) or REMOVAL.search(self.runtime.answer or ""):
            return False
        key = path.casefold()
        for _, name, description in reversed(self.steps[:n + 1]):
            if (name.replace("\\", "/").casefold() == key or
                    key in description.replace("\\", "/").casefold()):
                return not REMOVAL.search(description)
        if key.endswith(".cs") and re.search(r"\bCS(?:0246|0103|2001)\b", feedback):
            return bool(re.search(r"\b" + re.escape(Path(path).stem) + r"\b", feedback, re.I))
        return False

    def remember(self, path, base, current):
        # Drop a stale claim before the Git commit. Never turn a manual version
        # into the executor's pending result, including after a restart.
        runtime = self.runtime
        runtime.owner_bases[path] = tuple(base)
        self.accepted[path] = current
        runtime.pending_files.pop(path, None)
        for key in ("step_files", "pending_before"):
            if key in runtime.recovery:
                runtime.recovery[key] = {p: v for p, v in runtime.recovery[key].items() if p != path}

    async def refresh(self, *, feedback="", tree=None):
        if not self.managed():
            return False
        head = self.runtime.recovery["head"]
        await self.bridge.require_base(head)
        tree = tree or await self.bridge.work_tree()
        return await asyncio.to_thread(self._refresh, head, tree, feedback)

    def _refresh(self, head, tree, feedback):
        require_finished(self.root)
        runtime = self.runtime
        recovered = False
        with Repo(self.root) as repo:
            saved = tree_files(repo, head)
            index = index_files(repo)
            current = tree_files(repo, tree)
            # Never recreate a pre-existing owner's file from an old commit.
            initial = tree_files(repo, runtime.review_base) if runtime.review_base else {}
            for path in sorted(self.managed()):
                if not suitable(path) or index.get(path) != saved.get(path):
                    continue
                entry = runtime.pending_files.get(path, runtime.local_files.get(path, saved.get(path)))
                if entry and entry == current.get(path) and path in runtime.owner_bases:
                    self.accepted[path] = entry
                if (not entry or entry == current.get(path)
                        or (path in current and self.accepted.get(path) == current[path])):
                    continue
                target = regular(self.root, path)
                original = blob(repo, entry)
                if text_lines(original) is None:
                    continue
                if path in current:
                    if current[path][0] != entry[0] or not target.is_file() or target.stat().st_size > 1024 * 1024:
                        continue
                    owner = target.read_bytes()
                    if not text_lines(owner):
                        continue
                    if path not in runtime.owner_bases:
                        keep(self.root, path, original=original, owner=owner)
                        self.messages.append(f"Учёл ваши изменения в «{path}». Этот файл останется вне автокоммита.")
                    self.remember(path, runtime.owner_bases.get(path, entry), current[path])
                    continue
                if (path in initial or path in runtime.owner_bases or not runtime.review_base
                        or path in runtime.recovery.get("restored_files", ())
                        or os.path.lexists(target) or not target.parent.is_dir()
                        or path in self.restored or not self.required(path, feedback)):
                    continue
                # A new file with the same contents or a similar name can be a
                # move. A staged deletion was already excluded by the index check.
                if any(v == entry or (p not in saved and p not in runtime.pending_files
                                      and Path(p).suffix.casefold() == Path(path).suffix.casefold())
                       for p, v in current.items()):
                    continue
                with TemporaryDirectory(prefix="loomis-recover-") as directory:
                    private = Path(directory).resolve()
                    copy = regular(private, path)
                    copy.parent.mkdir(parents=True, exist_ok=True)
                    copy.write_bytes(original)
                    install(self.root, private, {path: None}, {path: version(copy)})
                self.restored.add(path)
                runtime.recovery["restored_files"] = [*runtime.recovery.get("restored_files", ()), path]
                self.messages.append(f"Восстановил нужный для проекта файл «{path}» из сохранённой версии.")
                recovered = True
        return recovered

    def protected(self, repo, path, original, live):
        receipt = self.runtime.owner_lines.get(path)
        if receipt is None:
            # RC15 cannot distinguish its own old edits. Protect the full
            # difference, even if that occasionally requires a manual pause.
            return project_ranges(text_lines(original), live, [], owner=True)
        try:
            previous = text_lines(blob(repo, (0o100644, receipt["blob"])))
            if not previous:
                raise ValueError
            return project_ranges(previous, live, receipt["ranges"], owner=True)
        except (ValueError, TypeError, KeyError, IndexError) as error:
            raise WorkspaceConflict(path) from error

    def confirm(self, files, manual):
        """Advance ownership only for bytes verified after the atomic install."""
        confirmed = {}
        with Repo(self.root) as repo:
            for path in manual:
                if path not in self.publications:
                    continue
                expected, ranges = self.publications[path]
                entry = files.get(path)
                if not entry or text_lines(blob(repo, entry)) != expected:
                    raise WorkspaceConflict(path)
                confirmed[path] = {"blob": entry[1], "ranges": ranges}
        self.runtime.owner_lines.update(confirmed)
        self.accepted.update({path: files[path] for path in confirmed})

    def reconcile(self, private, changes, before, baseline, current):
        """Called inside the normal checked publication. Keep the same atomic installer."""
        manual = set()
        with Repo(self.root) as repo:
            head = tree_files(repo, self.runtime.recovery["head"])
            index = index_files(repo)
            past = tree_files(repo, baseline)
            now = tree_files(repo, current)
            for path in changes.keys() & self.managed():
                if not suitable(path) or index.get(path) != head.get(path):
                    continue
                base = (self.runtime.owner_bases.get(path) or self.runtime.pending_files.get(
                    path, self.runtime.local_files.get(path, head.get(path))))
                if not base or not now.get(path) or not past.get(path) or not changes[path]:
                    if path in self.runtime.owner_bases:
                        raise WorkspaceConflict(path)
                    continue
                if path not in self.runtime.owner_bases and past[path] == now[path] == base:
                    if path in self.runtime.local_files:
                        manual.add(path)
                    continue
                target = regular(self.root, path)
                proposed = regular(private, path)
                stamp = version(target)
                if (not stamp or not before[path] or stamp[0] != before[path][0]
                        or max(target.stat().st_size, proposed.stat().st_size) > 1024 * 1024):
                    raise WorkspaceConflict(path)
                original = blob(repo, base)
                owner, agent = target.read_bytes(), proposed.read_bytes()
                if not original or not text_lines(owner) or not text_lines(agent) or version(target) != stamp:
                    raise WorkspaceConflict(path)
                live = text_lines(owner)
                if text_lines(blob(repo, now[path])) != live:
                    raise WorkspaceConflict(path)
                protected = self.protected(repo, path, original, live)
                # A second concurrent owner edit can require a fresh attempt.
                # Do not use stale proposal coordinates against the live file.
                merged = None
                if past[path] == now[path]:
                    merged = merge_text(owner, owner, agent, already_read=True)
                elif past[path] == base and path not in self.runtime.owner_lines:
                    merged = merge_text(original, owner, agent)
                if merged is not None:
                    lines = text_lines(merged)
                    ranges = project_ranges(live, lines, protected, owner=False) if lines else None
                    if ranges is None:
                        merged = None
                    else:
                        self.publications[path] = (lines, ranges)
                folder = keep(self.root, path, original=original, owner=owner, proposal=agent)
                self.remember(path, base, now[path])
                manual.add(path)
                if merged is None:
                    self.overlaps[path] = folder
                    changes.pop(path)
                    before.pop(path)
                    continue
                proposed.write_bytes(merged)
                changes[path] = version(proposed)
                before[path] = stamp
                self.messages.append(f"Сохранил ваши правки и согласовал изменения в «{path}». "
                                     f"Файл остаётся вне автокоммита. Копии версий в {folder}")
        return manual

import asyncio
import os
import re
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from time import time_ns
from uuid import uuid4

from dulwich.index import Index, IndexEntry
from dulwich.repo import Repo
from emoji import replace_emoji

from worker.git_embedded import WorkspaceConflict, index_files, run_embedded_git, selected_tree, tree_files
from worker.processes import preflight_check_tool, run_process
from worker.sandbox import workspace_file
from worker.tools import resolve_tool_binary
from worker.step_workspace import require_finished


PROJECT_METADATA = ("SPEC.md", "PLAN.md", "Project_context.md")
DOCUMENT_EXTENSIONS = {".docx", ".md", ".rst", ".txt", ".pdf", ".odt"}
CONVENTIONAL_SUBJECT = re.compile(
    r"(?:feat|fix|docs|test|refactor|build|chore|perf|style|ci|revert)(?:\([\w.-]+\))?!?: "
    r"([^\x00-\x1f\x7f]{4,110})"
)
FORBIDDEN_SUBJECT_TEXT = re.compile(
    r"ход\s+выполнения|шаг\s+разработки|gpt|claude|codex|gemini|glm|deepseek|"
    r"qwen|llama|mistral|grok|kimi|copilot|"
    r"\b(?:commit_msg|loomis_\w+)\b", re.IGNORECASE,
)
PAST_SUBJECT = re.compile(
    r"(?:добавлен|обновлён|обновлен|удалён|удален|исправлен|изменён|изменен|"
    r"подготовлен|проверен|создан|собран|настроен|перенесён|перенесен|"
    r"сохранён|сохранен|реализован|восстановлен|оптимизирован|заменён|заменен)"
    r"[аоы]?\s+\S", re.IGNORECASE,
)
SUBJECT_DIRECTIVE = re.compile(
    r"\b(?:нужно|надо|необходимо|следует|требуется|"
    r"[а-яё]{3,}(?:ать|ять|ить|еть|уть|оть|ыть|чь|ться|айте|яйте|ите|ься))\b", re.IGNORECASE,
)
MILESTONE_SUBJECT_TEXT = re.compile(
    r"контрольн\w*\s+точ\w*|\bcheck[ -]?points?\b|\b\d+\s*/\s*\d+\b|\b(?:нейросет\w*|ИИ|AI)\b",
    re.IGNORECASE,
)


def is_github_repo(url: str) -> bool:
    return bool(re.fullmatch(r"https://github\.com/[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", url, re.IGNORECASE)
                and url.rsplit("/", 1)[-1] not in {".", ".."})


def add_default_gitignore(workspace: Path) -> None:
    path = workspace / ".gitignore"
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink > 1)):
        raise ValueError("Expected a regular .gitignore without links")
    original = path.read_bytes() if path.exists() else b""
    missing = [rule for rule in (b"__pycache__/", b"*.pyc", b".env") if rule not in original.splitlines()]
    if missing:
        with path.open("ab") as stream:
            if original and not original.endswith(b"\n"):
                stream.write(b"\n")
            stream.write(b"\n".join(missing) + b"\n")


_write_guard = ContextVar("loomis_write_guard", default=None)


def check_file_write(path):
    guard = _write_guard.get()
    if guard:
        guard(path)


class GitTransportError(OSError):
    pass


class GitBridge:
    def __init__(self, workspace: Path, project_id: int):
        self.workspace = workspace
        self._probed_git = None
        self.branch = f"loomis/project-{project_id}"
        self.tags = f"loomis/project-{project_id}/"

    async def system_git(self):
        return await asyncio.to_thread(resolve_tool_binary, "git")

    async def git(self, *args, allowed=(0,), env=None):
        if args[0] == "status":
            env = dict(env or os.environ, GIT_OPTIONAL_LOCKS="0")
        executable = await self.system_git()
        if executable is not None:
            try:
                # Avoid spawning a second Git process for every command in a step.
                # A replaced executable must pass the probe again. The real command
                # still has its own timeout and error handling.
                info = Path(executable).stat()
                identity = (str(executable), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
                if self._probed_git != identity:
                    await preflight_check_tool("git", binary=executable, environment=env)
                    self._probed_git = identity
                code, out, err = await run_process(
                    (executable, "-c", "core.hooksPath=.git/loomis-disabled-hooks", *args),
                    directory=self.workspace, timeout=45, environment=env, idle_tool="git", output_limit=None,
                )
            except FileNotFoundError:
                executable = None
        if executable is None:
            try:
                pending = asyncio.create_task(asyncio.to_thread(run_embedded_git, self.workspace, args, allowed, env))
                try:
                    return await asyncio.shield(pending)
                except asyncio.CancelledError:
                    await asyncio.gather(pending, return_exceptions=True)
                    raise
            except Exception as exc:
                if args[0] in {"fetch", "pull", "push"} and isinstance(exc, OSError):
                    raise GitTransportError("Встроенный Git не смог связаться с удалённым репозиторием.") from exc
                raise RuntimeError(f"Встроенный Git: {exc}") from exc
        if code not in allowed:
            message = err.strip() or "Git operation failed"
            if args[0] in {"fetch", "pull", "push"} and re.search(
                r"could not resolve (?:host|proxy|hostname)|failed to connect|"
                r"connection (?:refused|reset|timed out)|network is unreachable",
                message, re.IGNORECASE,
            ):
                raise GitTransportError(message)
            raise RuntimeError(message)
        if "-z" in args or (args[0] == "status" and "--short" in args):
            return out.rstrip("\r\n") if "-z" not in args else out
        return out.strip()

    async def initialize(self):
        await asyncio.to_thread(require_finished, self.workspace)
        if not (self.workspace / ".git").exists():
            await self.git("init")
            # A generated untracked file is indistinguishable from user input
            # after a restart. Bootstrap only repository-local ignore rules.
            await self._exclude([b"/.loomis/", b"__pycache__/", b"*.pyc", b".env"])
        if await self.git("rev-parse", "--show-prefix"):
            raise RuntimeError("The workspace must be the repository root")

    async def link_origin(self, url: str):
        await self.initialize()
        remotes = (await self.git("remote")).splitlines()
        action = "set-url" if "origin" in remotes else "add"
        await self.git("remote", action, "--", "origin", url)

    async def prepare(self):
        await self.initialize()
        if await self.git("branch", "--show-current") != self.branch:
            existing = await self.git("branch", "--list", self.branch)
            if existing:
                if await self.git("status", "--porcelain", "--untracked-files=all", "--ignored"):
                    raise WorkspaceConflict(self.branch)
                await self.git("switch", self.branch)
            else:
                await self.git("switch", "-c", self.branch)
        await self.clean_project_metadata()

    async def clean_project_metadata(self):
        if not self.workspace.is_dir():
            return
        if (self.workspace / ".git").exists():
            await self.initialize()
            await self._exclude([b"/.loomis/"])

    async def _exclude(self, rules):
        exclude = self.workspace / await self.git("rev-parse", "--git-path", "info/exclude")
        if exclude.resolve() != exclude.absolute() or (exclude.exists() and (
            not exclude.is_file() or exclude.stat().st_nlink > 1
        )):
            raise WorkspaceConflict("info/exclude")
        exclude.parent.mkdir(parents=True, exist_ok=True)
        current = exclude.read_bytes() if exclude.exists() else b""
        missing = [rule for rule in rules if rule not in current.splitlines()]
        if missing:
            with exclude.open("ab") as stream:
                stream.write((b"\n" if current and not current.endswith(b"\n") else b"")
                             + b"\n".join(missing) + b"\n")

    def clean_workspace(self, *, final=False, deliverable=None):
        # Scratch objects belong to their TemporaryDirectory. No project path is disposable.
        if final and deliverable:
            root = self.workspace.resolve(strict=True)
            path = workspace_file(root, deliverable)
            if path != root / deliverable or not path.is_file():
                raise ValueError(f"Итоговый файл {deliverable} отсутствует или находится по ссылке.")

    @asynccontextmanager
    async def work_index(self, *, refresh=None):
        await asyncio.to_thread(require_finished, self.workspace)
        with TemporaryDirectory(prefix="loomis-index-") as folder:
            index = Path(folder) / "index"
            with Repo(self.workspace) as repo:
                source = Path(repo.index_path())
                if source.exists():
                    copyfile(source, index)
            env = dict(os.environ, GIT_INDEX_FILE=str(index))
            await self.git("add", "-A", env=env)
            if source.exists() and await self.system_git() is not None:
                # A freshly copied index may look newer than an equal-size edit.
                # Ask Git itself to re-read content (including clean/EOL rules).
                # The embedded backend already compares normalized blob contents.
                paths = ["."] if refresh is None else self._existing_paths(index, refresh)
                if paths:
                    await self.git("add", "--renormalize", "--", *paths,
                                   env=dict(env, GIT_LITERAL_PATHSPECS="1"))
            yield env

    def _existing_paths(self, index_path, paths):
        # A normal add may omit ignored paths or record a deletion.
        # Never force untracked/ignored files into the publication index.
        index = Index(str(index_path))
        return sorted(path for path in paths if path.encode() in index
                      and (self.workspace / path).is_file() and not (self.workspace / path).is_symlink())

    async def work_tree(self, *, refresh=None):
        async with self.work_index(refresh=refresh) as env:
            return await self.git("write-tree", env=env)

    async def work_diff(self, baseline, *options):
        async with self.work_index() as env:
            return await self.git("diff", "--cached", "--no-ext-diff", *options, baseline, "--", ".", env=env)

    @contextmanager
    def protect_writes(self, baseline, pending, *, step=None):
        root = self.workspace.resolve()

        def check(target):
            if step and step.private and target.is_relative_to(step.private):
                return  # The entire private delta is checked at publication.
            path = target.relative_to(root).as_posix()
            self.check_targets(baseline, [path], pending)

        token = _write_guard.set(check)
        try:
            yield
        finally:
            _write_guard.reset(token)

    def check_targets(self, baseline, paths, pending):
        """Reject pre-existing local changes before an executor can overwrite them."""
        with Repo(self.workspace) as repo:
            head = tree_files(repo, repo.refs.follow(b"HEAD")[-1])
            index = index_files(repo)
            initial = tree_files(repo, baseline)
        root = self.workspace.resolve()
        for path in set(paths) | pending.keys():
            target = workspace_file(root, path)
            expected = pending.get(path, head.get(path))
            if (target != root / path or (root / path).is_symlink()
                    or index.get(path) != head.get(path)
                    or initial.get(path) != expected or target.exists() != bool(expected)
                    or (target.exists() and (not target.is_file() or target.stat().st_nlink > 1))):
                raise WorkspaceConflict(path)

    async def step_results(self, baseline, paths, pending):
        paths = set(paths)
        current = await self.work_tree(refresh=paths | pending.keys())
        with Repo(self.workspace) as repo:
            before = tree_files(repo, baseline)
            after = tree_files(repo, current)
            head = tree_files(repo, repo.refs.follow(b"HEAD")[-1])
            index = index_files(repo)
        results = {}
        for path in pending.keys() - paths:
            if after.get(path) != pending[path]:
                raise WorkspaceConflict(path)
        for path in sorted(paths):
            if before.get(path) == after.get(path):
                continue
            if (before.get(path) != pending.get(path, head.get(path))
                    or index.get(path) != head.get(path)
                    or (after.get(path) and after[path][0] not in (0o100644, 0o100755))):
                raise WorkspaceConflict(path)
            results[path] = after.get(path)
        return results

    async def write_commit(self, *args):
        name = (await self.git("config", "--get", "user.name", allowed=(0, 1))).strip()
        email = (await self.git("config", "--get", "user.email", allowed=(0, 1))).strip()
        if not name or not email:
            if await self.system_git() is not None:
                raise RuntimeError(
                    "Для автокоммита укажите user.name и user.email в настройках Git текущего репозитория "
                    "(git config --local user.name и git config --local user.email со своими значениями)."
                )
            name, email = name or "Loomis", email or "loomis@localhost"
        env = dict(os.environ, GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email,
                   GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=email)
        return await self.git("-c", f"user.name={name}", "-c", f"user.email={email}", *args, env=env)

    @contextmanager
    def locked_index(self):
        """Keep the user's index untouched until the matching ref update succeeds."""
        with Repo(self.workspace) as repo:
            index = Path(repo.index_path())
        lock = index.with_name(index.name + ".lock")
        try:
            lock.touch(exist_ok=False)
        except FileExistsError as exc:
            raise WorkspaceConflict("index.lock") from exc
        published = False
        try:
            with TemporaryDirectory(prefix="loomis-stage-") as folder:
                staged = Path(folder) / "index"
                if index.exists():
                    copyfile(index, staged)

                async def publish(*ref_args, update_index=True):
                    nonlocal published
                    if update_index:
                        copyfile(staged, lock)
                    await self.git("update-ref", *ref_args)
                    if update_index:
                        lock.replace(index)
                        published = True

                async def finish(*args, **kwargs):
                    task = asyncio.create_task(publish(*args, **kwargs))
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError:
                        await task
                        raise

                yield staged, finish
        finally:
            if not published:
                lock.unlink(missing_ok=True)

    async def commit(self, subject=None, *, forbidden_names=(), final=False, deliverable=None, checkpoint=None,
                     fixed_count=False, results=None, expected_head=None):
        if results is None:
            raise WorkspaceConflict("списке результатов шага")
        self.clean_workspace(final=final, deliverable=deliverable)
        head = await self.head()
        if expected_head is not None and head != expected_head:
            raise WorkspaceConflict("HEAD")
        with self.locked_index() as (staged, publish):
            if results:
                env = dict(os.environ, GIT_INDEX_FILE=str(staged))
                await self.git("--literal-pathspecs", "add", "-A", "--", *results, env=env)
                paths = self._existing_paths(staged, results)
                if paths and await self.system_git() is not None:
                    # Never trust a copied stat cache when publishing a verified result.
                    # Restrict the refresh to result paths; keep selected_tree's checks.
                    await self.git("--literal-pathspecs", "add", "--renormalize", "--", *paths, env=env)
            tree, changes = selected_tree(self.workspace, staged, head, results)
            if not changes and not (fixed_count or final):
                return False
            subject = self.commit_subject(changes, subject, forbidden_names, fixed_count)
            trailer = ("-m", f"Loomis-Checkpoint: {checkpoint}") if checkpoint else ()
            parent = ("-p", head) if head else ()
            revision = await self.write_commit("commit-tree", tree, *parent, "-m", subject, *trailer)

            if checkpoint and expected_head is not None:
                await self.require_base(expected_head)
            await publish("HEAD", revision, head or "0" * len(revision), update_index=bool(changes))
            return True

    @staticmethod
    def commit_subject(staged, subject, forbidden_names, fixed_count):
        if not staged:
            return "chore: завершена работа без изменений в файлах"
        forbidden = [FORBIDDEN_SUBJECT_TEXT.pattern]
        if fixed_count:
            forbidden.append(MILESTONE_SUBJECT_TEXT.pattern)
        forbidden.extend(rf"(?<!\w){re.escape(name)}(?!\w)" for name in forbidden_names if name)
        names = re.compile("|".join(forbidden), re.IGNORECASE)
        subject = (replace_emoji(subject or "", replace="") if fixed_count else (subject or "")).strip()
        match = CONVENTIONAL_SUBJECT.fullmatch(subject)
        if not match or names.search(subject) or not PAST_SUBJECT.match(match[1]) or SUBJECT_DIRECTIVE.search(match[1]):
            fields = staged.split("\0")
            groups = {}
            for status, path in zip(fields[::2], fields[1::2]):
                groups.setdefault(status, []).append(Path(path))
            is_docs = all(path.suffix.lower() in DOCUMENT_EXTENSIONS
                          for paths in groups.values() for path in paths)
            kind = "docs" if is_docs else ("feat" if "A" in groups else "fix")
            labels = {"A": "добавлены", "M": "обновлены", "D": "удалены", "T": "изменён тип файлов"}
            parts = []
            for status, paths in groups.items():
                examples = [path.name for path in paths if not names.search(path.name)
                            and path.name.isprintable()
                            and (not fixed_count or replace_emoji(path.name, replace="") == path.name)]
                files = ", ".join(examples[:3])[:60] or ("документы проекта" if is_docs else "файлы проекта")
                parts.append(f"{labels.get(status, 'обновлены')} {files}")
            subject = f"{kind}: {', '.join(parts)[:110].rstrip(', ')}"
        return subject

    async def head(self):
        return await self.git("rev-parse", "--verify", "HEAD", allowed=(0, 128))

    async def require_base(self, expected):
        if await self.head() != expected or await self.git("branch", "--show-current") != self.branch:
            raise WorkspaceConflict("HEAD")

    async def snapshot(self, *, cleanup=True):
        if cleanup:
            await self.clean_project_metadata()
            self.clean_workspace()
        tree = await self.work_tree()
        head = await self.head()
        if head and tree == await self.git("rev-parse", "HEAD^{tree}"):
            return head
        return await self.write_commit("commit-tree", tree, "-m", "chore: сохранён снимок рабочей области")

    async def checkpoint(self, *, planning=False):
        await self.clean_project_metadata()
        source = await self.work_tree()
        prefix = f"loomis/planning-{self.branch.removeprefix('loomis/project-')}/" if planning else self.tags
        tag = f"{prefix}{time_ns()}-{uuid4().hex}"
        await self.git("tag", tag, source)
        return tag

    def recorded_changes(self, source, revision):
        with Repo(self.workspace) as repo:
            before = tree_files(repo, source)
            after = tree_files(repo, revision)
        return {p: after.get(p) for p in before.keys() | after.keys() if before.get(p) != after.get(p)}

    async def undo_step_commit(self, source, current, base):
        # Only the commit with the saved step marker can reach here. Leave other index entries intact.
        results = self.recorded_changes(base, current)
        with Repo(self.workspace) as repo:
            previous = tree_files(repo, base)
        with self.locked_index() as (staged, publish):
            restored = Index(str(staged))
            for path in results:
                key = path.encode()
                if path in previous:
                    mode, sha = previous[path]
                    restored[key] = IndexEntry(0, 0, 0, 0, mode, 0, 0, 0, sha.encode())
                elif key in restored:
                    del restored[key]
            restored.write()
            await self.restore_results(source, results)
            if base:
                await publish("HEAD", base, current)
            else:
                await publish("-d", "HEAD", current)

    async def restore_results(self, source, results):
        if not results:
            return
        current = await self.work_tree()
        with Repo(self.workspace) as repo:
            files = tree_files(repo, current)
            index = index_files(repo)
            head = tree_files(repo, repo.refs.follow(b"HEAD")[-1])
        for path, version in results.items():
            if index.get(path) != head.get(path) or files.get(path) != (tuple(version) if version else None):
                raise WorkspaceConflict(path)
        changed = self.recorded_changes(source, current)
        await self.restore(source, [p for p in results if p in changed])

    async def restore(self, source, paths=None):
        if paths is not None and not paths:
            return
        async with self.work_index() as env:
            if await self.git("write-tree", env=env) != await self.git("rev-parse", f"{source}^{{tree}}"):
                await self.git("--literal-pathspecs", "restore", f"--source={source}", "--staged", "--worktree",
                               "--", *(paths or ["."]), env=env)

    async def rollback_last_step(self, paths, pending):
        tags = (await self.git("tag", "--list", f"{self.tags}*", "--sort=-refname")).splitlines()
        if not tags:
            raise ValueError("Нет точки отката.")
        tag = tags[0]
        current = await self.work_tree()
        changed = list(self.recorded_changes(tag, current).keys() & set(paths))
        self.check_targets(current, changed, pending)
        await self.restore(tag, changed)
        await self.git("tag", "-d", tag)

    async def commits(self):
        if not (self.workspace / ".git").exists() or not await self.head():
            return []
        output = await self.git("log", "-z", "--format=%H%x00%h%x00%B%x00%an%x00%cI", "HEAD", "--")
        fields = output.rstrip("\0").split("\0")
        return [
            {"hash": full, "short_hash": short, "message": message.rstrip(), "author": author,
             "created_at": datetime.fromisoformat(date)}
            for full, short, message, author, date in zip(*(iter(fields),) * 5)
        ]

    async def reset(self, commit_hash, *, clean=False):
        await self.git("reset", "--hard", commit_hash)
        if clean:
            await self.git("clean", "-fd", "-e", "/.loomis/")

    async def diff(self, checkpoint):
        return await self.work_diff(checkpoint)

    async def changed_project_files(self, baseline, results=None):
        changes = await self.work_diff(baseline, "--name-status", "-z", "--no-renames", "--diff-filter=AMT")
        fields = changes.split("\0")
        return [
            (status, path) for status, path in zip(fields[::2], fields[1::2])
            if (results is None or path in results) and (self.workspace / path).is_file()
            and not (self.workspace / path).is_symlink()
        ]

    async def head_tree(self):
        if not (self.workspace / ".git").exists():
            return None
        return await self.git("rev-parse", "--verify", "--quiet", "HEAD^{tree}", allowed=(0, 1)) or None

    async def populate_base(self, source, tree):
        if not tree or tree != await source.head_tree():
            raise ValueError("Базовое дерево воркера изменилось.")
        # Read immutable objects into the isolated workspace without sharing the
        # checkout's index, HEAD or object database with the executor.
        with TemporaryDirectory() as folder:
            env = dict(os.environ, GIT_INDEX_FILE=str(Path(folder) / "index"))
            await source.git(f"--work-tree={self.workspace}", "read-tree", "-m", "-u", tree, env=env)
        if await self.work_tree() != tree:
            raise ValueError("Не удалось точно восстановить базовое дерево воркера.")

    async def export_worktree_patch(self, baseline=None):
        if await self.system_git() is None:
            raise RuntimeError("Для передачи файлов воркеру без коммита требуется системный Git.")
        with TemporaryDirectory() as directory:
            patch = Path(directory) / "workspace.patch"
            if baseline is None:
                patch.touch()
                baseline = await self.git("hash-object", "-t", "tree", "-w", str(patch))
            await self.work_diff(baseline, "--binary", "--no-textconv", "--no-renames",
                                 "--color=never", "--src-prefix=a/", "--dst-prefix=b/", f"--output={patch}")
            if patch.stat().st_size > 10 * 1024 * 1024:
                raise ValueError("Размер Git-патча для передачи воркеру превышает 10 МБ.")
            return patch.read_bytes()

    async def apply_worktree_patch(self, data):
        if data:
            with TemporaryDirectory() as directory:
                patch = Path(directory) / "workspace.patch"
                patch.write_bytes(data)
                await self.git("apply", "--binary", "--whitespace=nowarn", "--", str(patch))

    async def open_transport(self):
        ref = f"refs/heads/{self.branch}-work-{uuid4().hex}"
        source = await self.snapshot()
        await self.git("push", "origin", f"{source}:{ref}")
        return ref

    async def fetch_transport(self, ref):
        pattern = rf"refs/heads/{re.escape(self.branch)}-work-[a-f0-9]{{32}}"
        if not re.fullmatch(pattern, ref):
            raise ValueError("Недопустимая ссылка рабочего снимка.")
        await self.git("fetch", "--no-tags", "origin", ref)

    async def close_transport(self, ref):
        await self.fetch_transport(ref)
        await self.restore("FETCH_HEAD")
        await self.git("push", "origin", "--delete", ref)

    async def pull(self):
        await self.git("pull", "--ff-only", "origin", self.branch)

    async def push(self):
        await self.git("push", "origin", f"HEAD:refs/heads/{self.branch}")

    async def push_main(self, url):
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        await self.git("push", "--", url, "HEAD:refs/heads/main", env=env)

    async def push_github_main(self, url: str, token: str):
        if not is_github_repo(url):
            raise ValueError("Для автопуша укажите HTTPS-адрес репозитория на github.com.")
        try:
            # Use only the workspace's committed objects. Its Git config can be edited by agents.
            head = await self.git("rev-parse", "--verify", "HEAD^{commit}")
            objects = await self.git("rev-parse", "--path-format=absolute", "--git-path", "objects")
            if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", head):
                raise ValueError("Не удалось определить коммит для GitHub.")
            with TemporaryDirectory(prefix="loomis-github-") as directory:
                workspace = Path(directory)
                askpass = workspace / "askpass.sh"
                askpass.write_bytes(
                    b'#!/bin/sh\ncase "$1" in\n'
                    b'  Username*) printf "%s\\n" x-access-token ;;\n'
                    b'  Password*) printf "%s\\n" "$LOOMIS_GITHUB_PAT" ;;\n'
                    b'  *) exit 1 ;;\nesac\n'
                )
                askpass.chmod(0o700)
                env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
                env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                           GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="https", LC_ALL="C")
                isolated = GitBridge(workspace, 0)
                object_format = "sha256" if len(head) == 64 else "sha1"
                await isolated.git("init", "--bare", "--template=", f"--object-format={object_format}", env=env)
                alternates = workspace / "objects" / "info" / "alternates"
                if "\n" in objects or "\r" in objects or not Path(objects).is_absolute():
                    raise ValueError("Не удалось открыть объекты коммита для GitHub.")
                alternates.write_bytes((Path(objects).as_posix() + "\n").encode("utf-8"))
                await isolated.git("update-ref", "refs/heads/main", head, env=env)
                await isolated.git("remote", "add", "origin", url, env=env)
                env.update(GIT_ASKPASS=askpass.as_posix(), LOOMIS_GITHUB_PAT=token)
                await isolated.git("-c", "http.followRedirects=false", "-c", "credential.helper=",
                                   "push", "-u", "origin", "main", env=env)
        except TimeoutError:
            raise RuntimeError("Истекло время ожидания GitHub.") from None
        except (OSError, RuntimeError) as exc:
            error = str(exc).lower()
            if any(word in error for word in ("non-fast-forward", "fetch first", "[rejected]")):
                message = "В GitHub есть изменения в main. Синхронизируйте историю с локальной копией."
            elif any(word in error for word in ("authentication", "denied", "403", "401", "not found")):
                message = "GitHub отказал в доступе. Проверьте токен и права записи в репозиторий."
            else:
                message = "Не удалось отправить коммит. Проверьте сеть и доступность репозитория GitHub."
            raise RuntimeError(message) from None

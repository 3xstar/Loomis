"""Dulwich implementations of the Git operations used by Loomis workspaces."""

import os
from datetime import datetime, timedelta, timezone
from fnmatch import fnmatchcase
from io import BytesIO
from pathlib import Path
from uuid import uuid4

from dulwich import porcelain
from dulwich.client import get_transport_and_path
from dulwich.config import StackedConfig
from dulwich.diff_tree import tree_changes
from dulwich.file import GitFile
from dulwich.index import Index, cleanup_mode, commit_tree, update_working_tree
from dulwich.object_store import iter_tree_contents
from dulwich.objects import Commit, Tree
from dulwich.objectspec import parse_commit, parse_tree
from dulwich.repo import Repo
from urllib3 import PoolManager, Timeout


def decode(value):
    return value.decode("utf-8", "replace")


def resolve_revision(repo, revision):
    if revision == "FETCH_HEAD":
        return decode((Path(repo.controldir()) / "FETCH_HEAD").read_bytes().split(None, 1)[0])
    return revision


def tree_id(repo, revision):
    return parse_tree(repo, resolve_revision(repo, revision)).id


class WorkspaceConflict(RuntimeError):
    def __init__(self, path, *, saved=None, original=None):
        self.path = path
        self.saved = saved
        if path == "HEAD":
            advice = ("История Git изменилась после контрольной точки. Сохраните текущую ветку. "
                      "Для продолжения с новым коммитом откройте его в отдельной копии и создайте новый план.")
        else:
            advice = ("Loomis остановил запись, чтобы не затереть изменения. "
                      "Проверьте этот файл в папке проекта. Если он открыт в редакторе, "
                      "завершите редактирование и сохраните нужную версию. "
                      "Не удаляйте проект и не сбрасывайте Git.")
        if original:
            advice += f" Исходная версия: {original}."
        if saved:
            advice += f" Копия для сравнения: {saved}."
        super().__init__(f"Конфликт изменений в {path}. {advice}")


def tree_files(repo, revision):
    if not revision:
        return {}
    return {entry.path.decode(): (entry.mode, entry.sha.decode())
            for entry in iter_tree_contents(repo.object_store, tree_id(repo, revision))}


def index_files(repo, index_path=None):
    index = repo.open_index() if index_path is None else Index(str(index_path))
    files = {}
    for path, entry in index.items():
        if not hasattr(entry, "sha"):
            raise WorkspaceConflict(path.decode())
        files[path.decode()] = cleanup_mode(entry.mode), entry.sha.decode()
    return files


def selected_tree(workspace, index_path, head, results):
    """Build a commit from HEAD and verified results, never from the user's staged tree."""
    with Repo(workspace) as repo:
        files = tree_files(repo, head)
        original = index_files(repo)
        staged = index_files(repo, index_path)
        for path in (original.keys() | staged.keys()) - results.keys():
            if original.get(path) != staged.get(path):
                raise WorkspaceConflict(path)
        changes = []
        for path, version in results.items():
            before = files.get(path)
            after = staged.get(path)
            if original.get(path) != before or after != version:
                raise WorkspaceConflict(path)
            if before == after:
                continue
            changes.extend(("D" if not after else "M" if before else "A", path))
            if after:
                files[path] = after
            else:
                del files[path]
        tree = commit_tree(repo.object_store, ((p.encode(), sha.encode(), mode)
                                               for p, (mode, sha) in files.items()))
        return tree.decode(), "\0".join(changes)


def set_head(repo, target):
    head = repo.refs.follow(b"HEAD")[-1]
    if head is None:
        repo.refs.set_symbolic_ref(b"HEAD", target)
    else:
        repo.refs[target] = head
        repo.refs.set_symbolic_ref(b"HEAD", target)


def embedded_commit(repo, args, identity, *, tree=None):
    messages = [args[index + 1] for index, arg in enumerate(args) if arg == "-m"]
    message = ("\n\n".join(messages) + "\n").encode()
    if tree is None:
        return porcelain.commit(repo, message=message, author=identity, committer=identity,
                                no_verify=True, sign=False)
    commit = Commit()
    commit.tree = tree
    commit.parents = [args[args.index("-p") + 1].encode()] if "-p" in args else []
    commit.author = commit.committer = identity
    now = datetime.now().astimezone()
    commit.author_time = commit.commit_time = int(now.timestamp())
    commit.author_timezone = commit.commit_timezone = int(now.utcoffset().total_seconds())
    commit.message = message
    repo.object_store.add_object(commit)
    return commit.id


def render_diff(repo, args):
    head = repo.refs.follow(b"HEAD")[-1]
    revisions = [arg for arg in args[:args.index("--")] if not arg.startswith("-")] if "--" in args else []
    if "--stat" in args and "--cached" not in args and not revisions:
        return "\n".join(decode(path) for path in porcelain.status(repo).unstaged)
    old = tree_id(repo, revisions[0]) if revisions else (repo[head].tree if head else None)
    new = repo.open_index().commit(repo.object_store)
    if "--name-status" not in args and "--name-only" not in args and "--stat" not in args:
        if old is None:
            empty = Tree()
            repo.object_store.add_object(empty)
            old = empty.id
        out = BytesIO()
        porcelain.diff_tree(repo, old, new, outstream=out)
        return decode(out.getvalue())
    labels = {"add": "A", "modify": "M", "delete": "D"}
    entries = []
    for change in tree_changes(repo.object_store, old, new):
        status = labels[change.type]
        if change.type == "modify" and change.old.mode & 0o170000 != change.new.mode & 0o170000:
            status = "T"
        if "--diff-filter=AMT" in args and status == "D":
            continue
        path = decode((change.new or change.old).path)
        if "--" in args and args[-1] != "." and path not in args[args.index("--") + 1:]:
            continue
        if "--name-status" in args:
            entries.append(status)
        entries.append(path)
    return ("\0" if "-z" in args else "\n").join(entries)


def transport_options():
    return {"pool_manager": PoolManager(timeout=Timeout(connect=10, read=30), retries=False)}


def remote_operation(repo, command, args):
    output = BytesIO()
    if command == "fetch":
        remote, ref = args[-2:]
        _, location = porcelain.get_remote_repo(repo, remote)
        client, path = get_transport_and_path(location, config=repo.get_config_stack(), **transport_options())
        wanted = ref.encode()
        result = client.fetch(path.encode(), repo, determine_wants=lambda refs, *_: [refs[wanted]])
        with GitFile(Path(repo.controldir()) / "FETCH_HEAD", "wb") as file:
            file.write(result.refs[wanted] + b"\n")
    elif command == "pull":
        porcelain.pull(repo, args[-2], f"refs/heads/{args[-1]}:refs/heads/{args[-1]}",
                       outstream=output, errstream=output, ff_only=True, **transport_options())
    else:
        remote, ref = args[-2:] if "--delete" not in args else (args[0], ":" + args[-1])
        source, _, target = ref.partition(":")
        temporary_ref = None
        if len(source) == 40 and source.encode() in repo.object_store:
            temporary_ref = f"refs/loomis/transport/{uuid4().hex}".encode()
            repo.refs[temporary_ref] = source.encode()
            ref = f"{decode(temporary_ref)}:{target}"
        try:
            result = porcelain.push(repo, remote, ref, outstream=output, errstream=output, **transport_options())
        finally:
            if temporary_ref is not None:
                del repo.refs[temporary_ref]
        if any(error is not None for error in (result.ref_status or {}).values()):
            raise RuntimeError("Удалённый репозиторий отклонил отправку.")
    return ""


def run_embedded_git(workspace, args, allowed, env):
    options = {}
    while args[0] == "-c":
        key, _, value = args[1].partition("=")
        options[key] = value
        args = args[2:]
    if args[0] == "--literal-pathspecs":
        args = args[1:]
    command, *args = args
    if command == "init":
        with porcelain.init(workspace):
            return ""
    if command == "clone":
        header = (env or {}).get("GIT_CONFIG_VALUE_0", "")
        credentials = {}
        if header.startswith("Authorization: Basic "):
            from base64 import b64decode

            username, _, password = decode(b64decode(header.split()[-1])).partition(":")
            credentials = {"username": username, "password": password}
        try:
            with porcelain.clone(args[-2], args[-1], errstream=BytesIO(),
                                 **credentials, **transport_options()):
                return ""
        except Exception:
            raise RuntimeError("Не удалось клонировать репозиторий.") from None
    with Repo(workspace) as repo:
        if env and "GIT_INDEX_FILE" in env:
            repo.index_path = lambda: env["GIT_INDEX_FILE"]
        return workspace_operation(repo, command, args, allowed, env or {}, options)


def workspace_operation(repo, command, args, allowed, env, options):
    refs = repo.refs
    chain, head = refs.follow(b"HEAD")
    branch = chain[-1] if len(chain) > 1 else b""
    worktree = repo.get_worktree()
    if command == "rev-parse":
        if args == ["--show-prefix"]:
            return ""
        if "--git-path" in args:
            return str(Path(repo.controldir()) / args[-1])
        revision = args[-1].removesuffix("^{commit}")
        try:
            if revision.endswith("^{tree}"):
                return decode(tree_id(repo, revision.removesuffix("^{tree}")))
            if revision == "HEAD^":
                return decode(repo[head].parents[0])
            if revision == "HEAD":
                return decode(head) if head else ""
            return decode(parse_commit(repo, revision).id)
        except (KeyError, IndexError, TypeError):
            if 128 in allowed:
                return ""
            raise
    if command == "symbolic-ref":
        if args[0] == "--short":
            return decode(branch.removeprefix(b"refs/heads/"))
        refs.set_symbolic_ref(b"HEAD", args[1].encode())
    elif command == "branch":
        current = decode(branch.removeprefix(b"refs/heads/"))
        if args == ["--show-current"]:
            return current
        return args[-1] if b"refs/heads/" + args[-1].encode() in refs else ""
    elif command == "switch":
        target = args[-1]
        if "-c" in args:
            set_head(repo, f"refs/heads/{target}".encode())
        else:
            porcelain.checkout(repo, parse_commit(repo, resolve_revision(repo, target)).id if "--detach" in args else target)
    elif command == "add":
        if "--" in args:
            worktree.stage(args[args.index("--") + 1:])
        else:
            status = porcelain.status(repo, untracked_files="all")
            worktree.stage([*status.unstaged, *status.untracked])
    elif command == "status":
        status = porcelain.status(repo, untracked_files="all", ignored="--ignored" in args)
        if "--" in args:
            paths = set(args[args.index("--") + 1:])
            return "\n".join(decode(path) for key in status.staged for path in status.staged[key]
                             if decode(path) in paths) + "\n".join(decode(path) for path in status.unstaged
                                                                  if decode(path) in paths)
        separator = "\0" if "-z" in args else "\n"
        return separator.join([*(f"{key[0].upper()}  {decode(path)}" for key, paths in status.staged.items() for path in paths),
                          *(f" M {decode(path)}" for path in status.unstaged),
                          *(f"?? {decode(path) if isinstance(path, bytes) else path}" for path in status.untracked)])
    elif command in {"commit", "commit-tree"}:
        name = env.get("GIT_AUTHOR_NAME") or options.get("user.name") or "Loomis"
        email = env.get("GIT_AUTHOR_EMAIL") or options.get("user.email") or "loomis@localhost"
        identity = f"{name} <{email}>".encode()
        if command == "commit-tree":
            return decode(embedded_commit(repo, args, identity, tree=args[0].encode()))
        if "--only" in args:
            raise WorkspaceConflict("commit --only")
        embedded_commit(repo, args, identity)
    elif command == "config":
        config = StackedConfig.default() if "--global" in args else repo.get_config_stack()
        try:
            return decode(config.get(b"user", args[-1].split(".")[-1].encode()))
        except KeyError:
            return ""
    elif command == "write-tree":
        return decode(repo.open_index().commit(repo.object_store))
    elif command == "tag":
        if args[0] == "--list":
            tags = [decode(ref.removeprefix(b"refs/tags/")) for ref in refs.keys(b"refs/tags")]
            return "\n".join(sorted((tag for tag in tags if fnmatchcase(tag, args[1])), reverse=True))
        if args[0] == "-d":
            del refs[f"refs/tags/{args[1]}".encode()]
        else:
            refs[f"refs/tags/{args[0]}".encode()] = args[1].encode()
    elif command == "restore":
        source = args[0].split("=", 1)[1]
        old = repo.open_index().commit(repo.object_store)
        new = tree_id(repo, source)
        changes = tree_changes(repo.object_store, old, new)
        if "--" in args and args[-1] != ".":
            paths = {path.encode() for path in args[args.index("--") + 1:]}
            changes = (change for change in changes if (change.new or change.old).path in paths)
        update_working_tree(repo, old, new, change_iterator=changes,
                            honor_filemode=repo.get_config().get_boolean(b"core", b"filemode", os.name != "nt"),
                            allow_overwrite_modified=True, blob_normalizer=repo.get_blob_normalizer())
    elif command == "reset":
        porcelain.reset(repo, "hard", args[1])
    elif command == "diff":
        return render_diff(repo, args)
    elif command == "ls-tree":
        return "\n".join(decode(entry.path) for entry in repo[tree_id(repo, args[-1])].iteritems())
    elif command == "ls-files":
        tracked = [decode(path) for path in repo.open_index()]
        if "-t" not in args:
            return ("\0" if "-z" in args else "\n").join(tracked)
        untracked = porcelain.status(repo, untracked_files="all").untracked
        return "\0".join([*(f"H {path}" for path in tracked),
                          *(f"? {decode(path) if isinstance(path, bytes) else path}" for path in untracked)])
    elif command == "log":
        if "-1" in args:
            return decode(repo[head].message or b"")
        entries = []
        for entry in repo.get_walker(include=[head]):
            commit = entry.commit
            date = datetime.fromtimestamp(commit.commit_time, timezone(timedelta(seconds=commit.commit_timezone)))
            entries.extend((decode(commit.id), decode(commit.id[:7]), decode(commit.message or b""),
                            decode(commit.author.split(b" <", 1)[0]), date.isoformat()))
        return "\0".join(entries)
    elif command == "update-ref":
        ref = args[1].encode() if args[0] == "-d" else args[0].encode()
        if args[0] == "-d":
            # Remove the checked-out branch tip without removing the symbolic HEAD.
            if not refs.remove_if_equals(branch if ref == b"HEAD" and branch else ref, args[2].encode()):
                raise RuntimeError("Git ref changed during recovery")
        elif not refs.set_if_equals(ref, args[2].encode() if len(args) > 2 else None, args[1].encode()):
            raise RuntimeError("Git ref changed during recovery")
    elif command in {"push", "pull", "fetch"}:
        return remote_operation(repo, command, args)
    elif command == "remote":
        config = repo.get_config()
        if not args:
            return "\n".join(decode(section[1]) for section in config.sections() if section[0] == b"remote")
        if args[0] == "get-url":
            return decode(repo.get_config_stack().get((b"remote", args[1].encode()), b"url"))
        section = (b"remote", args[-2].encode())
        config.set(section, b"url", args[-1].encode())
        config.set(section, b"fetch", b"+refs/heads/*:refs/remotes/origin/*")
        config.write_to_path()
    else:
        raise RuntimeError(f"Операция Git не поддерживается встроенным Git: {command}")
    return ""

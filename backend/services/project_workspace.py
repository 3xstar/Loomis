"""Identify and restore a project's local working directory."""

import asyncio
import json
import logging
import os
import re
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

from dulwich.repo import Repo

from backend.core.council import scheduled_steps
from worker.git_embedded import tree_files
from backend.services.team_recovery import read_slots
from worker.git_bridge import GitBridge

MANIFEST = Path(".loomis/project.json")
SESSION_SNAPSHOT = Path(".loomis/session_snapshot.json")
PORTABLE_FIELDS = ("spec_content", "plan_content", "context_content", "commit_mode",
                   "target_commit_count", "separate_review", "auto_push_mode")
GIT_ERRORS = (OSError, RuntimeError, TimeoutError, ValueError)
logger = logging.getLogger(__name__)


def workspace_slug(project):
    return re.sub(r"[^\w-]+", "-", project.name.lower()).strip("-_")[:40] or "project"


def workspace_folder_name(name):
    folder = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "-", name).strip(" .")[:120].rstrip(" .") or "project"
    if re.fullmatch(r"CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]", folder.split(".")[0], re.IGNORECASE):
        folder = "_" + folder
    return folder


def read_manifest(path):
    manifest = path / MANIFEST
    if manifest.resolve() != manifest or not manifest.is_file() or manifest.stat().st_nlink > 1:
        raise ValueError("Некорректный файл .loomis/project.json.")
    data = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("project_id"), str):
        raise ValueError("Некорректный файл .loomis/project.json.")
    return data


def manifest_id(path):
    return read_manifest(path)["project_id"]


def repo_identity(url):
    value = (url or "").strip().rstrip("/").removesuffix(".git")
    github = re.fullmatch(r"(?:https://github\.com/|ssh://git@github\.com/|git@github\.com:)"
                          r"([\w.-]+/[\w.-]+)", value, re.IGNORECASE)
    return ("github.com", github[1].casefold()) if github else value


async def validate_workspace(project, path, *, saved=False):
    if not await asyncio.to_thread(path.is_dir):
        raise ValueError("Папка проекта не найдена.")
    manifest = path / MANIFEST
    if await asyncio.to_thread(os.path.lexists, manifest):
        if await asyncio.to_thread(manifest_id, path) != project.sync_id:
            raise ValueError("Эта папка принадлежит другому проекту.")
        return

    if (path / ".git").exists():
        bridge = GitBridge(path, project.id)
        try:
            origin = await bridge.git("remote", "get-url", "origin")
        except GIT_ERRORS:
            origin = ""
        if project.git_repo_url and origin:
            if repo_identity(origin) == repo_identity(project.git_repo_url):
                return
            raise ValueError("Адрес Git origin не совпадает с репозиторием проекта.")
        if project.head_commit and re.fullmatch(r"[0-9a-fA-F]{7,64}", project.head_commit):
            try:
                revision = await bridge.git("rev-parse", "--verify", project.head_commit + "^{commit}", allowed=(0, 128))
            except GIT_ERRORS:
                revision = ""
            if revision and revision.lower().startswith(project.head_commit.lower()):
                return

    # Existing installations may have saved directories for projects without a remote.
    if saved and not project.git_repo_url and not project.head_commit:
        return
    raise ValueError("Не удалось подтвердить папку проекта. Выберите папку с его манифестом или Git-репозиторием.")


def write_manifest(path, project):
    manifest = path / MANIFEST
    if os.path.lexists(manifest) and manifest_id(path) != project.sync_id:
        raise ValueError("Эта папка принадлежит другому проекту.")
    if manifest.resolve() != manifest:
        raise ValueError("Проверьте путь .loomis/project.json в выбранной папке.")
    manifest.parent.mkdir(exist_ok=True)
    # The manifest can predate git init. Keep its ignore rule inside the
    # metadata directory, never append to a user's (or an agent's) file.
    ignore = manifest.parent / ".gitignore"
    if not os.path.lexists(ignore):
        with ignore.open("xb") as stream:
            stream.write(b"*\n")
    elif ignore.resolve() != ignore or not ignore.is_file() or ignore.stat().st_nlink > 1:
        raise ValueError("Некорректный файл .loomis/.gitignore.")
    data = {"project_id": project.sync_id, "name": project.name, "repo_url": project.git_repo_url}
    if project.team_slots:
        data["team_slots"] = project.team_slots
    if project.approved_plan_digest:
        data["development"] = {name: getattr(project, name) for name in PORTABLE_FIELDS}
    write_json(manifest, data)


def write_json(path, value):
    if path.resolve() != path or (path.exists() and (not path.is_file() or path.stat().st_nlink > 1)):
        raise ValueError("Некорректный файл метаданных проекта.")
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n"
    if path.exists() and path.read_text(encoding="utf-8") == data:
        return
    with NamedTemporaryFile(dir=path.parent, encoding="utf-8", mode="w", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


async def restore_workspace(project, root):
    slug = workspace_slug(project)
    saved = Path(project.workspace_path) if project.workspace_path else None
    candidates = (saved, root / slug, root / f"{project.id}-{slug}", root / workspace_folder_name(project.name))
    for candidate in dict.fromkeys(filter(None, candidates)):
        if path := await verified_candidate(project, candidate, saved=candidate == saved):
            return path
    try:
        previous_paths = await asyncio.to_thread(lambda: sorted(root.glob(f"[0-9]*-{slug}")))
    except OSError:
        return None
    for candidate in previous_paths:
        if candidate not in candidates and (path := await verified_candidate(project, candidate)):
            return path
    return None


async def verified_candidate(project, candidate, *, saved=False):
    try:
        path = await asyncio.to_thread(candidate.resolve)
        await validate_workspace(project, path, saved=saved)
    except GIT_ERRORS:
        return None
    return str(path)


def checkpoint_commits(workspace, head, recovery, pending):
    """Recognize only our exact commit chain, including a possible empty review commit."""
    marker = recovery.get("step_checkpoint")
    if not marker or not recovery.get("generated") or not head:
        return 0
    trailer = f"Loomis-Checkpoint: {marker}".encode()
    base = recovery.get("head")
    with Repo(workspace) as repo:
        expected = tree_files(repo, base)
        for path, version in pending.items():
            if version:
                expected[path] = version
            else:
                expected.pop(path, None)
        for count in range(1, recovery.get("commit_count", 0) + 1):
            commit = repo[head.encode()]
            if (trailer not in commit.message.splitlines() or len(commit.parents) > 1
                    or tree_files(repo, head) != expected):
                return 0
            head = commit.parents[0].decode() if commit.parents else ""
            if head == base:
                return count
            if not head:
                break
    return 0


async def capture_session(project):
    """Record the progress that can be used without local database row IDs."""
    state = project.turn_state or {}
    steps = scheduled_steps(project.plan_content or "")
    index = min(max(state.get("plan_step", 0), 0), len(steps))
    skipped = set(state.get("skipped_steps", ()))
    head = project.head_commit
    recovery = state.get("recovery") or {}
    pending = state.get("exact_push_final") is not None or "auto_push_final" in recovery
    if project.workspace_path and not pending:
        workspace = Path(project.workspace_path).resolve()
        if (workspace / ".git").exists():
            try:
                head = await GitBridge(workspace, project.id).head() or None
            except GIT_ERRORS:
                logger.warning("Could not read current Git HEAD for project %s", project.id, exc_info=True)
    project.session_snapshot = {
        "project_id": project.sync_id,
        "plan_digest": project.approved_plan_digest,
        "status": project.status,
        "plan_step": index,
        "completed_steps": [step for step in range(index) if step not in skipped],
        "last_commit": head,
        "verification_status": state.get("verification_status"),
        "exact_push_final": state.get("exact_push_final"),
        "auto_push_final": recovery.get("auto_push_final"),
        "push_started": recovery.get("in_flight") == "push" or (pending and not recovery.get("push_ready")),
    }


def write_session(project):
    if not project.workspace_path or not project.session_snapshot:
        return
    workspace = Path(project.workspace_path).resolve(strict=True)
    write_manifest(workspace, project)
    write_json(workspace / SESSION_SNAPSHOT, project.session_snapshot)


def recover_session(workspace, project):
    """Hydrate an empty local session from a verified Loomis workspace."""
    if not (workspace / MANIFEST).is_file():
        return False
    manifest = read_manifest(workspace)
    if manifest["project_id"] != project.sync_id:
        raise ValueError("Эта папка принадлежит другому проекту.")
    if project.turn_state:
        return False
    snapshot_path = workspace / SESSION_SNAPSHOT
    if not os.path.lexists(snapshot_path):
        if not project.team_slots and (slots := read_slots(manifest.get("team_slots"))):
            project.team_slots = slots
            return True
        return False
    if (snapshot_path.resolve() != snapshot_path or not snapshot_path.is_file()
            or snapshot_path.stat().st_nlink > 1):
        raise ValueError("Некорректный файл снимка сессии.")
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    metadata = manifest.get("development")
    plan = metadata.get("plan_content") if isinstance(metadata, dict) else None
    if not isinstance(plan, str) or not isinstance(snapshot, dict):
        raise ValueError("Некорректный снимок сессии.")
    digest = sha256(plan.encode("utf-8")).hexdigest()
    index = snapshot.get("plan_step")
    head = snapshot.get("last_commit")
    completed = snapshot.get("completed_steps")
    if (snapshot.get("project_id") != project.sync_id or snapshot.get("plan_digest") != digest
            or type(index) is not int or not 0 <= index <= len(scheduled_steps(plan))
            or not isinstance(completed, list)
            or any(type(step) is not int or not 0 <= step < index for step in completed)
            or completed != sorted(set(completed))
            or (head is not None and (not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40,64}", head)))):
        raise ValueError("Некорректный снимок сессии.")
    if project.plan_digest and project.plan_digest != digest:
        return False
    if not project.team_slots and (slots := read_slots(manifest.get("team_slots"))):
        project.team_slots = slots
    for key in ("spec_content", "context_content"):
        value = metadata.get(key)
        if getattr(project, key) is None and isinstance(value, str):
            setattr(project, key, value)
    if (mode := metadata.get("commit_mode")) in ("sequential", "single_preset", "exact_count"):
        project.commit_mode = mode
    if type(count := metadata.get("target_commit_count")) is int and 1 <= count <= 50:
        project.target_commit_count = count
    if type(review := metadata.get("separate_review")) is bool:
        project.separate_review = review
    if (push := metadata.get("auto_push_mode")) in ("after_each", "manual_finish"):
        project.auto_push_mode = push
    project.plan_content = plan
    project.plan_digest = project.approved_plan_digest = digest
    project.head_commit = head
    verification = snapshot.get("verification_status")
    pending_push = snapshot.get("exact_push_final")
    completed_set = set(completed)
    project.turn_state = {
        "plan_step": index,
        "skipped_steps": [step for step in range(index) if step not in completed_set],
        "verification_status": verification if verification in ("passed", "failed") else None,
        "exact_push_final": pending_push if type(pending_push) is bool else None,
        "recovery": {"phase": "turn"},
    }
    auto_push = snapshot.get("auto_push_final")
    if type(pending_push) is bool or type(auto_push) is bool:
        if type(pending_push) is not bool:
            project.turn_state["recovery"]["auto_push_final"] = auto_push
        if snapshot.get("push_started") is False:
            project.turn_state["recovery"]["push_ready"] = True
        else:
            project.turn_state["recovery"].update(
                in_flight="push", pause_code="recovery_uncertain",
                pause_reason="Неизвестен результат отправки Git. Проверьте удалённый репозиторий.",
            )
    project.session_snapshot = snapshot
    saved_status = snapshot.get("status")
    if project.status not in {"review_pending", "completed"}:
        project.status = saved_status if saved_status in ("review_pending", "completed") else "paused"
    return True

"""Identify and restore a project's local working directory."""

import asyncio
import json
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

from worker.git_bridge import GitBridge

MANIFEST = Path(".loomis/project.json")
GIT_ERRORS = (OSError, RuntimeError, TimeoutError, ValueError)


def workspace_slug(project):
    return re.sub(r"[^\w-]+", "-", project.name.lower()).strip("-_")[:40] or "project"


def workspace_folder_name(name):
    folder = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "-", name).strip(" .")[:120].rstrip(" .") or "project"
    if re.fullmatch(r"CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]", folder.split(".")[0], re.IGNORECASE):
        folder = "_" + folder
    return folder


def manifest_id(path):
    manifest = path / MANIFEST
    if manifest.resolve() != manifest or not manifest.is_file() or manifest.stat().st_nlink > 1:
        raise ValueError("Некорректный файл .loomis/project.json.")
    data = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("project_id"), str):
        raise ValueError("Некорректный файл .loomis/project.json.")
    return data["project_id"]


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
    ignore = path / ".gitignore"
    if os.path.lexists(manifest) and manifest_id(path) != project.sync_id:
        raise ValueError("Эта папка принадлежит другому проекту.")
    if manifest.resolve() != manifest or ignore.resolve() != ignore or (
        ignore.exists() and (not ignore.is_file() or ignore.stat().st_nlink > 1)
    ):
        raise ValueError("Проверьте файлы .loomis/project.json и .gitignore в выбранной папке.")
    content = ignore.read_bytes() if ignore.exists() else b""
    if b".loomis/" not in content.splitlines():
        with ignore.open("ab") as stream:
            stream.write((b"\n" if content and not content.endswith(b"\n") else b"") + b".loomis/\n")
    manifest.parent.mkdir(exist_ok=True)
    data = json.dumps({"project_id": project.sync_id, "name": project.name,
                       "repo_url": project.git_repo_url}, ensure_ascii=False, indent=2) + "\n"
    if manifest.exists() and manifest.read_text(encoding="utf-8") == data:
        return
    with NamedTemporaryFile(dir=manifest.parent, encoding="utf-8", mode="w", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            temporary.replace(manifest)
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

import asyncio
import os
import re
from contextlib import suppress
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.parse import quote

import httpx
from cryptography.fernet import Fernet, InvalidToken
from dulwich import porcelain
from dulwich.config import StackedConfig
from dulwich.errors import NotGitRepository
from dulwich.repo import Repo
from fastapi import HTTPException
from urllib3 import PoolManager, Timeout
from sqlalchemy import false, func, select, update
from sqlalchemy.exc import IntegrityError

from backend.database.models import User

from backend.settings import DATA_ROOT
from worker.tools import resolve_tool_binary
from worker.git_bridge import GitBridge, add_default_gitignore, is_github_repo


GITHUB_RELINK = "Перепривяжите GitHub в настройках аккаунта и разрешите доступ к репозиториям."


def _cipher() -> Fernet:
    path = DATA_ROOT / ".github-token-key"
    try:
        return Fernet(path.read_bytes())
    except FileNotFoundError:
        with NamedTemporaryFile(dir=path.parent, delete=False) as key_file:
            temporary = Path(key_file.name)
            key_file.write(Fernet.generate_key())
        try:
            with suppress(FileExistsError):
                os.link(temporary, path)
        finally:
            temporary.unlink()
        return Fernet(path.read_bytes())


def github_token(encrypted: str) -> str:
    try:
        return _cipher().decrypt(encrypted.encode()).decode()
    except (InvalidToken, OSError, ValueError):
        raise ValueError("Не удалось прочитать токен. Привяжите GitHub заново.") from None


def github_repo_name(repo_url: str | None) -> str | None:
    url = (repo_url or "").strip().rstrip("/").removesuffix(".git")
    return url.split("/", 3)[-1] if is_github_repo(url) else None


async def _github_request(token: str, method: str, path: str, **kwargs) -> httpx.Response:
    async with httpx.AsyncClient(timeout=15, trust_env=False) as client:
        return await client.request(method, "https://api.github.com" + path, headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }, **kwargs)


async def delete_github_repo(token: str, repo_url: str) -> str | None:
    name = github_repo_name(repo_url)
    if not name:
        return "Адрес репозитория GitHub недействителен."
    try:
        response = await _github_request(token, "DELETE", f"/repos/{name}")
    except httpx.RequestError:
        return "Не удалось подтвердить удаление репозитория. Проверьте его в GitHub."
    if response.status_code == 204:
        return None
    if response.status_code == 403:
        return "GitHub запретил удаление. Проверьте право delete_repo или право Administration: write для токена с ограниченным доступом."
    if response.status_code == 404:
        return "Репозиторий GitHub не найден или недоступен для этого токена."
    if response.status_code == 401:
        return "GitHub отклонил токен. Привяжите GitHub заново."
    return "Не удалось подтвердить удаление репозитория. Проверьте его в GitHub."


async def _request(token: str, method: str, path: str, **kwargs) -> dict:
    try:
        response = await _github_request(token, method, path, **kwargs)
    except httpx.RequestError:
        raise HTTPException(502, "GitHub недоступен. Проверьте подключение и повторите попытку.") from None
    if response.status_code == 429 or (response.status_code == 403 and (
        response.headers.get("x-ratelimit-remaining") == "0" or "retry-after" in response.headers
    )):
        raise HTTPException(429, "Достигнут лимит запросов GitHub. Повторите попытку позже.")
    if method == "POST":
        scopes = response.headers.get("x-oauth-scopes")
        if response.status_code == 401 or (not response.is_success and scopes is not None
                                           and "repo" not in {scope.strip() for scope in scopes.split(",")}):
            raise HTTPException(422, GITHUB_RELINK)
        if response.status_code == 403:
            raise HTTPException(422, GITHUB_RELINK)
        if response.status_code == 422:
            with suppress(ValueError):
                errors = response.json()
                if isinstance(errors, dict) and isinstance(errors.get("errors"), list):
                    for error in errors["errors"]:
                        if isinstance(error, dict) and error.get("field") == "name" and (
                            error.get("code") == "already_exists"
                            or "already exists" in str(error.get("message", "")).lower()
                        ):
                            raise HTTPException(409, "Репозиторий с таким именем уже есть на GitHub. Измените название проекта.")
            raise HTTPException(422, "GitHub отклонил создание репозитория. Проверьте название и повторите попытку.")
    if response.status_code in {401, 403}:
        raise HTTPException(422, "GitHub отклонил запрос. Проверьте токен, права и лимит запросов.")
    if response.is_success:
        with suppress(ValueError):
            data = response.json()
            if isinstance(data, dict):
                return data
    raise HTTPException(502, "GitHub вернул неожиданный ответ.")


async def github_profile(token: str) -> tuple[int, str, str | None]:
    profile = await _request(token, "GET", "/user")
    account_id, username, avatar_url = profile.get("id"), profile.get("login"), profile.get("avatar_url")
    if (type(account_id) is not int or not 0 < account_id < 2**63
            or not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,100}", username)):
        raise HTTPException(502, "GitHub вернул неожиданный ответ.")
    return account_id, username, avatar_url if isinstance(avatar_url, str) else None


async def github_verified_emails(token: str) -> tuple[str, ...]:
    try:
        response = await _github_request(token, "GET", "/user/emails", params={"per_page": 100})
    except httpx.RequestError:
        raise HTTPException(502, "Не удалось проверить Email в GitHub.") from None
    if response.status_code in {403, 404} and response.headers.get("x-ratelimit-remaining") != "0":
        return ()
    try:
        response.raise_for_status()
        addresses = response.json()
        if not isinstance(addresses, list):
            raise ValueError
    except (httpx.HTTPStatusError, ValueError):
        raise HTTPException(502, "Не удалось проверить Email в GitHub.") from None
    verified = {}
    for entry in addresses:
        if isinstance(entry, dict) and entry.get("verified") is True:
            address = entry.get("email")
            if isinstance(address, str) and len(address) <= 254 and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", address):
                verified[address.lower()] = entry.get("primary") is True
    return tuple(sorted(verified, key=lambda address: not verified[address]))


def encrypt_github_token(token: str) -> str:
    try:
        return _cipher().encrypt(token.encode()).decode()
    except (OSError, ValueError):
        raise HTTPException(503, "Не удалось безопасно сохранить токен GitHub.") from None


async def bind_github(session, user, token: str, *, device_flow: bool = False) -> None:
    token = token.strip()
    if not device_flow and not re.fullmatch(r"(?:ghp_|github_pat_)[A-Za-z0-9_]{1,250}", token):
        raise HTTPException(422, "Введите персональный токен GitHub с префиксом ghp_ или github_pat_.")
    account_id, username, avatar_url = await github_profile(token)
    emails = await github_verified_emails(token)
    legacy_owner = await session.scalar(select(User.id).where(
        User.id != user.id,
        (User.github_account_id == account_id)
        | (User.github_account_id.is_(None) & (func.lower(User.github_username) == username.lower()))
        | (func.lower(User.email).in_(emails) if emails else false()),
    ).limit(1))
    if legacy_owner is not None:
        raise HTTPException(409, "Этот GitHub уже привязан к аккаунту Loomis.")
    values = {"github_account_id": account_id, "github_username": username, "github_avatar_url": avatar_url,
              "github_token": encrypt_github_token(token)}
    if emails and not user.email and device_flow:
        values.update(email=emails[0], email_verified=True)
    try:
        linked = await session.scalar(update(User).where(
            User.id == user.id,
            User.github_account_id == user.github_account_id, User.github_token == user.github_token,
            User.email == user.email,
        ).values(**values).returning(User.id))
        if linked is None:
            raise HTTPException(409, "Привязки аккаунта изменились. Повторите попытку.")
        await session.commit()
        await session.refresh(user)
    except IntegrityError:
        await session.rollback()
        raise HTTPException(409, "Этот GitHub уже привязан к аккаунту Loomis.") from None


async def create_github_repo(user, project_name: str, visibility: str) -> tuple[str, str]:
    if not user.github_token:
        raise HTTPException(422, "Сначала привяжите GitHub в общих настройках.")
    try:
        token = github_token(user.github_token)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    name = re.sub(r"[^A-Za-z0-9_.-]+", "-", project_name).strip(".-")[:100]
    if not name:
        raise HTTPException(422, "Для создания репозитория добавьте в название проекта латинские буквы или цифры.")
    repository = await _request(token, "POST", "/user/repos", json={
        "name": name, "private": visibility == "private", "auto_init": False,
    })
    url = repository.get("clone_url")
    if not isinstance(url, str) or not is_github_repo(url):
        raise HTTPException(502, "GitHub не вернул адрес созданного репозитория.")
    return url, token


async def system_git_available() -> bool:
    executable = await asyncio.to_thread(resolve_tool_binary, "git")
    if not executable:
        return False
    try:
        process = await asyncio.create_subprocess_exec(
            executable, "--version", stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return False
    try:
        return await asyncio.wait_for(process.wait(), 5) == 0
    except TimeoutError:
        process.kill()
        await process.wait()
        return False


def _open_workspace(path: Path) -> Repo:
    try:
        return Repo(path) if (path / ".git").exists() else porcelain.init(path)
    except NotGitRepository:
        raise ValueError("Не удалось открыть Git-репозиторий проекта.") from None


def _write_readme(path: Path, name: str) -> None:
    with suppress(FileExistsError):
        with (path / "README.md").open("x", encoding="utf-8") as readme:
            readme.write(f"# {name}\n")


def _embedded_initial_commit(path: Path, title: str, name: str, email: str) -> None:
    with _open_workspace(path) as repo:
        if repo.refs.follow(b"HEAD")[1] is not None:
            return
        repo.refs.set_symbolic_ref(b"HEAD", b"refs/heads/main")
        add_default_gitignore(path)
        porcelain.add(repo)
        if not (set(repo.open_index()) - {b".gitignore"}):
            _write_readme(path, title)
            repo.get_worktree().stage(["README.md"])
        identity = f"{name} <{email}>".encode()
        porcelain.commit(repo, message=b"Initial commit", author=identity, committer=identity,
                         no_verify=True, sign=False)


async def initialize_project_git(bridge: GitBridge, title: str, user, *, system_git: bool) -> bool:
    login = user.login_name or user.github_username
    name = re.sub(r"[<>\x00-\x1f]", "", login or "").strip() or "Loomis User"
    email = re.sub(r"[<>\x00-\x20]", "", user.email or "")
    email = email or f"{user.github_username or login or 'loomis'}@users.noreply.github.com"
    if system_git:
        try:
            await _system_initial_commit(bridge, title, name, email)
            return True
        except (OSError, RuntimeError, TimeoutError):
            pass
    await asyncio.to_thread(_embedded_initial_commit, bridge.workspace, title, name, email)
    return False


async def _system_initial_commit(bridge: GitBridge, title: str, name: str, email: str) -> None:
    await bridge.initialize()
    if await bridge.head():
        return
    await asyncio.to_thread(add_default_gitignore, bridge.workspace)
    await bridge.git("symbolic-ref", "HEAD", "refs/heads/main")
    await bridge.git("add", "-A")
    if not (set((await bridge.git("ls-files", "-z")).split("\0")) - {"", ".gitignore"}):
        await asyncio.to_thread(_write_readme, bridge.workspace, title)
        await bridge.git("add", "-f", "--", "README.md")
    env = dict(os.environ, GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email,
               GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=email)
    await bridge.git("-c", "commit.gpgSign=false", "commit", "--no-verify", "-m", "Initial commit", env=env)


class _IsolatedPushRepo(Repo):
    def get_config_stack(self) -> StackedConfig:
        return StackedConfig([self.get_config()])


def _embedded_push(path: Path, remote: str) -> None:
    # Isolate the authenticated push from repository-local URL rewrites and settings.
    with Repo(path) as source, TemporaryDirectory(prefix="loomis-github-") as directory:
        with _IsolatedPushRepo.init_bare(directory) as isolated:
            isolated.object_store.add_alternate_path(Path(source.commondir(), "objects").resolve())
            isolated.refs[b"refs/heads/main"] = source.head()
            result = porcelain.push(
                isolated, remote, b"refs/heads/main:refs/heads/main",
                outstream=BytesIO(), errstream=BytesIO(),
                pool_manager=PoolManager(timeout=Timeout(connect=15, read=45), retries=False),
            )
            if any(error is not None for error in (result.ref_status or {}).values()):
                raise RuntimeError("GitHub rejected main")


async def push_project_github(bridge: GitBridge, url: str, token: str, *, system_git: bool) -> None:
    repository = github_repo_name(url)
    if not repository:
        raise ValueError("Укажите действительный HTTPS-адрес GitHub.")
    if system_git:
        try:
            await bridge.push_github_main(url, token)
            return
        except RuntimeError:
            # Git can be installed without a working HTTPS transport or credential helper.
            pass
    remote = f"https://x-access-token:{quote(token, safe='')}@github.com/{repository}.git"
    try:
        await asyncio.to_thread(_embedded_push, bridge.workspace, remote)
    except Exception:
        raise RuntimeError("Не удалось отправить коммит. Проверьте сеть, токен и права записи в GitHub.") from None


def _embedded_link_origin(path: Path, url: str) -> None:
    with _open_workspace(path) as repo:
        config = repo.get_config()
        section = (b"remote", b"origin")
        config.set(section, b"url", url.encode())
        config.set(section, b"fetch", b"+refs/heads/*:refs/remotes/origin/*")
        config.write_to_path()


async def link_project_origin(bridge: GitBridge, url: str, *, system_git: bool) -> None:
    if system_git:
        await bridge.link_origin(url)
    else:
        await asyncio.to_thread(_embedded_link_origin, bridge.workspace, url)

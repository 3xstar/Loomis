import asyncio
import base64
import binascii
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic, time

import httpx
from backend.release import PRERELEASE, PROFILE_FOLDER
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

FROZEN = getattr(sys, "frozen", False)
ASSET_ROOT = Path(sys._MEIPASS) if FROZEN else Path(__file__).resolve().parents[1]
ROOT = Path(sys.executable).resolve().parent if FROZEN else ASSET_ROOT
WINDOWS_DESKTOP = FROZEN and sys.platform == "win32"
USER_DATA_ROOT = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / PROFILE_FOLDER
if WINDOWS_DESKTOP and not PRERELEASE:
    from backend.profile_upgrade import choose_windows_profile
    USER_DATA_ROOT = choose_windows_profile(USER_DATA_ROOT.parent, sys.argv[1:] == ["--loomis-backend"])
DATA_ROOT = USER_DATA_ROOT if WINDOWS_DESKTOP else Path(os.environ.get("LOOMIS_DATA_DIR") or ROOT)
LEGACY_PROFILE = Path.home() / ".loomis"
PROFILE_ROOT = DATA_ROOT if WINDOWS_DESKTOP else LEGACY_PROFILE


def _relocate_workspace_paths(database: Path, old_root: Path, new_root: Path) -> None:
    with closing(sqlite3.connect(database)) as connection, connection:
        for table, column in (("users", "default_projects_dir"), ("projects", "workspace_path")):
            if column not in {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}:
                continue
            rows = connection.execute(f"SELECT id, {column} FROM {table} WHERE {column} IS NOT NULL").fetchall()
            for identifier, value in rows:
                path = Path(value)
                if not path.is_absolute():
                    path = old_root.parent / path
                try:
                    relative = path.relative_to(old_root)
                except ValueError:
                    continue
                relocated = new_root / relative
                if relocated.is_dir():
                    connection.execute(f"UPDATE {table} SET {column} = ? WHERE id = ?",
                                       (str(relocated), identifier))


def _migrate_windows_data() -> None:
    import msvcrt

    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    with (DATA_ROOT / ".migration-lock").open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        marker = DATA_ROOT / ".data-migrated"
        if marker.exists():
            return
        if ROOT != DATA_ROOT:
            source_db, target_db = ROOT / "loomis.db", DATA_ROOT / "loomis.db"
            migrate_db = source_db.is_file() and not target_db.exists()
            if migrate_db:
                with closing(sqlite3.connect(source_db)) as connection:
                    busy, *_ = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                    if busy:
                        raise RuntimeError("Close the previous version of Loomis before migrating its database.")
            for name in (".secret_key", ".github-token-key", "workspaces", "temp_uploads", "logs"):
                source, target = ROOT / name, DATA_ROOT / name
                if source.exists() and not target.exists():
                    shutil.move(source, target)
            if migrate_db:
                shutil.move(source_db, target_db)
            if target_db.is_file() and not (ROOT / "workspaces").exists():
                _relocate_workspace_paths(target_db, ROOT / "workspaces", DATA_ROOT / "workspaces")
        for name in ("desktop_session.json", "desktop_preferences.json", "relay_cache.json"):
            source, target = LEGACY_PROFILE / name, PROFILE_ROOT / name
            if source.is_file() and not target.exists():
                shutil.move(source, target)
        marker.touch()


if WINDOWS_DESKTOP:
    if PRERELEASE:
        # Never move an installed version's workspaces, database, or legacy credentials.
        DATA_ROOT.mkdir(parents=True, exist_ok=True)
        if DATA_ROOT.resolve() != DATA_ROOT.parent.resolve() / PROFILE_FOLDER:
            raise RuntimeError("The beta profile must not be a redirected directory.")
    elif not (DATA_ROOT / ".beta-import-v1").exists():
        _migrate_windows_data()

LOOMIS_RELAY_DISCOVERY_URL = "https://api.github.com/repos/3xstar/Loomis/contents/relay_endpoint.json"
LOOMIS_RELAY_RAW_URL = "https://raw.githubusercontent.com/3xstar/Loomis/main/relay_endpoint.json"
DEFAULT_RELAY_URL = "https://fine-whale-6730.a.tuna.free"
LOCAL_RELAY_PATHS = tuple(root / "relay_endpoint.json" for root in dict.fromkeys((ROOT, ASSET_ROOT)))
RELAY_CACHE_PATH = PROFILE_ROOT / "relay_cache.json"
logger = logging.getLogger(__name__)
_relay_lock = asyncio.Lock()
_relay_cache: tuple[tuple[str, ...], float] = ((), 0)


def _local_relay_document() -> dict:
    for path in LOCAL_RELAY_PATHS:
        try:
            document = json.loads(path.read_text(encoding="utf-8-sig"))
            _discovered_urls(document)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        return document
    return {}


def _github_client_default() -> str:
    client_id = _local_relay_document().get("github_client_id") if FROZEN else None
    return client_id.strip() if isinstance(client_id, str) and client_id.strip() else "Ov23li2WyGYFcsKt5kb0"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", env_file_encoding="utf-8-sig", env_ignore_empty=True, extra="ignore")

    github_client_id: str = Field(default_factory=_github_client_default)
    loomis_relay_url: str = Field("", validation_alias=AliasChoices("LOOMIS_RELAY_URL", "RELAY_URL"))
    relay_secret: str = ""
    bot_token: str = ""
    relay_enable_bot_polling: bool = True
    relay_recover_projects: bool = True
    loomis_worker_token: str = ""
    api_host: str = "127.0.0.1"
    api_port: int = 8000
    database_url: str = (f"sqlite+aiosqlite:///{(DATA_ROOT / 'loomis.db').as_posix()}"
                         if WINDOWS_DESKTOP else "sqlite+aiosqlite:///./loomis.db")
    whisper_model: str = "base"
    secret_key: str = ""
    brevo_api_key: str = ""
    email_sender: str = "loomis.auth@gmail.com"
    email_sender_name: str = "Loomis"
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""


def _validated_relay_url(url: object) -> str:
    if not isinstance(url, str) or not re.fullmatch(
        r"https://(?:[a-z0-9-]+\.(?:ngrok-free\.(?:dev|app)|ngrok\.(?:app|dev|io))"
        r"|[a-z0-9-]+\.[a-z0-9-]+\.(?:tuna\.am|tuna\.free|2na\.am))/?", url
    ):
        raise ValueError("Invalid relay endpoint")
    return url.rstrip("/")


def _discovered_urls(document: dict) -> tuple[str, ...]:
    if not isinstance(document, dict):
        raise ValueError("Invalid relay endpoint document")
    primary = _validated_relay_url(document["url"])
    urls = [primary]
    fallbacks = document.get("fallback_urls", [])
    if isinstance(fallbacks, list):
        for candidate in fallbacks:
            try:
                urls.append(_validated_relay_url(candidate))
            except ValueError:
                continue
    return tuple(dict.fromkeys(urls))


settings = Settings()
if WINDOWS_DESKTOP and (PRERELEASE or (DATA_ROOT / ".beta-import-v1").exists()
                        or settings.database_url == "sqlite+aiosqlite:///./loomis.db"):
    settings.database_url = f"sqlite+aiosqlite:///{(DATA_ROOT / 'loomis.db').as_posix()}"


async def request_with_proxy_fallback(
    method: str, url: str, *, timeout: float | httpx.Timeout, retry_response=None, **kwargs,
) -> httpx.Response:
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.request(method, url, **kwargs)
        if retry_response is None or not retry_response(response):
            return response
    except (httpx.RequestError, OSError):
        pass
    async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
        return await client.request(method, url, **kwargs)


def _save_relay_urls(urls: tuple[str, ...]) -> None:
    temporary_path = None
    try:
        RELAY_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=RELAY_CACHE_PATH.parent,
                                delete=False) as handle:
            temporary_path = Path(handle.name)
            json.dump({"url": urls[0], "fallback_urls": urls[1:]}, handle)
        temporary_path.replace(RELAY_CACHE_PATH)
    except OSError:
        logger.warning("Could not save the relay endpoint cache")
    finally:
        if temporary_path:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                logger.debug("Could not remove the temporary relay endpoint cache")


def _cached_relay_urls() -> tuple[str, ...]:
    try:
        return _discovered_urls(json.loads(RELAY_CACHE_PATH.read_text(encoding="utf-8-sig")))
    except (OSError, ValueError, KeyError, TypeError):
        return ()


async def get_active_relay_urls(*, refresh: bool = False) -> tuple[str, ...]:
    global _relay_cache
    override = settings.loomis_relay_url.strip().rstrip("/")
    if override:
        return (override,)

    async with _relay_lock:
        urls, deadline = _relay_cache
        if not refresh and monotonic() < deadline:
            return urls
        local = _local_relay_document()
        cached = _cached_relay_urls()
        local_urls = _discovered_urls(local) if local else ()
        if not refresh and (local_urls or cached):
            urls = tuple(dict.fromkeys((*local_urls, *cached)))
        else:
            headers = {"Cache-Control": "no-cache"}
            raw_endpoint = f"{LOOMIS_RELAY_RAW_URL}?t={int(time() * 1000)}"
            for endpoint in (raw_endpoint, LOOMIS_RELAY_DISCOVERY_URL):
                is_api = endpoint == LOOMIS_RELAY_DISCOVERY_URL
                request_headers = {**headers, "Accept": "application/vnd.github+json"} if is_api else headers
                try:
                    response = await request_with_proxy_fallback("GET", endpoint, timeout=4, headers=request_headers)
                    response.raise_for_status()
                    document = response.json()
                    if is_api:
                        document = json.loads(base64.b64decode(document["content"]))
                    urls = _discovered_urls(document)
                except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, binascii.Error):
                    continue
                _save_relay_urls(urls)
                break
            else:
                urls = local_urls or cached or (DEFAULT_RELAY_URL,)
        _relay_cache = (urls, monotonic() + 30)
        return urls

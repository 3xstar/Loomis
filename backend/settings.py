import asyncio
import base64
import binascii
import json
import logging
import os
import re
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic, time

import httpx
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

FROZEN = getattr(sys, "frozen", False)
ASSET_ROOT = Path(sys._MEIPASS) if FROZEN else Path(__file__).resolve().parents[1]
ROOT = Path(sys.executable).resolve().parent if FROZEN else ASSET_ROOT
DATA_ROOT = Path(os.environ.get("LOOMIS_DATA_DIR", ROOT))
LOOMIS_RELAY_DISCOVERY_URL = "https://api.github.com/repos/3xstar/Loomis/contents/relay_endpoint.json"
LOOMIS_RELAY_RAW_URL = "https://raw.githubusercontent.com/3xstar/Loomis/main/relay_endpoint.json"
DEFAULT_RELAY_URL = "https://fine-whale-6730.a.tuna.free"
LOCAL_RELAY_PATHS = tuple(root / "relay_endpoint.json" for root in dict.fromkeys((ROOT, ASSET_ROOT)))
RELAY_CACHE_PATH = Path.home() / ".loomis" / "relay_cache.json"
try:
    RELAY_SECRET = (ASSET_ROOT / "loomis_relay_secret").read_text(encoding="utf-8").strip() if FROZEN else ""
except FileNotFoundError:
    RELAY_SECRET = ""
logger = logging.getLogger(__name__)
_relay_lock = asyncio.Lock()
_relay_cache: tuple[str, float] = ("", 0)


def _local_relay_document() -> dict:
    for path in LOCAL_RELAY_PATHS:
        try:
            document = json.loads(path.read_text(encoding="utf-8-sig"))
            _discovered_url(document)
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
    relay_secret: str = RELAY_SECRET
    bot_token: str = ""
    relay_enable_bot_polling: bool = True
    relay_recover_projects: bool = True
    loomis_worker_token: str = ""
    api_host: str = "127.0.0.1"
    api_port: int = 8000
    database_url: str = "sqlite+aiosqlite:///./loomis.db"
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


def _discovered_url(document: dict) -> str:
    url = document["url"]
    if not isinstance(url, str) or not re.fullmatch(
        r"https://(?:[a-z0-9-]+\.(?:ngrok-free\.(?:dev|app)|ngrok\.(?:app|dev|io))"
        r"|[a-z0-9-]+\.[a-z0-9-]+\.(?:tuna\.am|tuna\.free|2na\.am))/?", url
    ):
        raise ValueError("Invalid relay endpoint")
    return url.rstrip("/")


settings = Settings()


def _save_relay_url(url: str) -> None:
    temporary_path = None
    try:
        RELAY_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=RELAY_CACHE_PATH.parent,
                                delete=False) as handle:
            temporary_path = Path(handle.name)
            json.dump({"url": url}, handle)
        temporary_path.replace(RELAY_CACHE_PATH)
    except OSError:
        logger.warning("Could not save the relay endpoint cache")
    finally:
        if temporary_path:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                logger.debug("Could not remove the temporary relay endpoint cache")


async def get_active_relay_url(*, refresh: bool = False) -> str:
    global _relay_cache
    override = settings.loomis_relay_url.strip().rstrip("/")
    if override:
        return override

    async with _relay_lock:
        url, deadline = _relay_cache
        if not refresh and monotonic() < deadline:
            return url
        _relay_cache = ("", 0)
        if FROZEN:
            try:
                url = _discovered_url(_local_relay_document())
            except (ValueError, KeyError):
                url = DEFAULT_RELAY_URL
            _relay_cache = (url, monotonic() + 30)
            return url
        headers = {"Cache-Control": "no-cache"}
        raw_endpoint = f"{LOOMIS_RELAY_RAW_URL}?t={int(time() * 1000)}"
        async with httpx.AsyncClient(timeout=4) as client:
            for endpoint in (raw_endpoint, LOOMIS_RELAY_DISCOVERY_URL):
                is_api = endpoint == LOOMIS_RELAY_DISCOVERY_URL
                request_headers = {**headers, "Accept": "application/vnd.github+json"} if is_api else headers
                try:
                    response = await client.get(endpoint, headers=request_headers)
                    response.raise_for_status()
                    document = response.json()
                    if is_api:
                        document = json.loads(base64.b64decode(document["content"]))
                    url = _discovered_url(document)
                except (httpx.HTTPError, ValueError, KeyError, TypeError, binascii.Error):
                    continue
                _save_relay_url(url)
                break
            else:
                for path in (RELAY_CACHE_PATH, *LOCAL_RELAY_PATHS):
                    try:
                        url = _discovered_url(json.loads(path.read_text(encoding="utf-8-sig")))
                    except (OSError, ValueError, KeyError, TypeError):
                        continue
                    break
                else:
                    url = DEFAULT_RELAY_URL
        _relay_cache = (url, monotonic() + 30)
        return url


def invalidate_relay_url(url: str) -> None:
    global _relay_cache
    if _relay_cache[0] == url:
        _relay_cache = ("", 0)

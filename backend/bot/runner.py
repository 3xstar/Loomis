"""Client-side Telegram relay operations."""

import httpx
from fastapi import HTTPException

from backend.services.relay import relay_request


async def telegram_relay(path: str, **body) -> dict:
    try:
        return await relay_request(f"telegram/{path}", body)
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(503, "Релей-сервер Telegram недоступен.") from exc


async def telegram_event(key: str) -> dict:
    return await telegram_relay("poll", key=key)

"""Explicit, read-only Loomis connectivity diagnostic for desktop accounts."""

import asyncio
import os

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select

from backend.api import auth
from backend.database.models import DesktopAuthSession, utc_now
from backend.services.relay import RelayUnavailable, relay_http_request

router = APIRouter(prefix="/api/desktop", include_in_schema=False)


async def probe_relay(token: str, account_id: int) -> str:
    """Check the existing relay and verified identity without mutation or refresh."""
    try:
        # The total deadline includes endpoint discovery and any proxy fallback.
        async with asyncio.timeout(5):
            response = await relay_http_request(
                "GET", "api/auth/me", timeout=3,
                headers={"Authorization": f"Bearer {token}"},
            )
    except (TimeoutError, RelayUnavailable):
        return "service_unavailable"
    if response.status_code in (401, 403):
        return "authentication_required"
    if response.status_code >= 500 or response.status_code in (408, 429):
        return "service_unavailable"
    if response.status_code != 200:
        return "inconclusive"
    try:
        actual = response.json().get("id")
    except (AttributeError, ValueError):
        return "inconclusive"
    if type(actual) is not int or actual != account_id:
        return "inconclusive"
    return "connected"


@router.get("/connection")
async def desktop_connection(request: Request, session: auth.Session, user: auth.CurrentUser):
    if os.environ.get("LOOMIS_DESKTOP_EMBEDDED") != "1":
        raise HTTPException(404)

    # Reuse the current account's existing authenticated Relay session only.
    # No refresh, cloud model, third-party health probe or credential return.
    token = request.headers.get("authorization", "").partition(" ")[2]
    claims = auth.access_claims(token)
    key = claims.get("desktop") or (token.partition("~")[2] if not claims else "")
    central_id = user.central_account_id
    status = "authentication_required"
    if key and type(central_id) is int and central_id > 0:
        relay_token = await session.scalar(select(DesktopAuthSession.token).where(
            DesktopAuthSession.key == key, DesktopAuthSession.user_id == user.id,
            DesktopAuthSession.expires_at > utc_now(),
        ))
        if relay_token:
            # Release the DB transaction before making any network request.
            await session.rollback()
            status = await probe_relay(relay_token, central_id)
    return JSONResponse({"status": status}, headers={"Cache-Control": "no-store"})

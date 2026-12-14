"""Loomis connection probes report status without changing session or project state."""
import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import httpx
import pytest

from backend.api import auth, connectivity
from backend.database.db import async_session_factory
from backend.database.models import DesktopAuthSession, User, utc_now
from backend.main import app
from backend.services.relay import RelayUnavailable


@pytest.mark.parametrize(("code", "payload", "expected"), [
    (200, {"id": 101}, "connected"),
    (200, {"id": 103}, "inconclusive"),
    (200, {"id": True}, "inconclusive"),
    (200, ["not a profile"], "inconclusive"),
    (401, {}, "authentication_required"),
    (403, {}, "authentication_required"),
    (404, {}, "inconclusive"),
    (429, {}, "service_unavailable"),
    (503, {}, "service_unavailable"),
])
def test_probe_classifies_only_confirmed_responses(monkeypatch, code, payload, expected):
    request = AsyncMock(return_value=httpx.Response(code, json=payload))
    monkeypatch.setattr(connectivity, "relay_http_request", request)
    assert asyncio.run(connectivity.probe_relay("test-central", 101)) == expected
    request.assert_awaited_once_with(
        "GET", "api/auth/me", timeout=3, headers={"Authorization": "Bearer test-central"},
    )


@pytest.mark.parametrize("error", [TimeoutError(), RelayUnavailable("test endpoint unavailable")])
def test_timeout_or_transport_failure(monkeypatch, error):
    monkeypatch.setattr(connectivity, "relay_http_request", AsyncMock(side_effect=error))
    assert asyncio.run(connectivity.probe_relay("test-central", 101)) == "service_unavailable"


def test_api_is_desktop_authenticated_and_read_only(monkeypatch):
    outbound = AsyncMock(return_value=httpx.Response(200, json={"id": 101, "username": "not returned"}))
    monkeypatch.setattr(connectivity, "relay_http_request", outbound)

    async def verify():
        async with async_session_factory() as session:
            session.add_all((User(id=20, central_account_id=101), User(id=21, central_account_id=102)))
            await session.flush()
            session.add(DesktopAuthSession(key="first-device", token="central-one", user_id=20,
                                           expires_at=utc_now() + timedelta(minutes=5)))
            await session.commit()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            path = "/api/desktop/connection"
            def bearer(token):
                return {"Authorization": f"Bearer {token}"}
            good = bearer(auth._access_token(20, "first-device"))
            assert (await client.get(path, headers=good)).status_code == 404
            monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")
            assert (await client.get(path)).status_code == 401
            assert (await client.get(path, headers=bearer(auth._access_token(21, "first-device")))).status_code == 401
            other = await client.get(path, headers=bearer(auth._access_token(21)))
            assert other.json() == {"status": "authentication_required"}
            outbound.assert_not_awaited()
            reply = await client.get(path, headers=good)
            assert reply.json() == {"status": "connected"}
            assert reply.headers["Cache-Control"] == "no-store"
            outbound.assert_awaited_once_with(
                "GET", "api/auth/me", timeout=3, headers={"Authorization": "Bearer central-one"},
            )
        async with async_session_factory() as session:
            row = await session.get(DesktopAuthSession, "first-device")
            assert row.token == "central-one" and row.user_id == 20

    monkeypatch.delenv("LOOMIS_DESKTOP_EMBEDDED", raising=False)
    asyncio.run(verify())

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
from backend.services import relay
from backend.services.relay import RelayUnavailable


@pytest.fixture
def relay_routes(monkeypatch):
    urls = ("https://primary.invalid", "https://backup.invalid", "https://last.invalid")
    monkeypatch.setattr(relay, "get_active_relay_urls", AsyncMock(return_value=urls))
    send = AsyncMock()
    monkeypatch.setattr(httpx.AsyncClient, "request", send)
    return send


@pytest.mark.parametrize("html", [True, False])
def test_profile_503_recovers_only_on_configured_route(relay_routes, html):
    first = httpx.Response(503, html="down") if html else httpx.Response(503, json={"detail": "down"})
    relay_routes.side_effect = [first, httpx.Response(200, json={"id": 100})]
    response = asyncio.run(relay.relay_http_request("GET", "desktop/profile", timeout=5))
    assert response.json() == {"id": 100}
    assert [call.args[1] for call in relay_routes.await_args_list] == [
        "https://primary.invalid/relay/desktop/profile", "https://backup.invalid/relay/desktop/profile",
    ]


@pytest.mark.parametrize("method,path,headers,count", [
    ("GET", "api/auth/me", {}, 1), ("GET", "desktop/profile", {"x-should-retry": "false"}, 1),
    ("GET", "desktop/profile", {"Retry-After": "60"}, 1), ("GET", "desktop/profile", {}, 2),
    ("POST", "api/auth/refresh", {}, 1), ("PATCH", "api/auth/me", {}, 1),
    ("POST", "desktop/projects", {}, 1), ("DELETE", "test", {}, 1),
])
@pytest.mark.parametrize("html", [True, False])
def test_relay_503_does_not_duplicate_mutations_or_leak_details(relay_routes, method, path, headers, count, html):
    relay_routes.return_value = (httpx.Response(503, headers=headers, html="private") if html else
                                 httpx.Response(503, headers=headers, json={"detail": "private"}))
    response = asyncio.run(relay.relay_http_request(method, path, timeout=5))
    assert response.status_code == 503 and response.json() == {"detail": relay.RELAY_UNAVAILABLE}
    assert response.headers.get("Retry-After") == headers.get("Retry-After")
    assert relay_routes.await_count == count


@pytest.mark.parametrize("error", [httpx.ReadTimeout("timeout"), httpx.WriteError("lost"), OSError("reset")])
def test_relay_post_interrupted_does_not_replay(relay_routes, error):
    relay_routes.side_effect = error
    with pytest.raises(RelayUnavailable):
        asyncio.run(relay.relay_http_request("POST", "desktop/projects", timeout=5))
    relay_routes.assert_awaited_once()


@pytest.mark.parametrize("status", [401, 403])
def test_relay_profile_auth_refusal_is_final(relay_routes, status):
    relay_routes.return_value = httpx.Response(status, json={})
    assert asyncio.run(relay.relay_http_request("GET", "desktop/profile", timeout=5)).status_code == status
    relay_routes.assert_awaited_once()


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

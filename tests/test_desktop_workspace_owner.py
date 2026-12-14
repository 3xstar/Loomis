"""Embedded workspace identity comes from a signed local session, not the renderer."""
import asyncio

import httpx

from backend.api.auth import _access_token
from backend.database.db import async_session_factory
from backend.database.models import User
from backend.main import app


def test_only_authenticated_linked_account_gets_desktop_workspace_owner(monkeypatch):
    async def verify():
        async with async_session_factory() as session:
            session.add_all((User(id=20, central_account_id=101), User(id=21), User(id=22, central_account_id=102)))
            await session.commit()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            path = "/api/desktop/workspace-owner"
            def bearer(token):
                return {"Authorization": f"Bearer {token}"}

            monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")
            assert (await client.get(path)).status_code == 401
            assert (await client.get(path, headers=bearer("invalid"))).status_code == 401
            assert (await client.get(path, headers=bearer(_access_token(21)))).status_code == 403
            for local_id, central_id in ((20, 101), (22, 102)):
                reply = await client.get(path, params={"account_id": 404}, headers=bearer(_access_token(local_id)))
                assert reply.status_code == 200 and reply.json() == {"account_id": central_id}
            monkeypatch.delenv("LOOMIS_DESKTOP_EMBEDDED")
            assert (await client.get(path, headers=bearer(_access_token(20)))).status_code == 404

    asyncio.run(verify())

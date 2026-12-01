import os
import unittest
from contextlib import AsyncExitStack
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.api import auth
from backend.bot import handlers
from backend.database.db import get_session
from backend.database.models import ArchivedAccountIdentity, Project, User
from backend.main import initialize_schema
from backend.services import desktop_auth
from relay_server.main import app as relay


class CrossClientAuthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.stack = AsyncExitStack()
        await self.stack.__aenter__()
        self.addAsyncCleanup(self.stack.aclose)
        self.central = await self.create_db()
        self.local = await self.create_db()
        self.app = FastAPI()
        self.app.include_router(auth.router)

        async def central_session():
            async with self.central() as session:
                yield session

        relay.dependency_overrides[get_session] = central_session
        self.stack.callback(relay.dependency_overrides.pop, get_session)
        relay_client = await self.stack.enter_async_context(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=relay), base_url="https://relay.test",
        ))

        async def central_request(method, path, *, token=None, body=None, language=""):
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            if body:
                headers["Content-Type"] = "application/json"
            return await relay_client.request(method, f"/relay{path}", headers=headers, content=body)

        self.stack.enter_context(patch.dict(os.environ, {"LOOMIS_DESKTOP_CHILD": "1"}))
        self.stack.enter_context(patch.object(auth, "relay_enabled", return_value=True))
        self.stack.enter_context(patch.object(auth, "telegram_relay_enabled", return_value=False))
        self.stack.enter_context(patch.object(auth, "_telegram_bot_username", AsyncMock(return_value="loomis_bot")))
        self.stack.enter_context(patch.object(auth, "send_verification", AsyncMock()))
        self.stack.enter_context(patch.object(desktop_auth, "async_session_factory", self.local))
        self.stack.enter_context(patch.object(desktop_auth, "central_request", central_request))
        self.stack.enter_context(patch.object(auth, "exchange_github_device", AsyncMock(return_value="github-token")))
        self.stack.enter_context(patch.object(auth, "github_profile", AsyncMock(return_value=(99, "Octocat", None))))
        self.stack.enter_context(patch.object(auth, "github_verified_emails", AsyncMock(return_value=("octo@example.com",))))
        self.desktop = await self.stack.enter_async_context(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://desktop.test",
        ))

    async def create_db(self):
        engine = create_async_engine("sqlite+aiosqlite://")
        self.stack.push_async_callback(engine.dispose)
        async with engine.begin() as connection:
            await connection.run_sync(initialize_schema)
        return async_sessionmaker(engine, expire_on_commit=False)

    async def github_from_desktop(self):
        response = await self.desktop.post("/api/auth/github/login/poll", json={
            "device_code": "example", "expires_at": 2_000_000_000, "signature": "a" * 64,
        })
        self.assertEqual(response.status_code, 200, response.text)
        return {"Authorization": f"Bearer {response.json()['access_token']}"}

    async def github_from_bot(self):
        async with self.central() as session:
            user = await auth.github_login_account(session, "github-token", telegram_id=105)
            await handlers.complete_bot_sign_in(session, user, type("Sender", (), {
                "id": 105, "username": "octo", "full_name": "Octo",
            })(), {})
            return user.id

    async def assert_central_count(self, expected):
        async with self.central() as session:
            self.assertEqual(await session.scalar(select(func.count(User.id))), expected)

    async def test_desktop_github_bot_github_and_telegram_use_existing_local_owner(self):
        async with self.local() as session:
            previous = User(id=42, github_account_id=99, github_username="octocat",
                            username="legacy_user", login_name="legacy_user",
                            password_hash="a" * 32 + ":" + "b" * 64)
            session.add(previous)
            await session.flush()
            session.add(Project(name="Local project", owner_id=previous.id))
            await session.commit()

        headers = await self.github_from_desktop()
        central_id = await self.github_from_bot()
        me = (await self.desktop.get("/api/auth/me", headers=headers)).json()
        self.assertEqual((me["id"], me["telegram_id"], me["has_password"]), (42, 105, True))
        async with self.central() as session:
            central = await session.get(User, central_id)
            self.assertEqual((central.login_name, central.password_hash), ("legacy_user", previous.password_hash))
        async with self.local() as session:
            self.assertEqual(await session.scalar(select(Project.owner_id)), 42)
            self.assertEqual((await session.get(User, 42)).central_account_id, central_id)

        flow = (await self.desktop.post("/api/auth/telegram/login/start")).json()
        async with self.central() as session:
            user = await auth.confirm_telegram_login_link(
                session, flow["deep_link"].split("auth_")[1], 105, "@octo", None,
            )
            self.assertEqual(user.id, central_id)
        response = await self.desktop.post("/api/auth/telegram/login/poll", json={"key": flow["key"]})
        self.assertEqual(response.json()["status"], "authorized")
        await self.assert_central_count(1)

    async def test_bot_then_desktop_matches_verified_email_and_github(self):
        async with self.central() as session:
            user = User(email="OCTO@example.com", email_verified=True, username="existing", telegram_id=105)
            session.add(user)
            await session.commit()
            expected_id = user.id
        self.assertEqual(await self.github_from_bot(), expected_id)
        headers = await self.github_from_desktop()
        me = (await self.desktop.get("/api/auth/me", headers=headers)).json()
        self.assertEqual((me["username"], me["telegram_id"], me["github_username"]), ("existing", 105, "Octocat"))
        await self.assert_central_count(1)

    async def test_conflicting_identities_do_not_create_or_merge_accounts(self):
        async with self.central() as session:
            session.add_all([User(github_account_id=99), User(email="octo@example.com", email_verified=True)])
            await session.commit()
        response = await self.desktop.post("/api/auth/github/login/poll", json={
            "device_code": "example", "expires_at": 2_000_000_000, "signature": "a" * 64,
        })
        self.assertEqual(response.status_code, 409, response.text)
        await self.assert_central_count(2)

    async def test_desktop_register_and_link_telegram_then_bot_github(self):
        credentials = {"username": "desktop_user", "password": "Bj7!mQ2#vP5$", "email": "octo@example.com"}
        with patch.object(auth.secrets, "randbelow", return_value=135790):
            signup = await self.desktop.post("/api/auth/register", json=credentials)
        self.assertEqual(signup.status_code, 202, signup.text)
        verified = await self.desktop.post("/api/auth/register/verify", json={
            "key": signup.json()["key"], "code": "135790",
        })
        self.assertEqual(verified.status_code, 201, verified.text)
        headers = {"Authorization": f"Bearer {verified.json()['access_token']}"}
        link = await self.desktop.post("/api/auth/generate-link-code", headers=headers)
        self.assertEqual(link.status_code, 200, link.text)
        async with self.central() as session:
            self.assertTrue(await auth.link_telegram(session, link.json()["code"], 105, "@octo"))
        poll = await self.desktop.post("/api/auth/telegram/link/poll", headers=headers,
                                       json={"key": link.json()["key"]})
        self.assertEqual(poll.json(), {"status": "authorized"})
        await self.github_from_bot()
        me = (await self.desktop.get("/api/auth/me", headers=headers)).json()
        self.assertEqual((me["username"], me["telegram_id"], me["github_username"]), ("desktop_user", 105, "Octocat"))
        await self.assert_central_count(1)

    async def test_case_insensitive_email_migration_preserves_rows_and_projects(self):
        engine = self.central.kw["bind"]
        async with engine.begin() as connection:
            await connection.execute(text("DROP INDEX ux_users_email_normalized"))
        async with self.central() as session:
            session.add_all([User(id=1, email="a@example.com"), User(id=2, email="A@EXAMPLE.COM", email_verified=True)])
            await session.flush()
            session.add(Project(name="Legacy project", owner_id=1))
            await session.commit()
        async with engine.begin() as connection:
            await connection.run_sync(initialize_schema)
        async with self.central() as session:
            self.assertIsNone((await session.get(User, 1)).email)
            self.assertEqual((await session.get(User, 2)).email, "A@EXAMPLE.COM")
            archive = await session.scalar(select(ArchivedAccountIdentity))
            self.assertEqual(archive.fields["email"], "a@example.com")
            self.assertEqual(await session.scalar(select(Project.owner_id)), 1)
        await self.assert_central_count(2)

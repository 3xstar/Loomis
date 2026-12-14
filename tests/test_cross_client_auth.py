import asyncio
import os
import unittest
from contextlib import AsyncExitStack
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI, HTTPException
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.api import auth, projects
from backend.bot import handlers
from backend.core.orchestrator import orchestrator
from backend.database.db import get_session
from backend.database.models import ArchivedAccountIdentity, DesktopAuthSession, Project, RefreshSession, SpecItem, User, utc_now
from backend.main import initialize_schema
from backend.services import desktop_auth, project_sync
from relay_server.main import app as relay


class CrossClientAuthTests(unittest.IsolatedAsyncioTestCase):
    password = "Bj7!mQ2#vP5$"

    def registration(self, username="desktop_user"):
        return {"username": username, "password": self.password, "password_confirm": self.password}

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

    async def test_desktop_telegram_recovery_and_unlink_use_central_bot_without_client_secret(self):
        from backend.services import relay as relay_transport

        bot = AsyncMock()
        private_transport = AsyncMock()
        self.stack.enter_context(patch.object(orchestrator, "bot", bot))
        self.stack.enter_context(patch.object(auth, "telegram_relay_enabled", relay_transport.telegram_relay_enabled))
        self.stack.enter_context(patch.object(auth, "telegram_relay", private_transport))
        self.stack.enter_context(patch.object(relay_transport.settings, "relay_secret", ""))
        self.stack.enter_context(patch.object(relay_transport.settings, "bot_token", "12345:fixture"))
        self.stack.enter_context(patch.object(relay_transport.settings, "relay_enable_bot_polling", True))

        async with self.central() as session:
            user = await auth.create_account(session, auth.SignUpCredentials(**self.registration()),
                                             telegram_id=105, github_account_id=99)
            await session.commit()

        recovery = await self.desktop.post("/api/auth/recovery/start", json={
            "identifier": "desktop_user", "method": "telegram",
        })
        self.assertEqual(recovery.status_code, 202, recovery.text)
        key = recovery.json()["key"]
        bot.send_message.assert_awaited_once()
        self.assertEqual(bot.send_message.await_args.args[0], 105)
        async with self.central() as session:
            self.assertTrue(await auth.resolve_recovery_telegram(session, 105, key, True))
        poll = await self.desktop.post("/api/auth/recovery/poll", json={"key": key})
        self.assertEqual(poll.json()["status"], "authorized")
        new_password = "Mn8!zF4#rY6$"
        reset = await self.desktop.post("/api/auth/recovery/finish", json={"key": key, "password": new_password})
        self.assertEqual(reset.status_code, 200, reset.text)
        headers = {"Authorization": f"Bearer {reset.json()['access_token']}"}

        unlink = await self.desktop.post("/api/auth/telegram/unlink", headers=headers)
        self.assertEqual(unlink.status_code, 202, unlink.text)
        self.assertEqual(bot.send_message.await_count, 2)
        key = unlink.json()["key"]
        async with self.central() as session:
            self.assertTrue(await auth.resolve_telegram_unlink(session, 105, key))
        poll = await self.desktop.post("/api/auth/telegram/unlink/poll", headers=headers, json={"key": key})
        self.assertEqual(poll.json()["status"], "authorized")
        self.assertIsNone(poll.json()["user"]["telegram_id"])
        private_transport.assert_not_awaited()

    async def github_from_desktop(self):
        response = await self.desktop.post("/api/auth/github/login/poll", json={
            "device_code": "example", "expires_at": 2_000_000_000, "signature": "a" * 64,
        })
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        if result["status"] == "needs_registration":
            await self.assert_central_count(0)
            response = await self.desktop.post("/api/auth/complete-oauth", json={
                **self.registration(), "pending_token": result["pending_token"],
            })
            self.assertEqual(response.status_code, 201, response.text)
            result = response.json()
        return {"Authorization": f"Bearer {result['access_token']}"}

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

    async def test_desktop_refresh_rotation_password_change_and_logout(self):
        async with self.central() as session:
            user = await auth.create_account(session, auth.SignUpCredentials(**self.registration()))
            await session.commit()
            user_id = user.id

        async def login(password):
            response = await self.desktop.post("/api/auth/login", json={
                "username": "desktop_user", "password": password,
            })
            self.assertEqual(response.status_code, 200, response.text)
            pair = response.json()
            claims = auth.access_claims(pair["access_token"])
            self.assertEqual(claims["exp"] - claims["iat"], 3600)
            return pair

        async def refresh(pair):
            return await self.desktop.post("/api/auth/refresh", json={"refresh_token": pair["refresh_token"]})

        initial = await login(self.password)
        async with self.central() as session:
            stored = await session.get(RefreshSession, auth.refresh_hash(initial["refresh_token"]))
            self.assertEqual(stored.user_id, user_id)
            self.assertFalse(stored.revoked)

        response = await refresh(initial)
        self.assertEqual(response.status_code, 200, response.text)
        rotated = response.json()
        self.assertNotEqual(initial["refresh_token"], rotated["refresh_token"])
        self.assertNotEqual(initial["access_token"], rotated["access_token"])
        self.assertEqual((await self.desktop.get("/api/auth/me", headers={
            "Authorization": f"Bearer {rotated['access_token']}",
        })).status_code, 200)
        async with self.central() as session:
            consumed = await session.get(RefreshSession, auth.refresh_hash(initial["refresh_token"]))
            successor = await session.get(RefreshSession, auth.refresh_hash(rotated["refresh_token"]))
            self.assertTrue(consumed.revoked)
            self.assertFalse(successor.revoked)
            self.assertEqual(consumed.family, successor.family)
            consumed.expires_at = utc_now() - timedelta(seconds=1)
            await session.commit()

        independent = await login(self.password)
        self.assertEqual((await refresh(initial)).status_code, 401)
        self.assertEqual((await self.desktop.get("/api/auth/me", headers={
            "Authorization": f"Bearer {rotated['access_token']}",
        })).status_code, 401)
        async with self.central() as session:
            successor = await session.get(RefreshSession, auth.refresh_hash(rotated["refresh_token"]))
            self.assertTrue(successor.revoked)
        self.assertEqual((await refresh(rotated)).status_code, 401)
        self.assertEqual((await refresh(independent)).status_code, 200)

        first, second = await login(self.password), await login(self.password)
        new_password = "Mn8!zF4#rY6$"
        response = await self.desktop.patch("/api/auth/credentials", headers={
            "Authorization": f"Bearer {first['access_token']}",
        }, json={"old_password": self.password, "password": new_password})
        self.assertEqual(response.status_code, 200, response.text)
        replacement = response.json()
        self.assertEqual((await refresh(first)).status_code, 401)
        self.assertEqual((await refresh(second)).status_code, 401)

        another = await login(new_password)
        active_headers = [
            {"Authorization": f"Bearer {pair['access_token']}"}
            for pair in (replacement, another)
        ]
        for headers in active_headers:
            self.assertEqual((await self.desktop.get("/api/auth/me", headers=headers)).status_code, 200)

        response = await self.desktop.post("/api/auth/logout", json={
            "refresh_token": replacement["refresh_token"],
        })
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual((await refresh(replacement)).status_code, 401)
        self.assertEqual((await refresh(another)).status_code, 401)
        for headers in active_headers:
            self.assertEqual((await self.desktop.get("/api/auth/me", headers=headers)).status_code, 401)

    async def test_desktop_language_survives_relay_failure_and_stale_profile(self):
        headers = await self.github_from_desktop()
        await self.github_from_bot()
        request_relay = desktop_auth.central_request

        async def unavailable(method, path, **kwargs):
            if method == "PATCH":
                raise HTTPException(503, "Relay unavailable")
            return await request_relay(method, path, **kwargs)

        async def malformed(method, path, **kwargs):
            if method == "PATCH":
                return httpx.Response(200, text="<html>retry later</html>")
            return await request_relay(method, path, **kwargs)

        for relay_request in (unavailable, malformed):
            with patch.object(desktop_auth, "central_request", relay_request):
                response = await self.desktop.patch("/api/auth/me", headers=headers, json={"language": "en"})
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["language"], "en")
                response = await self.desktop.get("/api/auth/me", headers=headers)
                self.assertEqual(response.json()["language"], "en")
                self.assertTrue(response.json()["language_sync_pending"])

        async with self.local() as session:
            self.assertEqual(await session.scalar(select(User.language)), "en")
        async with self.central() as session:
            self.assertEqual(await session.scalar(select(User.language)), "ru")

        bot = object()
        with patch.object(orchestrator, "bot", bot), patch.object(
            auth, "refresh_local_navigation", AsyncMock(),
        ) as refresh_navigation:
            response = await self.desktop.get("/api/auth/me", headers=headers)
            refresh_navigation.assert_awaited_once_with(bot, 105, "en", signed_in=True)
        self.assertEqual(response.json()["language"], "en")
        async with self.central() as session:
            self.assertEqual(await session.scalar(select(User.language)), "en")

        response = await self.desktop.get("/api/auth/me", headers=headers)
        self.assertEqual(response.json()["language"], "en")
        self.assertFalse(response.json()["language_sync_pending"])
        response = await self.desktop.patch("/api/auth/me", headers=headers, json={"language": "ru"})
        self.assertEqual(response.json()["language"], "ru")
        async with self.central() as session:
            self.assertEqual(await session.scalar(select(User.language)), "ru")

    async def test_project_exchange_between_desktop_and_bot(self):
        self.app.include_router(projects.router)

        async def local_session():
            async with self.local() as session:
                yield session

        self.app.dependency_overrides[get_session] = local_session
        self.stack.enter_context(patch.object(project_sync, "async_session_factory", self.local))
        workspace = Path(self.stack.enter_context(TemporaryDirectory()))
        headers = await self.github_from_desktop()
        central_id = await self.github_from_bot()
        async with self.local() as session:
            owner_id, token = (await session.execute(
                select(DesktopAuthSession.user_id, DesktopAuthSession.token)
            )).one()
        async with self.central() as session:
            bot_project = await projects.create_project(session, central_id, projects.ProjectCreateRequest(
                name="Bot project", workspace_path=str(workspace / "server"),
            ), initiated_from_telegram=True)

        response = await self.desktop.post("/api/projects", headers=headers, json={
            "name": "Desktop project", "workspace_path": str(workspace / "desktop"),
        })
        self.assertEqual(response.status_code, 201, response.text)
        desktop_project = response.json()
        desktop_id = desktop_project["id"]
        self.assertEqual(desktop_id, bot_project.id)
        self.assertNotEqual(desktop_project["sync_id"], bot_project.sync_id)
        url = f"/api/projects/{desktop_id}"
        response = await self.desktop.post(f"{url}/spec-items", headers=headers, json={"text": "Initial spec"})
        self.assertEqual(response.status_code, 201, response.text)
        item_id = response.json()["id"]

        self.stack.enter_context(patch.object(project_sync, "_relay_versions", {}))
        self.stack.enter_context(patch.object(project_sync, "_sync_requested", asyncio.Event()))
        transfers = []
        request = desktop_auth.central_request

        async def record(*args, **kwargs):
            response = await request(*args, **kwargs)
            transfers.append(tuple(project_sync.ProjectExchange.model_validate_json(body)
                                   for body in (kwargs["body"], response.content)))
            return response

        async def exchange():
            with patch.object(desktop_auth, "central_request", record):
                await project_sync.sync_desktop_projects(owner_id, token)

        await exchange()
        with patch.object(project_sync, "snapshots", AsyncMock()) as snapshots:
            await exchange()
            snapshots.assert_not_awaited()
        self.assertEqual([side.projects for side in transfers[-1]], [[], []])
        with patch.object(desktop_auth, "central_request", AsyncMock(side_effect=httpx.ReadTimeout("offline"))):
            with self.assertRaises(httpx.ReadTimeout):
                await project_sync.sync_desktop_projects(owner_id, token)
        await exchange()
        self.assertEqual(len(transfers[-1][0].projects), 2)

        async def legacy_relay(method, path, *, token, body):
            payload = project_sync.ProjectExchange.model_validate_json(body)
            return await request(method, path, token=token, body=payload.model_dump_json(
                exclude={"versions"},
            ).encode())

        with patch.object(desktop_auth, "central_request", legacy_relay):
            await project_sync.sync_desktop_projects(owner_id, token)
        self.assertNotIn(owner_id, project_sync._relay_versions)
        await exchange()
        self.assertEqual(len(transfers[-1][0].projects), 2)
        project_sync._sync_requested.clear()
        with patch.object(projects, "reconcile_workspace", AsyncMock(return_value=None)) as reconcile:
            desktop_rows = (await self.desktop.get("/api/projects", headers=headers)).json()
            reconcile.assert_not_awaited()
            self.assertFalse(project_sync._sync_requested.is_set())
            self.assertEqual((await self.desktop.get(url, headers=headers)).status_code, 200)
            reconcile.assert_awaited_once()
        self.assertEqual([(row["id"], row["sync_id"]) for row in desktop_rows], [
            (desktop_id, desktop_project["sync_id"]), (desktop_id + 1, bot_project.sync_id),
        ])
        async with self.central() as session:
            account = await session.get(User, central_id)
            imported = await handlers.owned_project(session, account, bot_project.id + 1)
            self.assertEqual(imported.sync_id, desktop_project["sync_id"])
            self.assertIsNone(imported.workspace_path)
            item = await session.scalar(select(SpecItem).where(SpecItem.project_id == imported.id))
            self.assertEqual(item.content, "Initial spec")
            message = AsyncMock()
            await handlers.show_projects(message, session, account)
            markup = message.answer.await_args.kwargs["reply_markup"]
            self.assertIn("Desktop project", markup.inline_keyboard[0][0].text)

        response = await self.desktop.patch(f"{url}/spec-items/{item_id}", headers=headers, json={"text": "Updated spec"})
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.desktop.post(f"{url}/actions", headers=headers, json={"action": "build_spec"})
        self.assertEqual(response.status_code, 200, response.text)
        await exchange()
        sent, received = transfers[-1]
        self.assertEqual([str(row.sync_id) for row in sent.projects], [desktop_project["sync_id"]])
        self.assertFalse(received.projects)
        # Simulate a relay restored from a backup predating the last exchange.
        async with self.central() as session:
            await session.execute(update(Project).where(Project.id == bot_project.id + 1).values(
                revision=1, spec_content="old",
            ))
            await session.commit()
        await exchange()
        self.assertEqual([len(side.projects) for side in transfers[-1]], [2, 2])
        async with self.central() as session:
            imported = await session.get(Project, bot_project.id + 1)
            self.assertEqual(imported.status, "planning")
            self.assertIn("Updated spec", imported.spec_content)
            original = await session.get(Project, bot_project.id)
            original.spec_content = "Spec from Telegram"
            original.git_repo_url = "https://github.com/example/bot"
            original.plan_content = "Approved plan"
            original.status = "awaiting_approval"
            await session.commit()
        await exchange()
        self.assertEqual([len(side.projects) for side in transfers[-1]], [0, 1])
        async with self.local() as session:
            imported = await session.get(Project, desktop_id + 1)
            self.assertEqual(imported.spec_content, "Spec from Telegram")
            self.assertEqual(imported.plan_content, "Approved plan")
            self.assertEqual(imported.status, "awaiting_approval")
            self.assertEqual(imported.git_repo_url, "https://github.com/example/bot")
            self.assertIsNone(imported.workspace_path)
            stale = (await project_sync.snapshots(session, owner_id))[0]

        response = await self.desktop.delete(url, headers=headers)
        self.assertEqual(response.status_code, 204, response.text)
        await exchange()
        self.assertTrue(transfers[-1][0].versions[desktop_project["sync_id"]].deleted)
        await exchange()
        self.assertEqual([side.projects for side in transfers[-1]], [[], []])
        # Even a stale live copy with a higher revision must lose to a deletion.
        replay = project_sync.ProjectExchange(projects=[
            stale.model_copy(update={"revision": stale.revision + 10**9}),
        ])
        response = await desktop_auth.central_request(
            "POST", "/desktop/projects", token=token, body=replay.model_dump_json(exclude_unset=True).encode(),
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(response.json()["projects"]), 2)
        self.assertNotIn("versions", response.json())
        async with self.central() as session:
            account = await session.get(User, central_id)
            self.assertIsNone(await handlers.owned_project(session, account, bot_project.id + 1))
            await projects.remove_project(await session.get(Project, bot_project.id), session, account)
        await exchange()
        self.assertEqual((await self.desktop.get("/api/projects", headers=headers)).json(), [])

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
            self.assertEqual(central.login_name, "desktop_user")
            self.assertTrue(await auth.password_matches(self.password, central.password_hash))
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

    async def test_desktop_consolidates_matching_local_oauth_links(self):
        async with self.central() as session:
            session.add(User(github_account_id=99, telegram_id=105, email="octo@example.com",
                             email_verified=True, login_name="octocat"))
            await session.commit()
        async with self.local() as session:
            session.add_all([
                User(id=41, github_account_id=99, login_name="octocat"),
                User(id=42, email="OCTO@example.com", email_verified=True, password_hash="legacy"),
                User(id=43, telegram_id=105),
            ])
            await session.flush()
            session.add(Project(name="Local project", owner_id=43))
            await session.commit()

        headers = await self.github_from_desktop()
        me = (await self.desktop.get("/api/auth/me", headers=headers)).json()
        self.assertEqual((me["id"], me["telegram_id"]), (42, 105))

        flow = (await self.desktop.post("/api/auth/telegram/login/start")).json()
        async with self.central() as session:
            await auth.confirm_telegram_login_link(
                session, flow["deep_link"].split("auth_")[1], 105, "@octo", None,
            )
        response = await self.desktop.post("/api/auth/telegram/login/poll", json={"key": flow["key"]})
        self.assertEqual(response.json()["status"], "authorized")
        headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
        self.assertEqual((await self.desktop.get("/api/auth/me", headers=headers)).json()["id"], 42)

        async with self.local() as session:
            self.assertEqual(await session.scalar(select(func.count(User.id))), 3)
            self.assertEqual(await session.scalar(select(Project.owner_id)), 43)
            self.assertIsNone((await session.get(User, 41)).github_account_id)
            self.assertIsNone((await session.get(User, 43)).telegram_id)
            primary = await session.get(User, 42)
            self.assertEqual((primary.github_account_id, primary.telegram_id, primary.login_name), (99, 105, "octocat"))
            self.assertEqual(await session.scalar(select(func.count(ArchivedAccountIdentity.id)).where(
                ArchivedAccountIdentity.reason == "duplicate_profile",
            )), 2)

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
        credentials = {**self.registration(), "email": "octo@example.com"}
        incomplete = await self.desktop.post("/api/auth/register", json={**credentials, "password_confirm": ""})
        self.assertEqual(incomplete.status_code, 422)
        auth.send_verification.assert_not_awaited()
        with patch.object(auth.secrets, "randbelow", return_value=135790):
            signup = await self.desktop.post("/api/auth/register", json=credentials)
        self.assertEqual(signup.status_code, 202, signup.text)
        await self.assert_central_count(0)
        wrong = await self.desktop.post("/api/auth/register/verify", json={
            "key": signup.json()["key"], "code": "000000",
        })
        self.assertEqual(wrong.status_code, 400)
        await self.assert_central_count(0)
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

    async def test_desktop_telegram_requires_password_confirmation(self):
        flow = (await self.desktop.post("/api/auth/telegram/login/start")).json()
        code = flow["deep_link"].split("auth_")[1]
        async with self.central() as session:
            await auth.confirm_telegram_login_link(session, code, 105, "@octo", None)
        poll = (await self.desktop.post("/api/auth/telegram/login/poll", json={"key": flow["key"]})).json()
        self.assertEqual(poll["status"], "needs_registration")
        self.assertNotIn("access_token", poll)
        await self.assert_central_count(0)
        body = {**self.registration(), "pending_token": poll["pending_token"]}
        for rejected in ({**body, "password_confirm": "mismatch"},
                         {**body, "password": "weak", "password_confirm": "weak"}):
            response = await self.desktop.post("/api/auth/complete-oauth", json=rejected)
            self.assertEqual(response.status_code, 422, response.text)
            await self.assert_central_count(0)
        response = await self.desktop.post("/api/auth/complete-oauth", json=body)
        self.assertEqual(response.status_code, 201, response.text)
        replay = await self.desktop.post("/api/auth/complete-oauth", json=body)
        self.assertEqual(replay.status_code, 410)
        await self.assert_central_count(1)
        async with self.central() as session:
            user = await session.scalar(select(User))
            self.assertEqual(user.telegram_id, 105)
            self.assertTrue(await auth.password_matches(self.password, user.password_hash))

    async def test_bot_github_registration_is_bound_to_telegram_sender(self):
        async with self.central() as session:
            pending = await auth.github_login_account(session, "github-token",
                                                      telegram_id=105, telegram_name="@octo")
            self.assertEqual(pending["status"], "needs_registration")
            await self.assert_central_count(0)
            data = auth.OAuthRegistration(**self.registration(), pending_token=pending["pending_token"])
            for sender in (None, 106):
                with self.assertRaises(HTTPException) as expired:
                    await auth.finish_oauth_registration(session, data, telegram_id=sender)
                self.assertEqual(expired.exception.status_code, 410)
            user = await auth.finish_oauth_registration(session, data, telegram_id=105)
            self.assertEqual((user.telegram_id, user.github_account_id, user.email_verified), (105, 99, True))
            self.assertTrue(await auth.password_matches(self.password, user.password_hash))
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

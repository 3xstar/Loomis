"""Public Desktop release artifacts contain no private relay credential."""

import asyncio
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock
from zipfile import ZipFile

import httpx
import pytest

from backend.bot import runner
from backend.services import email_service, relay
from relay_server import main
from scripts.check_windows_build import assert_no_private_config


@pytest.mark.parametrize("filename", [
    "Loomis/_internal/loomis_relay_secret", "Loomis/.ENV", "Loomis/.git/HEAD", "Loomis/.env.local",
    "Loomis/.secret_key", "Loomis/.github-token-key", "Loomis/desktop_session.json",
    "Loomis/_internal/loomis.db", "Loomis/loomis.db-wal", "Loomis/desktop_preferences.json",
])
def test_packaged_private_configuration_is_rejected(filename):
    with ZipFile(BytesIO(), "w") as archive:
        archive.writestr(filename, "fixture only")
        with pytest.raises(RuntimeError, match="Private configuration"):
            assert_no_private_config(archive)


def test_public_config_is_accepted():
    with ZipFile(BytesIO(), "w") as archive:
        archive.writestr("Loomis/.env.example", "")
        archive.writestr("Loomis/relay_endpoint.json", "{}")
        assert_no_private_config(archive)


def test_builder_does_not_read_or_package_a_relay_secret():
    builder = (Path(__file__).resolve().parents[1] / "scripts/build_installer.ps1").read_text(encoding="utf-8-sig")
    assert "RELAY_SECRET" not in builder
    assert "loomis_relay_secret" not in builder
    assert "dotenv_values" not in builder


def test_public_client_does_not_send_private_notifications_or_expose_dev_otp(monkeypatch):
    monkeypatch.setattr(relay, "FROZEN", True)
    monkeypatch.setattr(email_service, "FROZEN", True)
    monkeypatch.setattr(relay.settings, "relay_secret", "")
    monkeypatch.setattr(relay.settings, "bot_token", "")
    monkeypatch.setattr(relay.settings, "brevo_api_key", "")
    monkeypatch.setattr(relay.settings, "smtp_password", "")
    transport = AsyncMock()
    monkeypatch.setattr(runner, "telegram_relay", transport)
    assert relay.telegram_relay_enabled()
    assert not relay.private_telegram_relay_enabled()
    assert not email_service.uses_email_relay()
    assert email_service.verification_hint() is None
    asyncio.run(runner.refresh_relay_navigation(1, "ru", signed_in=True))
    transport.assert_not_awaited()


def test_mail_deliveries_require_trusted_server_credentials(monkeypatch):
    monkeypatch.setattr(main.settings, "relay_secret", "local-test-credential")
    monkeypatch.setattr(main, "email_deadlines", {})
    send = AsyncMock()
    monkeypatch.setattr(main, "deliver_verification", send)

    async def verify():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
            data = {"address": "fixture@example.invalid", "code": "123456", "purpose": "register"}
            rejected = await client.post("/relay/email/send", json=data)
            assert rejected.status_code == 401
            send.assert_not_awaited()
            accepted = await client.post("/relay/email/send", json=data,
                                         headers={"Authorization": "Bearer local-test-credential"})
            assert accepted.status_code == 200
            send.assert_awaited_once()

    asyncio.run(verify())

"""QA launcher must keep its checkout, JWT and Windows profile separate."""

import json
from pathlib import Path

import jwt
import pytest

from scripts import qa_windows_bootstrap as prepare
from scripts import run_windows_game_ui as gui


def test_gui_profile_is_disposable_and_has_only_synthetic_session(tmp_path, monkeypatch):
    legacy = tmp_path / "live-profile"
    legacy.mkdir()
    (legacy / "desktop_session.json").write_text("do not touch", encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(legacy))
    monkeypatch.setenv("LOOMIS_RELAY_URL", "https://live.invalid")
    monkeypatch.setenv("OPENAI_API_KEY", "do-not-inherit")
    monkeypatch.setenv("HTTP_PROXY", "http://live-proxy.invalid")
    disposable = tmp_path / "sandbox"
    (disposable / "Loomis").mkdir(parents=True)
    secret = "a" * 64
    cert = disposable / "loopback.crt"
    editors = {"studio_path": str(tmp_path / "Installed" / "RobloxStudioBeta.exe")}
    gui._seed_test_session(disposable, secret, editors)
    env = gui._gui_environment(disposable, cert, secret)
    assert legacy not in map(Path, (env["LOCALAPPDATA"], env["APPDATA"], env["USERPROFILE"]))
    assert all(env[var] == str(disposable) for var in ("LOCALAPPDATA", "APPDATA", "USERPROFILE"))
    assert env["SSL_CERT_FILE"] == str(cert) and env["NO_PROXY"] == "127.0.0.1,localhost"
    assert env["LOOMIS_RELAY_URL"] == "http://127.0.0.1:1"
    assert "OPENAI_API_KEY" not in env and "HTTP_PROXY" not in env
    assert (legacy / "desktop_session.json").read_text() == "do not touch"
    test = json.loads((disposable / "Loomis" / "desktop_session.json").read_text())
    assert jwt.decode(test["access_token"], secret, algorithms=["HS256"])["sub"] == "101"
    assert json.loads((disposable / "Loomis/game-dev/accounts/account-10101/settings.json").read_text()) == editors


def test_bad_windows_kit_stops_before_touching_checkout(tmp_path):
    (tmp_path / "Windows-QA.bundle").write_bytes(b"not the bundle")
    (tmp_path / "QA-manifest.json").write_text(json.dumps({"sha256": "never matches"}))
    target = tmp_path / "independent"
    with pytest.raises(RuntimeError, match="Контрольная сумма"):
        prepare.prepare_checkout(tmp_path, tmp_path / "source", target)
    assert not target.exists()

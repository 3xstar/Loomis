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


def test_summary_checks_two_versions_of_the_same_game_and_exact_call_count():
    lines = []
    data = {"artifacts": {
        "godot": [{"game_id": "godot-a", "revision_id": "a", "title": "Loomis QA Godot"},
                  {"game_id": "godot-a", "revision_id": "b", "title": "Loomis QA Godot Rev 2"}],
        "roblox": [{"game_id": "roblox-a", "revision_id": "d", "title": "Loomis QA Roblox"},
                   {"game_id": "roblox-a", "revision_id": "e", "title": "Loomis QA Roblox Rev 2",
                    "team": {"preset_id": 1, "reviewer_ids": [2, 3]}}],
    }, "calls": ["QA Godot", "QA Roblox", "QA Godot Rev 2", "QA Roblox Rev 2",
                 "QA Roblox Rev 2 [qa-advisor-level]", "QA Roblox Rev 2 [qa-advisor-playtest]"]}
    assert prepare.check_gui_summary(lines.append, data)
    assert lines == ["godot_original_and_revision=PASS", "roblox_original_and_revision=PASS",
                     "gui_expected_model_calls=PASS total=6", "gui_roblox_team=PASS"]
    data["artifacts"]["roblox"][1]["game_id"] = "accidental-separate-game"
    data["calls"].append("QA Godot")
    lines.clear()
    assert not prepare.check_gui_summary(lines.append, data)
    assert lines == ["godot_original_and_revision=PASS", "roblox_original_and_revision=NOT_VERIFIED",
                     "gui_expected_model_calls=NOT_VERIFIED total=7", "gui_roblox_team=PASS"]


def test_manual_result_uses_explicit_pass_fail_or_skip(monkeypatch):
    entries = iter(("yes", "", "2", "1", "3"))
    monkeypatch.setattr("builtins.input", lambda _: next(entries))
    assert prepare.manual_result("Roblox") == "FAILED"
    assert prepare.manual_result("Godot") == "PASS"
    assert prepare.manual_result("Optional") == "SKIPPED"

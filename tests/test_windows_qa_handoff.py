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
    (disposable / "Loomis-Beta").mkdir(parents=True)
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
    test = json.loads((disposable / "Loomis-Beta" / "desktop_session.json").read_text())
    assert jwt.decode(test["access_token"], secret, algorithms=["HS256"])["sub"] == "101"
    assert json.loads((disposable / "Loomis-Beta/game-dev/accounts/account-10101/settings.json").read_text()) == editors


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


def test_windows_ui_profiles_are_persistent_and_separate_from_each_other_and_live_loomis(tmp_path):
    local = tmp_path / "Local"
    scratch = local / "Temp"
    live = local / "Loomis"
    scratch.mkdir(parents=True)
    live.mkdir()
    original = live / "desktop_session.json"
    original.write_text("unchanged", encoding="utf-8")

    qa = gui._new_qa_profile(local, scratch)
    second = gui._new_qa_profile(local, scratch)
    assert qa != second and qa.parent == second.parent == local / "Loomis-QA"
    assert not qa.is_relative_to(scratch) and not qa.is_relative_to(live)
    game_file = qa / "Loomis/game-dev/accounts/account-10101/workspaces/Example/loomis-game.json"
    game_file.parent.mkdir(parents=True)
    game_file.write_text("preserved", encoding="utf-8")
    (scratch / "temporary.txt").touch()
    import shutil
    shutil.rmtree(scratch)
    assert game_file.read_text(encoding="utf-8") == "preserved"
    assert original.read_text(encoding="utf-8") == "unchanged"


def test_windows_ui_refuses_to_store_persistent_files_in_temp(tmp_path):
    scratch = tmp_path / "Temp"
    inside = scratch / "profile"
    inside.mkdir(parents=True)
    with pytest.raises(RuntimeError, match="Temp"):
        gui._new_qa_profile(inside, scratch)
    assert list(inside.iterdir()) == []


def test_windows_ui_refuses_to_follow_a_qa_root_link(tmp_path):
    local = tmp_path / "Local"
    live = local / "Loomis"
    live.mkdir(parents=True)
    try:
        (local / "Loomis-QA").symlink_to(live, target_is_directory=True)
    except OSError:
        pytest.skip("This system does not allow symlinks.")
    with pytest.raises(RuntimeError, match="redirected"):
        gui._new_qa_profile(local, local / "Temp")
    assert list(live.iterdir()) == []


def test_packaged_ui_gets_persistent_games_profile_without_touching_live_profile(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace

    local = tmp_path / "Local"
    scratch = local / "Temp"
    scratch.mkdir(parents=True)
    live = local / "Loomis"
    live.mkdir()
    original = live / "desktop_session.json"
    original.write_text("unchanged", encoding="utf-8")
    exe = scratch / "Loomis.exe"
    exe.touch()
    monkeypatch.setattr(gui.sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setattr(gui, "gettempdir", lambda: str(scratch))
    monkeypatch.setattr(gui, "_detected_editors", lambda: {})
    monkeypatch.setattr(gui, "_editor_artifacts", lambda profile: {})
    monkeypatch.setattr(gui, "_seed", lambda *_: None)

    @contextmanager
    def model(profile):
        assert profile.parent == local / "Loomis-QA"
        yield "", profile / "cert.pem", [], []

    @contextmanager
    def backend(_command, _cwd, profile, _cert, _secret, *, source):
        assert profile.parent == local / "Loomis-QA"
        assert not source
        yield

    def launch(args, *, cwd, env, check):
        assert args == [exe] and cwd == scratch and not check
        profile = Path(env["LOCALAPPDATA"])
        assert profile.parent == local / "Loomis-QA"
        assert not profile.is_relative_to(Path(env["TEMP"]))
        assert (profile / "Loomis-Beta/desktop_session.json").is_file()
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(gui, "_model_double", model)
    monkeypatch.setattr(gui, "_backend", backend)
    monkeypatch.setattr(gui.subprocess, "run", launch)
    result = gui.launch_qa_window(exe)
    game_folder = Path(result["default_games_dir"])
    assert game_folder.is_relative_to(local / "Loomis-QA")
    assert game_folder.parts[-5:] == ("Loomis-Beta", "game-dev", "accounts", "account-10101", "workspaces")
    assert original.read_text(encoding="utf-8") == "unchanged"

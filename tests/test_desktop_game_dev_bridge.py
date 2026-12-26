"""Native GameDev operations are local and scoped to the verified account."""

from contextlib import contextmanager
import json
import os
import socket
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest
from PIL import Image

from desktop import app
from desktop import game_dev
from worker.gamedev import build_godot_parkour

ORIGIN = "http://127.0.0.1:8123"
PAGE = f"{ORIGIN}/?v=1&desktop=1"
EXAMPLE = Path(__file__).resolve().parents[1] / "docs" / "examples" / "godot-parkour.json"

_REAL_GODOT_SCAN = game_dev._discover_godot
_REAL_STUDIO_SCAN = game_dev._discover_studio


def editor_fixture(path):
    # GetBinaryTypeW rejects empty files. Use a real PE header on Windows.
    # The tests intercept process launches and never run this copy.
    path.write_bytes(Path(sys.executable).read_bytes() if sys.platform == "win32" else b"fixture, not executed")


class NativeWindow:
    def __init__(self):
        self.url = PAGE
        self.selection = None
        self.dialogs = []
        self.show_close_guard = threading.Event()

    def get_current_url(self):
        return self.url

    def create_file_dialog(self, kind, **options):
        self.dialogs.append((kind, options))
        return self.selection

    def run_js(self, _script):
        self.show_close_guard.set()


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    def no_backend(*_args, **_kwargs):
        pytest.fail("No extra backend calls expected in these tests")

    root = tmp_path / "Loomis" / "game-dev"
    monkeypatch.setattr(app, "GAME_DEV_ROOT", root)
    monkeypatch.setattr(app.DesktopAPI, "load_session", lambda self: {"access_token": "fixture-account"})
    monkeypatch.setattr(app.DesktopAPI, "_workspace_owner", lambda self, token: 17 if token == "fixture-account" else None)

    monkeypatch.setattr(app, "build_opener", no_backend)
    monkeypatch.setattr(game_dev, "_discover_godot", lambda: None)
    monkeypatch.setattr(game_dev, "_discover_studio", lambda: None)
    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(FileDialog=SimpleNamespace(OPEN=10)))
    api = app.DesktopAPI(desktop_origin=ORIGIN)
    api._window = NativeWindow()
    return api, root / "accounts" / "account-17"


def design(title):
    spec = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    return {key: title if key == "title" else value
            for key, value in spec.items() if key not in {"version", "game_id", "assets"}}


def model_reply(data, blueprint, *, state="ready"):
    return {"request_id": data["request_id"], "state": state, "known_tokens": 99,
            "engine": data.get("engine", "godot4"),
            "usage_unknown": False, "design": {"version": 1, "game_id": data["game_id"], **blueprint,
                  "assets": {role: game_dev.ASSET_PATHS[role][0] for role in data["material_roles"]}}}


def snapshot(directory):
    return {path.relative_to(directory): path.read_bytes()
            for path in directory.rglob("*") if path.is_file()}


def test_signed_in_dashboard_is_local_and_read_only(desktop):
    api, root = desktop
    info = api.game_dev_bootstrap()
    assert info == {
        "ok": True, "godot_path": None, "studio_path": None, "studio_supported": sys.platform == "win32", "pending": None,
        "build_root": str(root / "games"), "busy": False, "revisions": [], "guidance": None,
    }
    assert not root.exists()


def test_guest_and_unverified_session_cannot_open_or_create_anything(desktop, monkeypatch):
    api, root = desktop
    for session in (None, {"access_token": "unverified"}):
        monkeypatch.setattr(api, "load_session", lambda: session)
        assert api.game_dev_bootstrap()["code"] == "account_required"
        assert api.game_dev_catalog()["code"] == "account_required"
        assert api.game_dev_generate({"request": "Test", "model": "fixture"})["code"] == "account_required"
        assert api.game_dev_select_godot()["code"] == "account_required"
    assert not api._window.dialogs and not root.exists()


def test_account_switch_does_not_expose_game_or_guest_history(desktop, monkeypatch):
    api, root = desktop
    revision = build_godot_parkour(EXAMPLE, root / "games")
    legacy = root.parents[1] / "games"
    guest_revision = build_godot_parkour(EXAMPLE, legacy)
    before = snapshot(legacy)
    assert len(api.game_dev_bootstrap()["revisions"]) == 1
    assert [item["revision_id"] for item in api.game_dev_catalog()["revisions"]] == [revision.name]
    monkeypatch.setattr(api, "load_session", lambda: {"access_token": "second"})
    monkeypatch.setattr(api, "_workspace_owner", lambda token: 23 if token == "second" else None)
    other = api.game_dev_bootstrap()
    assert other["revisions"] == []
    assert api.game_dev_catalog() == {"ok": True, "revisions": [], "workspaces": []}
    assert str(root).replace("account-17", "account-23") in other["build_root"]
    assert api.game_dev_open(revision.parent.name, revision.name)["code"] == "missing_revision"
    assert api.game_dev_export_roblox(guest_revision.parent.name, guest_revision.name)["code"] == "missing_revision"
    assert snapshot(legacy) == before


def test_signout_during_request_drops_its_result(desktop, monkeypatch):
    api, root = desktop
    signed_in = {"access_token": "fixture-account"}
    states = iter([signed_in, signed_in, None])
    monkeypatch.setattr(api, "load_session", lambda: next(states))
    result = api.game_dev_bootstrap()
    assert result["code"] == "account_required"
    assert "build_root" not in result and not root.exists()


@pytest.mark.parametrize("url", [
    "https://example.invalid/?desktop=1", "http://127.0.0.1:8124/?desktop=1",
    f"{ORIGIN}/other?desktop=1", f"{ORIGIN}/", f"{ORIGIN}/?desktop=1&desktop=0",
])
def test_untrusted_webview_cannot_open_native_picker(desktop, url):
    api, root = desktop
    api._window.url = url
    assert api.game_dev_select_godot()["code"] == "unavailable"
    assert api.game_dev_generate({"request": "new parkour", "model": "fixture"})["code"] == "unavailable"
    assert api.game_dev_export_roblox("skyline-parkour", "rev-0000000000000000")["code"] == "unavailable"
    assert not api._window.dialogs and not root.exists()


def test_webview2_message_guard_preserves_existing_methods():
    game_message = json.dumps(["game_dev_open", '["sample","rev-0123456789abcdef"]', "call"])
    old_message = json.dumps(["open_external_link", "[]", "call"])
    assert app.game_dev_message_allowed(game_message, PAGE, ORIGIN)
    assert not app.game_dev_message_allowed(game_message, "https://example.invalid/?desktop=1", ORIGIN)
    assert not app.game_dev_message_allowed(game_message, f"{ORIGIN}/?desktop=0", ORIGIN)
    assert not app.game_dev_message_allowed(json.dumps({"game_dev_open": []}), PAGE, ORIGIN)
    assert not app.game_dev_message_allowed(json.dumps(["game_dev_open"]), PAGE, ORIGIN)

    def unknown_source():
        raise OSError("no sender reported")

    assert not app.game_dev_message_allowed(game_message, unknown_source, ORIGIN)
    assert app.game_dev_message_allowed(old_message, unknown_source, ORIGIN)


def test_native_picker_and_model_create_immutable_revisions(desktop, tmp_path, monkeypatch):
    api, root = desktop
    background = tmp_path / "локальный фон.png"
    Image.new("RGB", (4, 4), (30, 43, 61)).save(background)
    api._window.selection = (str(background),)
    asset = api.game_dev_select_asset("background")["asset"]
    assert asset == {"token": asset["token"], "name": background.name}
    assert api._window.dialogs[-1] == (10, {"directory": str(Path.home()), "allow_multiple": False, "file_types": ("PNG background (*.png)",)})
    # The model sees the role, not the file path.
    second_design = design("Тропа II")
    second_design["platforms"][-1]["x"] += 8
    designs = iter([design("Тропа"), second_design])
    calls = []

    def translate(self, token, method, suffix, data=None):
        calls.append((method, suffix, data))
        return model_reply(data, next(designs))

    monkeypatch.setattr(app.DesktopAPI, "_game_design_request", translate)
    options = {"request": "Собери паркур.", "preset_id": 1}
    first = api.game_dev_generate({**options, "background": asset["token"]})
    assert first["ok"], first
    first = first["revision"]
    game_id = first["game_id"]
    old = Path(first["project_path"]).parent
    before = snapshot(old)
    background.unlink()
    second = api.game_dev_generate({
        **options, "request": "Сдвинь финишную площадку.",
        "game_id": game_id, "prior_revision": first["revision_id"],
    })
    assert second["ok"], second
    second = second["revision"]
    assert second["game_id"] == game_id and second["revision_id"] != first["revision_id"]
    assert second["title"] == "Тропа II" and second["playtest"] == "not_run"
    source = Path(second["project_path"]).parent / "source"
    assert source.is_relative_to(root / "games" / game_id)
    assert (source / "background.png").read_bytes() == before[Path("source/background.png")]
    assert snapshot(old) == before
    assert [(method, suffix) for method, suffix, _ in calls] == [("POST", ""), ("POST", "")]
    for _, _, payload in calls:
        assert str(background) not in json.dumps(payload, ensure_ascii=False)
    assert {item["revision_id"] for item in api.game_dev_history(game_id)["revisions"]} == {
        first["revision_id"], second["revision_id"],
    }
    reopened_app = app.DesktopAPI(desktop_origin=ORIGIN)
    reopened_app._window = NativeWindow()
    again = reopened_app.game_dev_bootstrap()
    assert again["pending"] is None
    assert len(again["revisions"]) == 2


def test_browser_supplied_paths_and_ambiguous_revision_fail_before_model(desktop, tmp_path, monkeypatch):
    api, root = desktop

    def unexpected_model(*_args, **_options):
        pytest.fail("Rejected native arguments must not reach the model")

    monkeypatch.setattr(app.DesktopAPI, "_game_design_request", unexpected_model)
    options = {"request": "Собери паркур.", "preset_id": 1}
    assert api.game_dev_generate({**options, "output_root": str(tmp_path)})["code"] == "invalid_input"
    assert api.game_dev_generate({**options, "background": str(tmp_path / "asset.png")})["code"] == "invalid_input"
    assert api.game_dev_generate({
        **options, "game_id": "sample", "prior_revision": "../../source/game-spec.json",
    })["code"] == "invalid_input"
    assert api.game_dev_select_asset("unknown")["code"] == "invalid_input"
    assert not api._window.dialogs and not root.exists()


def test_open_uses_only_selected_editor_and_an_owned_revision(desktop, tmp_path, monkeypatch):
    api, root = desktop
    revision = build_godot_parkour(EXAMPLE, root / "games")
    game_id = revision.parent.name
    assert api.game_dev_open(game_id, revision.name)["code"] == "no_godot"
    editor = tmp_path / "engine" / "Godot_v4.8-stable_win64.exe"
    editor.parent.mkdir()
    editor_fixture(editor)
    editor.chmod(0o700)
    script = editor.parent / "godot.cmd"
    script.write_bytes(b"fixture, not executed")
    api._window.selection = (str(script),)
    assert api.game_dev_select_godot()["code"] == "no_godot"
    api._window.selection = (str(editor),)
    picked = api.game_dev_select_godot()
    assert picked == {"ok": True, "godot_path": str(editor.resolve()), "cancelled": False}
    api._window.selection = None
    assert api.game_dev_select_godot()["cancelled"] is True

    launched = []

    def spy(command, **kwargs):
        launched.append((command, kwargs))

    monkeypatch.setattr(game_dev.subprocess, "Popen", spy)
    monkeypatch.setenv("OLLAMA_API_KEY", "not-for-child")
    monkeypatch.setenv("RELAY_SECRET", "not-for-child")
    assert api.game_dev_open(game_id, "rev-0000000000000000")["code"] == "missing_revision"
    assert not launched

    def missing_runtime(*_args, **_kwargs):
        raise PermissionError("fixture path must not enter the UI")

    before = (revision / "project.godot").read_bytes()
    with monkeypatch.context() as failing:
        failing.setattr(game_dev.subprocess, "Popen", missing_runtime)
        result = api.game_dev_open(game_id, revision.name)
        assert result == {
            "ok": False, "code": "editor_launch_failed", "error": "The editor process could not be started.",
        }
    assert (revision / "project.godot").read_bytes() == before
    assert api.game_dev_open(game_id, revision.name) == {"ok": True}
    command, kwargs = launched[0]
    assert command == [str(editor.resolve()), "--editor", "--path", str(revision)]
    assert kwargs["cwd"] == editor.parent.resolve() and kwargs["shell"] is False
    assert "OLLAMA_API_KEY" not in kwargs["env"] and "RELAY_SECRET" not in kwargs["env"]
    assert api.game_dev_history(game_id)["revisions"][0]["playtest"] == "not_run"


def test_game_dev_rejects_linked_workspace_and_revision(desktop, tmp_path):
    api, root = desktop
    external = tmp_path / "outside"
    external.mkdir()
    root.mkdir(parents=True)
    try:
        (root / "games").symlink_to(external, target_is_directory=True)
    except OSError:
        pytest.skip("This OS profile cannot create symlinks.")
    assert api.game_dev_bootstrap()["code"] == "io_error"
    assert not list(external.iterdir())
    (root / "games").unlink()
    # Build outside directly. Windows can temporarily lock a freshly generated tree.
    moved = build_godot_parkour(EXAMPLE, external)
    good = root / "games" / moved.parent.name / moved.name
    good.parent.mkdir(parents=True)
    good.symlink_to(moved, target_is_directory=True)
    assert api.game_dev_open(good.parent.name, good.name)["code"] == "missing_revision"
    assert api.game_dev_export_roblox(good.parent.name, good.name)["code"] == "missing_revision"
    assert api.game_dev_history(good.parent.name)["revisions"] == []


def test_export_roblox_uses_selected_saved_spec_and_never_opens_editor(desktop, tmp_path, monkeypatch):
    api, root = desktop
    old = build_godot_parkour(EXAMPLE, root / "games")
    edited = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    edited["title"] = "Second revision"
    spec = tmp_path / "second.json"
    spec.write_text(json.dumps(edited), encoding="utf-8")
    new = build_godot_parkour(spec, root / "games")
    before = snapshot(root / "games")

    def forbidden(*_args, **_kwargs):
        pytest.fail("The local Roblox export must not launch software or use the network")

    monkeypatch.setattr(game_dev.subprocess, "Popen", forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)
    game_id = old.parent.name
    assert api.game_dev_export_roblox(game_id, "../../source/game-spec.json")["code"] == "invalid_input"
    assert api.game_dev_export_roblox(game_id, "rev-0000000000000000")["code"] == "missing_revision"
    assert not (root / "exports").exists()
    result = api.game_dev_export_roblox(game_id, old.name)
    repeat = api.game_dev_export_roblox(game_id, old.name)
    assert result["ok"] and repeat["ok"] and result["place_path"] != repeat["place_path"]
    for reply in (result, repeat):
        place = Path(reply["place_path"])
        assert place.is_relative_to(root / "exports" / "roblox" / game_id)
        assert place.name == "parkour.rbxlx" and "<roblox version=" in place.read_text(encoding="utf-8")
        saved = json.loads((place.parent / "source" / "game-spec.json").read_text(encoding="utf-8"))
        assert saved["title"] != edited["title"]
    assert snapshot(root / "games") == before
    assert {row["revision_id"] for row in api.game_dev_history(game_id)["revisions"]} == {old.name, new.name}


def test_export_roblox_rejects_linked_output_directory(desktop, tmp_path):
    api, root = desktop
    revision = build_godot_parkour(EXAMPLE, root / "games")
    external = tmp_path / "external"
    external.mkdir()
    try:
        (root / "exports").symlink_to(external, target_is_directory=True)
    except OSError:
        pytest.skip("This OS profile cannot create symlinks.")
    assert api.game_dev_export_roblox(revision.parent.name, revision.name)["code"] == "io_error"
    assert not list(external.iterdir())


def test_busy_native_generation_keeps_ui_responsive_and_guards_window_close(desktop, tmp_path, monkeypatch):
    api, root = desktop
    entered, finish = threading.Event(), threading.Event()

    def build(self, token, method, suffix, data):
        entered.set()
        if not finish.wait(10):
            raise OSError("test generation did not resume")
        return model_reply(data, design("Still building"))

    monkeypatch.setattr(app.DesktopAPI, "_game_design_request", build)
    options = {"request": "Still building", "preset_id": 1, "game_id": "new-game"}
    reply = []
    worker = threading.Thread(target=lambda: reply.append(api.game_dev_generate(options)))
    worker.start()
    try:
        assert entered.wait(5)
        assert api.game_dev_bootstrap()["busy"] is True
        assert api.game_dev_generate(options)["code"] == "busy"
        assert api._guard_close(ORIGIN) is False
        assert api._window.show_close_guard.wait(2)
        assert (root / "pending-design" / "request.json").exists()
    finally:
        finish.set()
        worker.join(timeout=10)
    assert len(reply) == 1 and reply[0]["ok"], reply
    assert api.game_dev_bootstrap()["busy"] is False

@pytest.mark.parametrize("engine", ["godot4", "roblox-studio"])
def test_reopen_after_lost_reply_and_local_save_interruption(desktop, tmp_path, monkeypatch, engine):
    api, root = desktop
    chosen = tmp_path / "asset.png"
    Image.new("RGB", (4, 4), (12, 34, 56)).save(chosen)
    api._window.selection = (str(chosen),)
    asset = api.game_dev_select_asset("background")["asset"]
    posts = []
    gets = []

    def transport(self, token, method, suffix, data=None):
        if method == "POST":
            posts.append(data)
            raise game_dev.GameDevBridgeError("connection", "Response disappeared")
        gets.append(suffix)
        return model_reply(posts[0], design("Recovered game"))

    monkeypatch.setattr(app.DesktopAPI, "_game_design_request", transport)
    assert api.game_dev_generate({"request": "Preserve my work", "preset_id": 4, "engine": engine,
                                  "background": asset["token"]})["code"] == "connection"
    chosen.unlink()
    reopened = app.DesktopAPI(desktop_origin=ORIGIN)
    reopened._window = NativeWindow()
    pending = reopened.game_dev_bootstrap()["pending"]
    assert pending["request"] == "Preserve my work"
    renderer = "_build_roblox_spec" if engine == "roblox-studio" else "_build_validated_spec"
    orig = getattr(game_dev, renderer)

    def stop_after_write(*args, **kwargs):
        orig(*args, **kwargs)
        raise OSError("Application closed after build commit")

    monkeypatch.setattr(game_dev, renderer, stop_after_write)
    assert reopened.game_dev_resume_design()["code"] == "io_error"
    assert (root / "pending-design" / "design.json").is_file()
    monkeypatch.setattr(game_dev, renderer, orig)
    done = reopened.game_dev_resume_design()
    assert done["ok"] and done["state"] == "ready" and done["known_tokens"] == 99
    assert len(posts) == len(gets) == 1
    assert len(reopened.game_dev_bootstrap()["revisions"]) == 1
    assert reopened.game_dev_bootstrap()["pending"] is None
    assert Path(done["revision"]["project_path"]).with_name("source").joinpath("background.png").is_file()


def test_not_received_job_requires_explicit_same_id_retry(desktop, monkeypatch):
    api, _ = desktop
    posts = []

    def transport(self, token, method, suffix, data=None):
        if method == "GET":
            return None
        posts.append(data)
        if len(posts) == 1:
            raise game_dev.GameDevBridgeError("connection", "No response")
        return model_reply(data, design("After reconnection"))

    monkeypatch.setattr(app.DesktopAPI, "_game_design_request", transport)
    assert api.game_dev_generate({"request": "Keep this", "preset_id": 3})["code"] == "connection"
    assert api.game_dev_resume_design()["state"] == "not_found"
    assert len(posts) == 1
    assert api.game_dev_resume_design(True)["state"] == "ready"
    assert posts[0] == posts[1]


def test_uncertain_game_attempt_is_not_resent_and_closing_keeps_materials(desktop, tmp_path, monkeypatch):
    api, root = desktop
    chosen = tmp_path / "asset.png"
    Image.new("RGB", (4, 4), (12, 34, 56)).save(chosen)
    api._window.selection = (str(chosen),)
    asset = api.game_dev_select_asset("background")["asset"]
    posts = []

    def transport(self, token, method, suffix, data=None):
        if method == "POST":
            posts.append(data)
        return model_reply(posts[0], design("Recovered game"), state="outcome_unknown")

    monkeypatch.setattr(app.DesktopAPI, "_game_design_request", transport)
    assert api.game_dev_generate({"request": "Keep this", "preset_id": 3,
                                  "background": asset["token"]})["state"] == "outcome_unknown"
    assert api.game_dev_resume_design(True)["state"] == "outcome_unknown"
    assert len(posts) == 1
    assert api.game_dev_dismiss_design() == {"ok": True, "guidance": None}
    assert api.game_dev_bootstrap()["pending"] is None
    [archived] = list(root.glob(".closed-design-*"))
    assert (archived / "background.png").read_bytes() == chosen.read_bytes()

@pytest.mark.parametrize("engine", ["godot4", "roblox-studio"])
def test_live_game_guidance_roundtrip_with_lost_followup_response(desktop, monkeypatch, engine):
    api, root = desktop
    posts = []
    first_ready = False
    followup_ready = False

    def transport(self, token, method, suffix, data=None):
        if method == "POST":
            posts.append(data)
            if len(posts) == 1:
                return model_reply(data, design("Base"), state="running")
            raise game_dev.GameDevBridgeError("connection", "Lost follow-up receipt")
        if suffix == posts[0]["request_id"]:
            return model_reply(posts[0], design("Base"), state="ready" if first_ready else "running")
        assert suffix == posts[1]["request_id"]
        return model_reply(posts[1], design("Refined"), state="ready" if followup_ready else "running")

    monkeypatch.setattr(app.DesktopAPI, "_game_design_request", transport)
    original = api.game_dev_generate({"request": "Create a course", "preset_id": 1, "engine": engine})
    source = original["request_id"]
    assert original["state"] == "running"
    assert api.game_dev_save_guidance("wrong-attempt", "Make jumps shorter")["code"] == "guidance_stale"
    assert api.game_dev_save_guidance(source, "Make jumps shorter")["guidance"]["state"] == "saved"
    assert len(posts) == 1
    assert api.game_dev_apply_guidance(source)["code"] == "pending"

    restarted = app.DesktopAPI(desktop_origin=ORIGIN)
    restarted._window = NativeWindow()
    assert restarted.game_dev_bootstrap()["guidance"]["text"] == "Make jumps shorter"
    first_ready = True
    result = restarted.game_dev_resume_design()
    assert result["guidance"]["state"] == "ready"
    revision = result["revision"]
    base = Path(revision["project_path"]).parent
    original_files = snapshot(base)
    assert restarted.game_dev_apply_guidance(source)["code"] == "connection"
    assert len(posts) == 2 and posts[0]["request_id"] != posts[1]["request_id"]
    assert posts[1]["prior_design"]["title"] == "Base"
    assert posts[1]["request"] == "Make jumps shorter"
    assert posts[0]["game_id"] == posts[1]["game_id"]
    assert posts[1].get("engine", "godot4") == engine
    assert restarted.game_dev_apply_guidance(source)["code"] == "pending"
    assert restarted.game_dev_bootstrap()["guidance"]["state"] == "submitted"
    followup_ready = True
    checked = restarted.game_dev_resume_design()
    assert checked["state"] == "ready"
    assert checked["guidance"]["state"] == "applied"
    assert checked["revision"]["title"] == "Refined"
    assert snapshot(base) == original_files
    assert len(restarted.game_dev_history(revision["game_id"])["revisions"]) == 2
    assert restarted.game_dev_apply_guidance(source)["code"] == "guidance_stale"
    assert len(posts) == 2

def test_native_roblox_build_and_revision_are_not_godot_exports(desktop, tmp_path, monkeypatch):
    api, root = desktop
    chosen = tmp_path / "source.png"
    Image.new("RGB", (4, 4), (29, 42, 43)).save(chosen)
    api._window.selection = (str(chosen),)
    asset = api.game_dev_select_asset("background")["asset"]
    posts = []
    gets = []

    def translate(self, token, method, suffix, data=None):
        if method == "POST":
            posts.append(data)
            if len(posts) == 1:
                return model_reply(data, design("First Roblox course"))
            raise game_dev.GameDevBridgeError("connection", "Lost the response to the revision")
        gets.append(suffix)
        return model_reply(posts[-1], design("Revised Roblox course"))

    monkeypatch.setattr(app.DesktopAPI, "_game_design_request", translate)
    first = api.game_dev_generate({"request": "Create a Roblox course", "preset_id": 7,
                                   "engine": "roblox-studio", "background": asset["token"]})["revision"]
    path = Path(first["project_path"])
    assert path.suffix == ".rbxlx" and path.is_relative_to(root / "games")
    base_files = snapshot(path.parent)
    assert not list((root / "games").rglob("project.godot"))
    assert ET.parse(path).find(".//Item[@class='StringValue']/Properties/string[@name='Value']").text == "First Roblox course"
    assert (path.parent / "source" / "background.png").read_bytes() == chosen.read_bytes()
    options = {"request": "Change the parkour title", "preset_id": 7,
               "game_id": first["game_id"], "prior_revision": first["revision_id"]}
    assert api.game_dev_generate({**options, "engine": "godot4"})["code"] == "invalid_input"
    assert api.game_dev_generate(options)["code"] == "connection"
    assert api.game_dev_bootstrap()["pending"]["engine"] == "roblox-studio"
    restarted = app.DesktopAPI(desktop_origin=ORIGIN)
    restarted._window = NativeWindow()
    ready = restarted.game_dev_resume_design()
    second = ready["revision"]
    assert second["engine"] == first["engine"] == "roblox-studio"
    assert len(posts) == 2 and len(gets) == 1 and posts[1]["engine"] == "roblox-studio"
    assert posts[1]["prior_design"]["title"] == "First Roblox course"
    assert snapshot(path.parent) == base_files
    assert {row["revision_id"] for row in restarted.game_dev_history(first["game_id"])["revisions"]} == {
        first["revision_id"], second["revision_id"],
    }
    assert restarted.game_dev_open(first["game_id"], second["revision_id"])["code"] == "invalid_input"
    assert restarted.game_dev_export_roblox(first["game_id"], second["revision_id"])["code"] == "invalid_input"

def test_missing_local_job_is_not_presented_as_resendable(desktop, monkeypatch):
    api, _ = desktop

    def unexpected(*_args, **_kwargs):
        pytest.fail("No local attempt exists to send or look up.")

    monkeypatch.setattr(app.DesktopAPI, "_game_design_request", unexpected)
    assert api.game_dev_resume_design() == {"ok": True, "state": "no_job", "guidance": None, "revisions": [], "workspaces": []}
    assert api.game_dev_resume_design(True)["state"] == "no_job"


def test_model_address_probe_uses_only_validated_preset_id_and_no_workspace(desktop, monkeypatch):
    api, root = desktop
    calls = []

    def fixture(self, token, method, suffix, data=None):
        calls.append((token, method, suffix, data))
        return {"state": "responded", "http_status": 405}

    monkeypatch.setattr(app.DesktopAPI, "_game_design_request", fixture)
    assert api.game_dev_check_model("https://example.test/")["code"] == "invalid_input"
    assert api.game_dev_check_model(True)["code"] == "invalid_input"
    assert api.game_dev_check_model(7) == {"ok": True, "state": "responded", "http_status": 405}
    assert calls == [("fixture-account", "GET", "models/7/connection", None)]
    assert not root.exists()
    api._window.url = "https://example.invalid/?desktop=1"
    assert api.game_dev_check_model(7)["code"] == "unavailable"
    assert len(calls) == 1


def test_windows_defaults_read_only_and_ignore_unrelated_installers(desktop, tmp_path, monkeypatch):
    api, root = desktop
    monkeypatch.setattr(game_dev, "_windows_desktop", lambda: True)
    monkeypatch.setattr(game_dev, "_discover_godot", _REAL_GODOT_SCAN)
    monkeypatch.setattr(game_dev, "_discover_studio", _REAL_STUDIO_SCAN)
    local = tmp_path / "Local test"
    programs = tmp_path / "Program Files"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("ProgramFiles", str(programs))
    monkeypatch.delenv("ProgramFiles(x86)", raising=False)
    monkeypatch.setenv("PATH", "")
    godot = programs / "Godot" / "Godot_v4.8-stable_win64.exe"
    older = local / "Roblox" / "Versions" / "version-11111111" / "RobloxStudioBeta.exe"
    studio = local / "Roblox" / "Versions" / "version-22222222" / "RobloxStudioBeta.exe"
    player = local / "Roblox" / "Versions" / "version-33333333" / "RobloxPlayerBeta.exe"
    launcher = local / "Roblox" / "Versions" / "version-44444444" / "RobloxStudioLauncherBeta.exe"
    for item in (godot, older, studio, player, launcher):
        item.parent.mkdir(parents=True, exist_ok=True)
        editor_fixture(item)
    import os
    os.utime(older.parent, ns=(1_000_000_000, 1_000_000_000))
    os.utime(studio.parent, ns=(2_000_000_000, 2_000_000_000))

    def forbidden(*_args, **_kwargs):
        pytest.fail("Detection must not start an executable.")

    monkeypatch.setattr(game_dev.subprocess, "Popen", forbidden)
    settings = api.game_dev_bootstrap()
    assert settings["godot_path"] == str(godot)
    assert settings["studio_path"] == str(studio)
    assert not root.exists()
    assert not api._window.dialogs


def test_studio_picker_launch_and_folder_reveal_are_scoped(desktop, tmp_path, monkeypatch):
    from uuid import uuid4

    api, root = desktop
    monkeypatch.setattr(game_dev, "_windows_desktop", lambda: True)
    editor = tmp_path / "Relocated Studio" / "RobloxStudioBeta.exe"
    editor.parent.mkdir()
    editor_fixture(editor)
    wrong = editor.with_name("RobloxStudioLauncherBeta.exe")
    editor_fixture(wrong)
    api._window.selection = (str(wrong),)
    assert api.game_dev_select_studio()["code"] == "no_studio"
    api._window.selection = (str(editor),)
    assert api.game_dev_select_studio() == {"ok": True, "studio_path": str(editor), "cancelled": False}

    godot = build_godot_parkour(EXAMPLE, root / "games")
    spec = game_dev.load_spec(EXAMPLE)
    studio = game_dev._build_roblox_spec(spec, {}, root / "games", request_id=uuid4())
    game_id = studio.parent.name
    reopened = app.DesktopAPI(desktop_origin=ORIGIN)
    reopened._window = NativeWindow()
    assert reopened.game_dev_bootstrap()["studio_path"] == str(editor)

    commands, folders = [], []
    monkeypatch.setattr(game_dev.subprocess, "Popen", lambda command, **options: commands.append((command, options)))
    monkeypatch.setattr(game_dev.os, "startfile", folders.append, raising=False)
    monkeypatch.setenv("RELAY_SECRET", "not-for-studio")
    assert reopened.game_dev_open_studio(game_id, godot.name)["code"] == "invalid_input"
    assert reopened.game_dev_open_studio(game_id, "rev-0000000000000000")["code"] == "missing_revision"
    assert not commands
    assert reopened.game_dev_open_studio(game_id, studio.name) == {"ok": True}
    [(command, options)] = commands
    assert command == [str(editor), "--task", "EditFile", "--localPlaceFile", str(studio / "parkour.rbxlx")]
    assert not options["shell"] and "RELAY_SECRET" not in options["env"]
    assert reopened.game_dev_reveal(game_id, studio.name) == {"ok": True}
    assert folders == [str(studio)]
    assert {row["playtest"] for row in reopened.game_dev_history(game_id)["revisions"]} == {"not_run"}
    editor.unlink()
    monkeypatch.setattr(game_dev, "_discover_studio", lambda: None)
    assert reopened.game_dev_open_studio(game_id, studio.name)["code"] == "no_studio"
    assert (studio / "parkour.rbxlx").is_file()
    reopened._window.url = "https://untrusted.invalid/?desktop=1"
    assert reopened.game_dev_open_studio(game_id, studio.name)["code"] == "unavailable"
    assert len(commands) == 1


def test_catalog_reflects_saved_revisions_and_removed_records_without_generating(desktop, monkeypatch):
    api, root = desktop

    def unexpected(*_):
        raise AssertionError("The catalogue must not request a model or dispatch a job")

    monkeypatch.setattr(api, "_game_design_request", unexpected)
    revision = build_godot_parkour(EXAMPLE, root / "games")
    before = snapshot(root)
    assert [item["revision_id"] for item in api.game_dev_catalog()["revisions"]] == [revision.name]
    assert snapshot(root) == before
    # Simulate another tool removing the managed revision without touching user data.
    revision.rename(root / "removed-from-catalog")
    assert api.game_dev_catalog() == {"ok": True, "revisions": [], "workspaces": []}


def build_catalog_fixture(root, spec):
    example = root.parent / "catalog-fixture.json"
    example.parent.mkdir(parents=True, exist_ok=True)
    example.write_text(json.dumps(spec), encoding="utf-8")
    return build_godot_parkour(example, root / "games")


def test_catalog_keeps_quiet_games_when_another_game_has_many_revisions(desktop, monkeypatch):
    api, root = desktop
    monkeypatch.setattr(game_dev, "_MAX_RECENT", 3)
    monkeypatch.setattr(game_dev, "_MAX_SCAN", 8)
    base = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    quiet = build_catalog_fixture(root, {**base, "game_id": "quiet-game", "title": "Quiet game"})
    hot = [build_catalog_fixture(root, {**base, "game_id": "busy-game", "title": f"Busy build {n}"})
           for n in range(7)]
    # Several builds can share a single clock tick on Windows runners.
    for index, revision in enumerate([quiet, *hot]):
        timestamp = 1_700_000_000 + index * 2
        os.utime(revision / "loomis-build.json", (timestamp, timestamp))
    before = snapshot(root)
    assert len(api.game_dev_bootstrap()["revisions"]) == 3
    assert {item["game_id"] for item in api.game_dev_bootstrap()["revisions"]} == {"busy-game"}

    library = api.game_dev_catalog()
    expected = {"quiet-game": quiet.name, "busy-game": hot[-1].name}
    assert {item["game_id"]: item["revision_id"] for item in library["revisions"]} == expected
    assert api.game_dev_bootstrap(True)["revisions"] == library["revisions"]
    history = api.game_dev_history("busy-game")
    assert {item["revision_id"] for item in history["revisions"]} == {item.name for item in hot[-3:]}
    assert snapshot(root) == before

    # A bad newest record must not suppress the rest of that game.
    (hot[-1] / "loomis-build.json").write_text("{}", encoding="utf-8")
    refreshed = api.game_dev_catalog()
    assert {item["game_id"]: item["revision_id"] for item in refreshed["revisions"]} == {
        **expected, "busy-game": hot[-2].name,
    }


def test_catalog_bounds_each_series_without_crowding_out_the_rest(desktop, monkeypatch):
    api, root = desktop
    monkeypatch.setattr(game_dev, "_MAX_CATALOG_REVISION_ENTRIES", 4)
    base = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    for number in range(5):
        build_catalog_fixture(root, {**base, "game_id": "busy-game", "title": f"Busy build {number}"})
    quiet = build_catalog_fixture(root, {**base, "game_id": "quiet-game"})
    result = api.game_dev_catalog()
    assert result["truncated"] is True
    assert {item["game_id"] for item in result["revisions"]} == {"busy-game", "quiet-game"}
    assert next(item["revision_id"] for item in result["revisions"] if item["game_id"] == "quiet-game") == quiet.name
    assert api.game_dev_bootstrap(True)["truncated"] is True


def test_packaged_qa_editor_picker_supplies_home_without_legacy_env(desktop, tmp_path, monkeypatch):
    api, _ = desktop
    monkeypatch.delenv("HOMEPATH", raising=False)
    monkeypatch.setattr(game_dev, "_windows_desktop", lambda: True)
    godot = tmp_path / "Godot_v4.8-stable_win64.exe"
    studio = tmp_path / "RobloxStudioBeta.exe"
    editor_fixture(godot)
    editor_fixture(studio)

    def legacy_winforms_contract(kind, directory="", **_options):
        assert kind == 10
        if not directory:
            # pywebview 6.2.1 / WinForms, before its internal try block.
            directory = app.os.environ["HOMEPATH"]
        assert Path(directory) == Path.home() and Path(directory).is_absolute()
        return (str(api._window.selection),)

    monkeypatch.setattr(api._window, "create_file_dialog", legacy_winforms_contract)
    api._window.selection = godot
    assert api.game_dev_select_godot()["godot_path"] == str(godot)
    api._window.selection = studio
    assert api.game_dev_select_studio()["studio_path"] == str(studio)


def test_native_picker_and_editor_preference_save_have_distinct_errors(desktop, tmp_path, monkeypatch):
    api, _ = desktop

    def broken_picker(*_args, **_kwargs):
        raise KeyError("HOMEPATH")

    with monkeypatch.context() as broken:
        broken.setattr(api._window, "create_file_dialog", broken_picker)
        reply = api.game_dev_select_godot()
        assert reply["code"] == "file_picker_failed"
        assert "HOMEPATH" not in reply["error"]

    editor = tmp_path / "Godot_v4.8-stable_win64.exe"
    editor_fixture(editor)
    editor.chmod(0o700)
    api._window.selection = (str(editor),)

    def rejected_save(*_args, **_kwargs):
        raise PermissionError("test storage read-only")

    monkeypatch.setattr(game_dev.DesktopGameDev, "_save_settings", rejected_save)
    reply = api.game_dev_select_godot()
    assert reply["code"] == "editor_settings_failed"
    assert "test storage" not in reply["error"]


def test_game_team_persists_in_saved_request_and_revision(desktop, monkeypatch):
    api, root = desktop
    posts = []

    def transport(_self, _token, method, _suffix, data=None):
        if method == "POST":
            posts.append(data)
            return model_reply(data, design("Team game"), state="running")
        ready = model_reply(posts[0], design("Team game"))
        return {**ready, "team_size": 3, "team_completed": 3}

    monkeypatch.setattr(app.DesktopAPI, "_game_design_request", transport)
    brief = {"request": "Make a game", "preset_id": 1, "reviewer_ids": [2, 3]}
    for invalid in ([1], [2, 2], [2, 3, 4], [True]):
        assert api.game_dev_generate({**brief, "reviewer_ids": invalid})["code"] == "invalid_input"
    assert not root.exists() and not posts
    status = api.game_dev_generate(brief)
    assert status["state"] == "running"
    assert posts[0]["reviewer_ids"] == [2, 3]
    reopened = app.DesktopAPI(desktop_origin=ORIGIN)
    reopened._window = NativeWindow()
    pending = reopened.game_dev_bootstrap()["pending"]
    assert pending["reviewer_ids"] == [2, 3]
    assert reopened.game_dev_save_guidance(pending["request_id"], "Make it brighter")["ok"]
    out = reopened.game_dev_resume_design()
    assert out["team_completed"] == 3 and out["team_size"] == 3
    assert out["revision"]["team"] == {"preset_id": 1, "reviewer_ids": [2, 3]}
    assert reopened.game_dev_history(out["revision"]["game_id"])["revisions"][0] == out["revision"]
    assert len(posts) == 1
    assert reopened.game_dev_apply_guidance(pending["request_id"])["ok"]
    assert posts[1]["reviewer_ids"] == [2, 3]


@pytest.fixture
def ready_editors(monkeypatch, tmp_path):
    fixture = tmp_path / "DetectedEditor.exe"
    fixture.touch()
    monkeypatch.setattr(game_dev.DesktopGameDev, "_installed_editor", lambda self, engine: fixture)
    monkeypatch.setattr(game_dev, "_editor_binary", lambda path: bool(path and path.is_file()))
    return fixture


def test_workspace_is_saved_before_any_build_and_accepts_general_material_tree(desktop, tmp_path, monkeypatch, ready_editors):
    api, account = desktop
    created = api.game_dev_create_workspace("Лунная станция", "godot4", [])
    assert created["ok"]
    item = created["workspace"]
    game = item["game_id"]
    assert item["title"] == "Лунная станция"
    assert api.game_dev_catalog()["revisions"] == []
    assert api.game_dev_catalog()["workspaces"][0]["game_id"] == game
    assert api.game_dev_save_workspace(game, "Собери игру", [1, 2, 3])["ok"]
    assert api.game_dev_save_workspace(game, "Собери игру", [1, 2, 2])["code"] == "invalid_input"
    assert api.game_dev_material(game, [], "folder", "assets")["ok"]
    assert api.game_dev_material(game, ["assets"], "folder", "sounds")["ok"]
    assert api.game_dev_material(game, [], "folder", "ASSETS")["code"] == "material_duplicate"
    assert api.game_dev_material(game, [".."], "folder", "escape")["code"] == "material_name"
    assert api.game_dev_material(game, [], "folder", "CON.txt")["code"] == "material_name"
    assert api.game_dev_material(game, [], "remove", "assets")["code"] == "material_not_empty"
    source = tmp_path / "theme.ogg"
    source.write_bytes(b"independent material")
    api._window.selection = [str(source)]
    assert api.game_dev_material(game, ["assets", "sounds"], "import")["ok"]
    source.unlink()
    assert (account / "workspaces" / "Лунная станция" / "materials/assets/sounds/theme.ogg").read_bytes() == b"independent material"

    another = app.DesktopAPI(desktop_origin=ORIGIN)
    another._window = NativeWindow()
    opened = another.game_dev_workspace(game)
    assert opened["folder_path"] == str(account / "workspaces" / "Лунная станция")
    assert opened["workspace"]["brief"] == "Собери игру"
    assert opened["workspace"]["model_ids"] == [1, 2, 3]
    assert opened["materials"][-1]["path"] == ["assets", "sounds", "theme.ogg"]
    monkeypatch.setattr(another, "_workspace_owner", lambda token: 18)
    assert not another.game_dev_workspace(game)["ok"]


def approved_build_options(api, game, brief, **extra):
    """These generation doubles stand in for the backend's plan validation."""
    assert api.game_dev_save_workspace(game, brief, [17])["ok"]
    ref = {"request_id": "f68efcec-2981-4285-ab39-cc82bdff25e6", "digest": "a" * 64}
    # Simulate the already completed approval, including its local preflight.
    api._game_dev_accounts[17]._plan_reply({"plan": {
        **ref, "state": "approved", "engine": "godot4", "text": "REQUIRED_TOOLS: none"}})
    return {"game_id": game, "request": brief, "preset_id": 17, "approved_plan": ref, **extra}


def test_first_build_of_existing_workspace_preserves_identity_and_ignores_local_assets(desktop, monkeypatch, ready_editors):
    api, _ = desktop
    game = api.game_dev_create_workspace("Игра", "godot4", [17])["workspace"]["game_id"]

    def transport(token, method, suffix, data=None):
        assert method == "POST"
        assert data["game_id"] == game
        assert data["material_roles"] == []
        return model_reply(data, design("Модель дала другое название"))

    monkeypatch.setattr(api, "_game_design_request", transport)
    assert api.game_dev_generate(approved_build_options(api, game, "Первая сборка"))["state"] == "ready"
    catalog = api.game_dev_catalog()
    assert catalog["workspaces"][0]["title"] == "Игра"
    assert catalog["revisions"][0]["game_id"] == game
    assert api.game_dev_generate(approved_build_options(api, game, "Прежняя сборка"))["code"] == "invalid_input"


def test_material_folder_cannot_reference_external_files(desktop, tmp_path, ready_editors):
    api, account = desktop
    game = api.game_dev_create_workspace("Ссылки", "godot4", [])["workspace"]["game_id"]
    assert api.game_dev_material(game, [], "folder", "safe")["ok"]
    outside = tmp_path / "outside"
    outside.mkdir()
    path = account / "workspaces" / "Ссылки" / "materials" / "link"
    try:
        path.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("This system does not allow symlinks")
    assert api.game_dev_material(game, ["link"], "folder", "escape")["code"] == "io_error"
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("engine", ("unity", "unreal"))
def test_native_engine_requires_an_approved_plan_before_dispatch(desktop, monkeypatch, engine, ready_editors):
    api, account = desktop
    created = api.game_dev_create_workspace("Сценарий", engine, [1])
    game = created["workspace"]["game_id"]
    assert api.game_dev_save_workspace(game, "Идея любой игры", [1])["ok"]
    monkeypatch.setattr(api, "_game_design_request", lambda *_: pytest.fail("No dispatch before plan approval"))
    assert api.game_dev_generate({"game_id": game, "request": "Идея", "preset_id": 1})["code"] == "plan_required"
    assert api.game_dev_generate({"game_id": game, "engine": engine, "request": "Идея", "preset_id": 1})["code"] == "plan_required"
    assert not (account / "pending-design").exists()
    assert api.game_dev_workspace(game)["workspace"]["brief"] == "Идея любой игры"
    assert api.game_dev_catalog()["workspaces"][0]["engine"] == engine


@pytest.mark.parametrize("engine, artifact", (
    ("godot4", "collection.tscn"), ("roblox-studio", "collection.rbxlx"),
    ("unity", "Assets/Scenes/Loomis.unity"), ("unreal", "LoomisGame.uproject"),
))
@pytest.mark.parametrize("dimension", [None, "2D", "3D"])
def test_native_collection_revises_exact_base_and_refuses_parkour_export(desktop, monkeypatch, engine, artifact, ready_editors, dimension):
    api, root = desktop
    assert api.game_dev_create_workspace("Bad", engine, [17], None, "4D")["code"] == "invalid_input"
    game = api.game_dev_create_workspace("Лунная станция", engine, [17], None, dimension)["workspace"]["game_id"]
    assert api.game_dev_catalog()["workspaces"][0].get("dimension") == dimension
    from worker.gamedev.collection import collection_spec
    grid = ["#" * 20, "#.P.C....E.........#", *["#" + "." * 18 + "#" for _ in range(9)], "#" * 20]
    seen = []

    def transport(token, method, suffix, data=None):
        assert method == "POST"
        seen.append(data)
        spec = collection_spec(game, {"title": data["request"], "grid": grid})
        return {"request_id": data["request_id"], "state": "ready", "known_tokens": 9,
                "design": spec.json_value(), "engine": engine}

    monkeypatch.setattr(api, "_game_design_request", transport)
    options = approved_build_options(api, game, "Первая версия", universal=True)
    first = api.game_dev_generate(options)
    record = first["revision"]
    assert record["kind"] == "collection"
    path = Path(record["project_path"])
    assert ((path if engine == "unity" else path.parent) / artifact).is_file()
    assert record["engine"] == engine and record["playtest"] == "not_run"
    if engine in ("unity", "unreal"):
        opened = []
        monkeypatch.setattr(game_dev, "_start_editor", lambda *args: opened.append(args))
        assert api.game_dev_open(game, record["revision_id"])["ok"]
        expected = ("-projectPath", str(path)) if engine == "unity" else (str(path),)
        assert opened == [(ready_editors, *expected)]
    assert api.game_dev_export_roblox(game, record["revision_id"])["code"] == "invalid_input"
    second = api.game_dev_generate(approved_build_options(api, game, "Вторая версия", universal=True, prior_revision=record["revision_id"]))
    assert second["revision"]["revision_id"] != record["revision_id"]
    assert all(request.get("dimension") == dimension for request in seen)
    assert api.game_dev_workspace(game)["workspace"].get("dimension") == dimension
    assert record.get("dimension") == second["revision"].get("dimension") == dimension
    assert seen[1]["source_kind"] == "collection"
    assert seen[1]["prior_design"] == {"title": "Первая версия", "grid": grid}
    assert [row["kind"] for row in api.game_dev_history(game)["revisions"]] == ["collection", "collection"]


def test_unsupported_idea_keeps_saved_work_and_does_not_leave_a_retry(desktop, monkeypatch, ready_editors):
    api, root = desktop
    game = api.game_dev_create_workspace("Гонки", "roblox-studio", [17])["workspace"]["game_id"]
    assert api.game_dev_save_workspace(game, "Гонки для двух игроков", [17])["ok"]
    seen = []

    def transport(token, method, suffix, data=None):
        seen.append(method)
        return {"request_id": data["request_id"], "state": "unsupported",
                "known_tokens": 10, "design": None, "engine": "roblox-studio"}

    monkeypatch.setattr(api, "_game_design_request", transport)
    options = approved_build_options(api, game, "Гонки для двух игроков", universal=True)
    assert api.game_dev_generate(options)["state"] == "unsupported"
    assert not (root / "pending-design").exists()
    assert api.game_dev_resume_design()["state"] == "no_job"
    assert seen == ["POST"]
    assert api.game_dev_workspace(game)["workspace"]["brief"] == options["request"]
    assert not api.game_dev_catalog()["revisions"]


def test_selected_location_keeps_builds_and_materials_together_and_delete_is_reversible(desktop, tmp_path, monkeypatch, ready_editors):
    api, account = desktop
    parent = tmp_path / "My games"
    parent.mkdir()
    api._window.selection = [str(parent)]
    monkeypatch.setattr(sys.modules["webview"].FileDialog, "FOLDER", 20, raising=False)

    assert api.game_dev_create_workspace("Game", "godot4", [17], str(parent))["code"] == "workspace_location"
    location = api.game_dev_choose_location()
    assert location["path"] == str(parent)
    created = api.game_dev_create_workspace("Game", "godot4", [17], location["key"])
    game = created["workspace"]["game_id"]
    assert api.game_dev_create_workspace("Other", "godot4", [], location["key"])["code"] == "workspace_location"
    assert api.game_dev_material(game, [], "folder", "media")["ok"]
    assert created["folder_path"] == str(parent / "Game")
    assert api.game_dev_workspace(game)["folder_path"] == str(parent / "Game")
    assert (parent / "Game" / "materials/media").is_dir()

    monkeypatch.setattr(api, "_game_design_request", lambda token, method, suffix, data=None: model_reply(data, design("Game")))
    first = api.game_dev_generate(approved_build_options(api, game, "First build"))
    assert first["state"] == "ready"
    assert Path(first["revision"]["project_path"]).is_relative_to(parent / "Game")
    assert api.game_dev_catalog()["revisions"][0]["game_id"] == game
    assert api.game_dev_history(game)["revisions"][0]["revision_id"] == first["revision"]["revision_id"]
    assert api.game_dev_workspace_action(game, "rename", "Exploration")["title"] == "Exploration"

    another = app.DesktopAPI(desktop_origin=ORIGIN)
    another._window = NativeWindow()
    assert another.game_dev_workspace(game)["workspace"]["title"] == "Exploration"
    assert another.game_dev_workspace_action(game, "delete")["ok"]
    assert not another.game_dev_catalog()["workspaces"]
    assert not another.game_dev_catalog()["revisions"]
    assert (parent / "Game" / "materials/media").is_dir()
    assert list(account.glob(".removed-" + game + "-*"))


def test_local_game_actions_do_not_follow_links_or_remove_pending_work(desktop, tmp_path, ready_editors):
    api, account = desktop
    game = api.game_dev_create_workspace("Draft", "unity", [])["workspace"]["game_id"]
    material = account / "games" / game
    (account / "pending-design").mkdir()
    assert api.game_dev_workspace_action(game, "delete")["code"] == "pending"
    assert material.exists()
    (account / "pending-design").rmdir()
    assert api.game_dev_workspace_action(game, "rename", "Bad\nname")["code"] == "workspace_name"
    assert api.game_dev_workspace_action(game, "rename", "Version 1")["ok"]
    assert api.game_dev_workspace(game)["workspace"]["title"] == "Version 1"
    assert api.game_dev_workspace_action(game, "delete")["ok"]
    removed, = account.glob(".removed-" + game + "-*")
    assert (removed / "loomis-location.json").is_file()
    assert (account / "workspaces" / "Draft" / "loomis-game.json").is_file()
    assert not api.game_dev_catalog()["workspaces"]


@pytest.mark.parametrize(("engine", "path"), [
    ("unity", "Unity/Hub/Editor/6000.0.40f1/Editor/Unity.exe"),
    ("unreal", "Epic Games/UE_5.6/Engine/Binaries/Win64/UnrealEditor.exe"),
])
def test_additional_editor_check_is_read_only_and_ignores_hub(desktop, tmp_path, monkeypatch, engine, path):
    api, account = desktop
    monkeypatch.setattr(game_dev, "_windows_desktop", lambda: True)
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    (tmp_path / "Unity Hub.exe").touch()
    assert not api.game_dev_editor_environment(engine)["found"]
    executable = tmp_path / path
    executable.parent.mkdir(parents=True)
    editor_fixture(executable)
    assert api.game_dev_editor_environment(engine)["found"]
    assert not account.exists()


@pytest.mark.parametrize(("engine", "name"), [("unity", "Unity.exe"), ("unreal", "UnrealEditor.exe")])
def test_moved_editor_requires_explicit_reselection(desktop, tmp_path, monkeypatch, engine, name):
    api, _ = desktop
    monkeypatch.setattr(game_dev, "_windows_desktop", lambda: True)
    selected = tmp_path / name
    other = tmp_path / "Other" / name
    other.parent.mkdir()
    for path in (selected, other):
        editor_fixture(path)
    monkeypatch.setattr(game_dev, "_discover_additional_editor", lambda _: other)
    assert api.game_dev_editor_environment(engine)["editor_path"] == str(other)
    api._window.selection = [str(selected)]
    assert api.game_dev_select_additional_editor(engine)["ok"]
    assert api.game_dev_editor_environment(engine)["editor_path"] == str(selected)
    selected.unlink()
    assert not api.game_dev_editor_environment(engine)["found"]
    api._window.selection = None
    assert api.game_dev_select_additional_editor(engine)["cancelled"]
    assert not api.game_dev_editor_environment(engine)["found"]
    api._window.selection = [str(other)]
    assert api.game_dev_select_additional_editor(engine)["ok"]
    assert api.game_dev_editor_environment(engine)["editor_path"] == str(other)


def test_nonstandard_editor_location_can_be_selected_without_enabling_build(desktop, tmp_path, monkeypatch):
    api, account = desktop
    monkeypatch.setattr(game_dev, "_windows_desktop", lambda: True)
    installer = tmp_path / "UnitySetup.exe"
    editor_fixture(installer)
    api._window.selection = [str(installer)]
    assert api.game_dev_select_additional_editor("unity")["code"] == "editor_path_invalid"
    editor = tmp_path / "Unity.exe"
    editor_fixture(editor)
    api._window.selection = [str(editor)]
    assert api.game_dev_select_additional_editor("unity")["ok"]
    assert api.game_dev_editor_environment("unity")["found"]
    assert json.loads((account / "settings.json").read_text())["unity_path"] == str(editor)
    game = api.game_dev_create_workspace("Only a draft", "unity", [17])["workspace"]["game_id"]
    assert api.game_dev_generate({"request": "Draft", "game_id": game, "preset_id": 17})["code"] == "plan_required"


def test_invalid_external_game_marker_does_not_read_external_files_or_break_catalogue(desktop, tmp_path, monkeypatch, ready_editors):
    api, account = desktop
    monkeypatch.setattr(sys.modules["webview"].FileDialog, "FOLDER", 20, raising=False)
    api._window.selection = [str(tmp_path)]
    key = api.game_dev_choose_location()["key"]
    game = api.game_dev_create_workspace("External", "godot4", [], key)["workspace"]["game_id"]
    local = api.game_dev_create_workspace("Local", "godot4", [])["workspace"]["game_id"]
    series = tmp_path / "External"
    (series / ".loomis-owner").write_text("wrong")
    assert api.game_dev_workspace(game)["code"] == "workspace_location"
    rows = {row["game_id"]: row for row in api.game_dev_catalog()["workspaces"]}
    assert rows[local]["title"] == "Local"
    assert rows[game]["location_missing"] is True
    (account / "games" / game / "loomis-location.json").write_text("{broken")
    assert api.game_dev_catalog()["ok"]


def test_autosave_patches_only_the_fields_that_changed(desktop, ready_editors):
    api, account = desktop
    game = api.game_dev_create_workspace("Draft", "godot4", [17, 18])["workspace"]["game_id"]
    assert api.game_dev_save_workspace(game, "Original brief", None)["ok"]
    assert api.game_dev_save_workspace(game, None, [19])["ok"]
    result = api.game_dev_workspace(game)["workspace"]
    assert result["brief"] == "Original brief"
    assert result["model_ids"] == [19]
    assert api.game_dev_save_workspace(game, "", None)["ok"]
    assert api.game_dev_workspace(game)["workspace"]["brief"] == ""
    assert api.game_dev_save_workspace(game, None, None)["code"] == "invalid_input"
    assert (account / "workspaces" / "Draft" / "loomis-game.json").is_file()


def test_idle_native_close_defers_to_the_draft_flush(desktop, monkeypatch):
    from io import BytesIO

    api, _ = desktop
    done = threading.Event()
    scripts = []
    def run_js(script):
        scripts.append(script)
        done.set()
    api._window.run_js = run_js
    monkeypatch.setattr(app, "build_opener", lambda *_: SimpleNamespace(
        open=lambda *_args, **_kwargs: BytesIO(b'{"active_work": false}')))
    assert api._guard_close(ORIGIN) is False
    assert done.wait(timeout=2)
    assert "closeLoomisAfterDrafts" in scripts[0]


@pytest.mark.parametrize("engine", ("godot4", "roblox-studio", "unity", "unreal"))
def test_game_creation_requires_fresh_matching_editor_without_creating_files(desktop, ready_editors, monkeypatch, engine):
    api, account = desktop
    monkeypatch.setattr(game_dev.DesktopGameDev, "_installed_editor",
                        lambda self, selected: ready_editors if selected == engine else None)
    ready_editors.unlink()
    assert not api.game_dev_editor_environment(engine)["found"]
    assert api.game_dev_create_workspace("Blocked", engine, [])["code"] == "editor_required"
    assert not account.exists()
    ready_editors.touch()
    assert api.game_dev_editor_environment(engine)["found"]
    for other in set(game_dev.ENGINES) - {engine}:
        assert api.game_dev_create_workspace("Wrong engine", other, [])["code"] == "editor_required"
    ready_editors.unlink()
    assert api.game_dev_create_workspace("Removed after check", engine, [])["code"] == "editor_required"
    assert not account.exists()
    ready_editors.touch()
    result = api.game_dev_create_workspace("Тест: мир", engine, [])
    assert result["ok"]
    folder = "UE-17d9382a" if engine == "unreal" else "Тест- мир"
    assert (account / "workspaces" / folder / "loomis-game.json").is_file()
    assert result["workspace"]["title"] == "Тест: мир"
    assert api.game_dev_create_workspace("Тест: мир", engine, [])["code"] == "workspace_exists"
    game = result["workspace"]["game_id"]
    ready_editors.unlink()
    assert api.game_dev_workspace(game)["workspace"]["title"] == "Тест: мир"
    assert api.game_dev_save_workspace(game, "Still editable", None)["ok"]


def test_native_game_notes_are_separate_and_survive_reopening(desktop, ready_editors):
    api, account = desktop
    first = api.game_dev_create_workspace("Лунная станция", "godot4", [])["workspace"]["game_id"]
    second = api.game_dev_create_workspace("COLLECT", "godot4", [])["workspace"]["game_id"]
    assert api.game_dev_save_workspace(first, "Main brief", [17])["ok"]
    note = api.game_dev_note(first, "add", None, "  Camera detail ")["notes"][0]
    assert note["text"] == "Camera detail"
    assert api.game_dev_note(second, "edit", note["id"], "Cross-game edit")["code"] == "invalid_input"
    assert api.game_dev_note(first, "edit", note["id"], "New camera detail")["notes"][0]["text"] == "New camera detail"
    reopened = app.DesktopAPI(desktop_origin=ORIGIN)
    reopened._window = NativeWindow()
    saved = reopened.game_dev_workspace(first)
    assert saved["workspace"]["brief"] == "Main brief"
    assert saved["notes"] == [{"id": note["id"], "text": "New camera detail"}]
    assert saved["materials"] == []
    assert reopened.game_dev_workspace(second)["notes"] == []
    assert reopened.game_dev_note(first, "remove", note["id"])["notes"] == []


def test_corrupt_editor_binary_does_not_unlock_creation(desktop, ready_editors, monkeypatch):
    api, account = desktop
    monkeypatch.setattr(game_dev, "_editor_binary", lambda path: False)
    assert not api.game_dev_editor_environment("godot4")["found"]
    assert api.game_dev_create_workspace("Test", "godot4", [])["code"] == "editor_required"
    assert not account.exists()


def test_local_restore_survives_reopen_keeps_files_and_uses_new_build(desktop, monkeypatch, ready_editors):
    api, account = desktop
    title = "Save history"
    created = api.game_dev_create_workspace(title, "godot4", [17])
    game = created["workspace"]["game_id"]
    assert api.game_dev_save_workspace(game, "Keep this brief", [17])["ok"]
    assert api.game_dev_note(game, "add", None, "Keep this note")["ok"]
    assert api.game_dev_history(game)["stats"] == {"builds": 0, "truncated": False}

    def generation(_token, _method, _suffix, data=None):
        return model_reply(data, design(title))

    monkeypatch.setattr(api, "_game_design_request", generation)
    first = api.game_dev_generate(approved_build_options(api, game, "Keep this brief"))["revision"]
    second = api.game_dev_generate(approved_build_options(api, game, "Keep this brief", prior_revision=first["revision_id"]))["revision"]
    folder = Path(created["folder_path"])
    before = snapshot(folder)
    checkout = api.game_dev_restore_save(game, first["revision_id"])
    assert checkout == {"ok": True, "revision": first, "active_revision_id": first["revision_id"]}
    assert snapshot(folder) == before
    assert (account / "games" / game / "loomis-active-save.json").is_file()

    reopened = app.DesktopAPI(desktop_origin=ORIGIN)
    reopened._window = NativeWindow()
    history = reopened.game_dev_history(game)
    assert history["active_revision_id"] == first["revision_id"]
    assert [item["revision_id"] for item in history["revisions"]] == [second["revision_id"], first["revision_id"]]
    assert history["stats"] == {"builds": 2, "truncated": False}
    assert reopened.game_dev_catalog()["revisions"][0] == first
    assert reopened.game_dev_workspace(game)["workspace"]["brief"] == "Keep this brief"
    assert not list(account.rglob(".git"))

    monkeypatch.setattr(reopened, "_game_design_request", generation)
    third = reopened.game_dev_generate(approved_build_options(reopened, game, "New build after restore", prior_revision=first["revision_id"]))["revision"]
    assert reopened.game_dev_history(game)["active_revision_id"] == third["revision_id"]
    assert reopened.game_dev_catalog()["revisions"][0] == third


def test_restore_never_crosses_account_or_link_and_pending_is_preserved(desktop, monkeypatch, tmp_path):
    api, root = desktop
    first = build_godot_parkour(EXAMPLE, root / "games")
    base = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    other = build_catalog_fixture(root, {**base, "game_id": "unrelated-game"})
    game = first.parent.name
    assert api.game_dev_restore_save(game, "../outside")["code"] == "invalid_input"
    assert api.game_dev_restore_save(game, other.name)["code"] == "missing_revision"

    marker = first.parent / "loomis-active-save.json"
    outside = tmp_path / "outside.json"
    outside.write_bytes(b"untouched")
    try:
        marker.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are unavailable")
    assert api.game_dev_restore_save(game, first.name)["code"] == "io_error"
    assert api.game_dev_history(game)["active_revision_id"] == first.name
    assert outside.read_bytes() == b"untouched"
    marker.unlink()

    monkeypatch.setattr(api, "_game_design_request", lambda *_args, **_kwargs: (_ for _ in ()).throw(
        game_dev.GameDevBridgeError("connection", "Simulated loss")))
    build = api.game_dev_generate({"game_id": game, "prior_revision": first.name,
                                  "request": "Pending build", "preset_id": 17})
    assert build["code"] == "connection"
    before = snapshot(root)
    assert api.game_dev_restore_save(game, first.name)["code"] == "pending"
    assert snapshot(root) == before

    monkeypatch.setattr(api, "load_session", lambda: {"access_token": "second"})
    monkeypatch.setattr(api, "_workspace_owner", lambda token: 23 if token == "second" else None)
    assert api.game_dev_restore_save(game, first.name)["code"] == "missing_revision"
    assert api.game_dev_history(game)["revisions"] == []


def test_native_materials_picker_imports_multiple_files_and_cancels(desktop, ready_editors, tmp_path):
    api, _ = desktop
    created = api.game_dev_create_workspace("Media", "godot4", [])
    game = created["workspace"]["game_id"]
    root = Path(created["folder_path"]) / "materials"
    files = [tmp_path / "sound.ogg", tmp_path / "map.png"]
    for file in files:
        file.write_text(file.name, encoding="utf-8")
    api._window.selection = tuple(map(str, files))
    result = api.game_dev_material(game, [], "import")
    assert result["ok"] and result["imported"] == 2
    assert api._window.dialogs[-1][1]["allow_multiple"] is True
    assert {row["path"][0] for row in result["materials"]} == {file.name for file in files}
    assert sorted(folder.read_bytes() for folder in root.iterdir()) == sorted(file.read_bytes() for file in files)

    api._window.selection = ()
    assert api.game_dev_material(game, [], "import")["cancelled"]
    assert len(list(root.iterdir())) == 2


def test_materials_batch_rejects_case_collisions_and_size_before_publish(desktop, ready_editors, tmp_path, monkeypatch):
    api, _ = desktop
    created = api.game_dev_create_workspace("Limit", "godot4", [])
    game = created["workspace"]["game_id"]
    root = Path(created["folder_path"]) / "materials"
    first = tmp_path / "map.png"
    other_folder = tmp_path / "other"
    other_folder.mkdir()
    duplicate = other_folder / "MAP.PNG"
    big = tmp_path / "big.png"
    first.write_bytes(b"abcd")
    duplicate.write_bytes(b"xyz")
    big.write_bytes(b"1234567")
    before = snapshot(root)
    api._window.selection = [str(first), str(duplicate)]
    assert api.game_dev_material(game, [], "import")["code"] == "material_duplicate"
    assert snapshot(root) == before
    api._window.selection = [str(first), str(big)]
    monkeypatch.setattr(game_dev, "_MAX_MATERIAL_TOTAL", 10)
    assert api.game_dev_material(game, [], "import")["code"] == "material_limit"
    assert snapshot(root) == before
    assert not list(Path(created["folder_path"]).glob(".loomis-materials-*"))


def test_materials_batch_does_not_publish_after_picker_session_changes(desktop, ready_editors, tmp_path, monkeypatch):
    api, _ = desktop
    created = api.game_dev_create_workspace("Owner", "godot4", [])
    game = created["workspace"]["game_id"]
    root = Path(created["folder_path"])
    first = tmp_path / "map.png"
    first.write_bytes(b"abc")

    def selection(*_args, **_kwargs):
        monkeypatch.setattr(api, "load_session", lambda: None)
        return [str(first)]

    monkeypatch.setattr(api._window, "create_file_dialog", selection)
    before = snapshot(root)
    assert api.game_dev_material(game, [], "import")["code"] == "account_required"
    assert snapshot(root) == before


@pytest.mark.skipif(sys.platform == "win32", reason="This test injects a POSIX publish collision")
def test_materials_batch_rolls_back_published_files_on_collision(desktop, ready_editors, tmp_path, monkeypatch):
    api, _ = desktop
    created = api.game_dev_create_workspace("Collision", "godot4", [])
    game = created["workspace"]["game_id"]
    root = Path(created["folder_path"]) / "materials"
    first = tmp_path / "first.png"
    second = tmp_path / "second.png"
    for file in (first, second):
        file.write_bytes(b"abc")
    real_link = game_dev.os.link

    def publish(source, destination):
        if destination.name == second.name:
            destination.write_bytes(b"outside")
        return real_link(source, destination)

    monkeypatch.setattr(game_dev.os, "link", publish)
    api._window.selection = [str(first), str(second)]
    assert api.game_dev_material(game, [], "import")["code"] == "material_duplicate"
    assert not (root / first.name).exists()
    assert (root / second.name).read_bytes() == b"outside"


def test_unchecked_remove_preserves_legacy_build_path(desktop):
    api, account = desktop
    revision = build_godot_parkour(EXAMPLE, account / "games")
    game = revision.parent.name
    before = snapshot(revision)
    assert api.game_dev_workspace_action(game, "delete")["ok"]
    assert snapshot(revision) == before
    assert api.game_dev_workspace(game)["code"] == "missing_revision"
    assert api.game_dev_history(game)["revisions"] == []
    assert api.game_dev_catalog()["revisions"] == []


def test_checked_game_remove_only_wipes_confirmed_folder(desktop, ready_editors, tmp_path, monkeypatch):
    api, account = desktop
    parent = tmp_path / "My games"
    parent.mkdir()
    sibling = parent / "personal.txt"
    sibling.write_bytes(b"keep")
    api._window.selection = [str(parent)]
    monkeypatch.setattr(sys.modules["webview"].FileDialog, "FOLDER", 20, raising=False)
    location = api.game_dev_choose_location()
    made = api.game_dev_create_workspace("Game to delete", "godot4", [], location["key"])
    game = made["workspace"]["game_id"]
    folder = Path(made["folder_path"])
    editor_file = folder / "notes outside Loomis.txt"
    editor_file.write_bytes(b"really belongs to this game")
    monkeypatch.setattr(api, "_game_design_request", lambda token, method, suffix, data=None: model_reply(data, design("Game")))
    first = api.game_dev_generate(approved_build_options(api, game, "First build"))
    assert first["state"] == "ready"
    assert Path(first["revision"]["project_path"]).is_file()
    info = api.game_dev_workspace_action(game, "delete_info")
    assert info["can_delete_files"] is True and info["folder_path"] == str(folder)
    assert api.game_dev_workspace_action(game, "delete", None, True)["code"] == "delete_changed"
    assert folder.is_dir()
    info = api.game_dev_workspace_action(game, "delete_info")
    assert api.game_dev_workspace_action(game, "delete", None, True, info["delete_token"]) == {
        "ok": True, "files_deleted": True,
    }
    assert not folder.exists()
    assert sibling.read_bytes() == b"keep"
    assert api.game_dev_catalog()["workspaces"] == []
    assert api.game_dev_workspace_action(game, "delete", None, True, info["delete_token"])["code"] == "missing_revision"
    assert not list(parent.glob(".loomis-removal-*"))
    assert not (account / "games" / game).exists()
    assert not list(account.glob(".removed-" + game + "-*"))


def test_checked_remove_handles_windows_direntry_metadata(desktop, ready_editors, monkeypatch):
    api, _ = desktop
    made = api.game_dev_create_workspace("Проверка удаления", "godot4", [])
    game = made["workspace"]["game_id"]
    folder = Path(made["folder_path"])
    nested = folder / "materials" / "assets"
    nested.mkdir(parents=True)
    (nested / "игра.txt").write_text("only this test file", encoding="utf-8")
    neighbor = folder.with_name("Keep.txt")
    neighbor.write_bytes(b"keep")
    actual_scandir = game_dev.os.scandir
    actual_check = game_dev.DesktopGameDev._check_delete_tree

    class WindowsEntry:
        def __init__(self, entry):
            self.entry = entry
            self.path = entry.path

        def stat(self, *, follow_symlinks):
            value = self.entry.stat(follow_symlinks=follow_symlinks)
            # Win32 DirEntry.stat reports zero rather than the actual volume.
            return SimpleNamespace(st_mode=value.st_mode, st_dev=0,
                                   st_file_attributes=getattr(value, "st_file_attributes", 0))

    @contextmanager
    def windows_scandir(path):
        with actual_scandir(path) as entries:
            yield (WindowsEntry(entry) for entry in entries)

    def check(folder, device):
        assert device != 0, "test requires a filesystem with an identifiable volume"
        with monkeypatch.context() as scan:
            scan.setattr(game_dev.os, "scandir", windows_scandir)
            return actual_check(folder, device)

    monkeypatch.setattr(game_dev.DesktopGameDev, "_check_delete_tree", staticmethod(check))
    info = api.game_dev_workspace_action(game, "delete_info")
    assert api.game_dev_workspace_action(game, "delete", None, True, info["delete_token"]) == {
        "ok": True, "files_deleted": True,
    }
    assert not folder.exists()
    assert neighbor.read_bytes() == b"keep"
    assert api.game_dev_catalog()["workspaces"] == []


def test_checked_remove_leaves_unexpected_file_in_detached_index(desktop, ready_editors):
    api, account = desktop
    made = api.game_dev_create_workspace("Independent index file", "godot4", [])
    game = made["workspace"]["game_id"]
    extra = account / "games" / game / "do not erase.txt"
    extra.write_bytes(b"leave this intact")
    info = api.game_dev_workspace_action(game, "delete_info")
    result = api.game_dev_workspace_action(game, "delete", None, True, info["delete_token"])
    assert result == {"ok": True, "files_deleted": True, "cleanup_warning": True}
    assert not Path(made["folder_path"]).exists()
    assert api.game_dev_catalog()["workspaces"] == []
    removed, = account.glob(".removed-" + game + "-*")
    assert (removed / extra.name).read_bytes() == b"leave this intact"



def test_checked_game_remove_refuses_folder_replaced_after_preview(desktop, ready_editors, tmp_path):
    api, _ = desktop
    made = api.game_dev_create_workspace("Replace game", "godot4", [])
    game = made["workspace"]["game_id"]
    folder = Path(made["folder_path"])
    info = api.game_dev_workspace_action(game, "delete_info")
    original = tmp_path / "original-folder"
    folder.rename(original)
    folder.mkdir()
    # Even copying the proof cannot produce the identity the user confirmed.
    (folder / ".loomis-owner").write_bytes((original / ".loomis-owner").read_bytes())
    (folder / "keep.txt").write_text("replacement", encoding="utf-8")
    assert api.game_dev_workspace_action(game, "delete", None, True, info["delete_token"])["code"] == "delete_changed"
    assert (folder / "keep.txt").is_file()
    assert original.is_dir()


def test_checked_game_remove_rejects_nested_link_and_remains_listed(desktop, ready_editors, tmp_path):
    api, _ = desktop
    made = api.game_dev_create_workspace("Links", "godot4", [])
    game = made["workspace"]["game_id"]
    folder = Path(made["folder_path"])
    outside = tmp_path / "sibling"
    outside.mkdir()
    (outside / "keep.txt").write_bytes(b"keep")
    try:
        (folder / "junction-like").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are unavailable")
    info = api.game_dev_workspace_action(game, "delete_info")
    assert api.game_dev_workspace_action(game, "delete", None, True, info["delete_token"])["code"] == "delete_unsafe"
    assert (outside / "keep.txt").read_bytes() == b"keep"
    assert api.game_dev_catalog()["workspaces"][0]["game_id"] == game
    assert not list(folder.parent.glob(".loomis-removal-*"))


def test_checked_game_remove_partial_io_failure_preserves_catalog_and_remainder(desktop, ready_editors, monkeypatch):
    api, _ = desktop
    made = api.game_dev_create_workspace("Partial game", "godot4", [])
    game = made["workspace"]["game_id"]
    folder = Path(made["folder_path"])
    for filename in ("remove.txt", "keep.txt"):
        (folder / filename).write_text(filename, encoding="utf-8")
    original_rmtree = game_dev.shutil.rmtree

    def fail_inside_games(path, *args, **kwargs):
        path = Path(path)
        if path.name == "game" and path.parent.name.startswith(".loomis-removal-"):
            (path / "remove.txt").unlink()
            raise PermissionError("locked")
        return original_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(game_dev.shutil, "rmtree", fail_inside_games)
    info = api.game_dev_workspace_action(game, "delete_info")
    assert api.game_dev_workspace_action(game, "delete", None, True, info["delete_token"])["code"] == "delete_partial"
    assert not (folder / "remove.txt").exists()
    assert (folder / "keep.txt").is_file()
    assert api.game_dev_catalog()["workspaces"][0]["game_id"] == game


def test_checked_game_remove_cannot_wipe_nested_project_or_cross_account(desktop, ready_editors, monkeypatch):
    api, account = desktop
    made = api.game_dev_create_workspace("Contains project", "godot4", [])
    game = made["workspace"]["game_id"]
    folder = Path(made["folder_path"])
    project = folder / "Nested" / ".loomis"
    project.mkdir(parents=True)
    (project / "project.json").write_bytes(b"belongs to a different Loomis workspace")
    info = api.game_dev_workspace_action(game, "delete_info")
    with monkeypatch.context() as second:
        second.setattr(api, "_workspace_owner", lambda _token: 42)
        response = api.game_dev_workspace_action(game, "delete", None, True, info["delete_token"])
        assert response["code"] == "missing_revision" and "folder_path" not in response
    response = api.game_dev_workspace_action(game, "delete", None, True, info["delete_token"])
    assert response["code"] == "delete_unsafe"
    assert (project / "project.json").read_bytes() == b"belongs to a different Loomis workspace"
    assert (account / "games" / game).is_dir()


def test_game_text_preview_is_read_only_and_limited_to_local_materials(desktop, ready_editors, tmp_path):
    api, account = desktop
    created = api.game_dev_create_workspace("Documents", "unity", [17])
    game = created["workspace"]["game_id"]
    assert api.game_dev_save_workspace(game, "Original", [17])["ok"]
    assert api.game_dev_material(game, [], "folder", "docs")["ok"]
    source = tmp_path / "План.MD"
    source.write_bytes(b"\xef\xbb\xbf" + "Уровень 1\n\nТри кристалла".encode())
    api._window.selection = [str(source)]
    assert api.game_dev_material(game, ["docs"], "import")["ok"]
    source.write_text("changed outside the workspace", encoding="utf-8")
    assert api.game_dev_material(game, ["docs"], "preview", source.name) == {
        "ok": True, "text": "Уровень 1\n\nТри кристалла"}
    for parent, name in [([], "missing.md"), ([".."], "secret.txt"), ([], "../plan.md"),
                         (["docs"], str(source)), ([], "docs"), (["docs"], "план.md")]:
        result = api.game_dev_material(game, parent, "preview", name)
        assert not result["ok"] and "text" not in result
    assert api.game_dev_workspace(game)["workspace"]["brief"] == "Original"
    assert not (account / "pending-design").exists()


@pytest.mark.parametrize("name,data", [("private.pdf", b"private"), ("sound.bin", b"hello"),
                                       ("big.txt", b"a"*65537), ("empty.md", b" \n"),
                                       ("binary.txt", b"header\x00body"), ("bad.md", b"\xff")])
def test_game_text_preview_rejects_bad_content(desktop, ready_editors, name, data):
    api, _ = desktop
    created = api.game_dev_create_workspace("Private", "unreal", [])
    root = Path(created["folder_path"]) / "materials"
    root.mkdir(exist_ok=True)
    (root/name).write_bytes(data)
    result = api.game_dev_material(created["workspace"]["game_id"], [], "preview", name)
    assert result["code"] == "material_text" and "text" not in result
    assert (root/name).read_bytes() == data


def test_game_text_preview_rejects_linked_files(desktop, ready_editors, tmp_path):
    api, _ = desktop
    created = api.game_dev_create_workspace("Private", "godot4", [])
    root = Path(created["folder_path"]) / "materials"
    root.mkdir(exist_ok=True)
    source = tmp_path/"outside.txt"
    source.write_text("private")
    try:
        (root/"shared.txt").hardlink_to(source)
    except OSError:
        pytest.skip("No hard link support")
    result = api.game_dev_material(created["workspace"]["game_id"], [], "preview", "shared.txt")
    assert not result["ok"] and "text" not in result


def test_unsent_game_notes_and_plan_feedback_are_local_and_retry_safe(desktop, ready_editors):
    api, account = desktop
    game = api.game_dev_create_workspace("Unsent", "godot4", [17])["workspace"]["game_id"]
    note = {"id": None, "key": "a" * 32, "text": "Draft only"}
    feedback = {"request_id": "b" * 32, "text": "Private idea"}
    assert api.game_dev_save_workspace(game, "Original", None, {"note": note, "feedback": feedback})["ok"]
    assert api.game_dev_save_workspace(game, None, [17])["ok"]
    saved = api.game_dev_workspace(game)
    assert saved["drafts"] == {"note": note, "feedback": feedback}
    assert saved["notes"] == [] and saved["workspace"]["brief"] == "Original"
    assert "drafts" not in saved["workspace"]
    assert not api.game_dev_save_workspace(game, "Lost", None, {"note": {**note, "key": "../"}})["ok"]
    assert not api.game_dev_save_workspace(game, "Lost", None, {"feedback": {**feedback, "text": "x"*1501}})["ok"]
    assert api.game_dev_workspace(game)["workspace"]["brief"] == "Original"
    for _ in range(2):
        result = api.game_dev_note(game, "add", note["key"], note["text"])
        assert result["notes"] == [{"id": note["key"], "text": note["text"]}]
    assert not api.game_dev_note(game, "add", note["key"], "Changed")["ok"]
    assert api.game_dev_workspace(game)["drafts"] == {"feedback": feedback}
    assert api.game_dev_save_workspace(game, None, None, {"feedback": None})["ok"]
    assert not api.game_dev_workspace(game).get("drafts")


def test_game_note_edit_restores_only_in_its_game_and_does_not_change_the_saved_note(desktop, ready_editors):
    api, account = desktop
    first, second = [api.game_dev_create_workspace(title, "godot4", [17])["workspace"]["game_id"]
                     for title in ("Fog", "Sky")]
    note = api.game_dev_note(first, "add", None, "Original")["notes"][0]
    draft = {**note, "key": note["id"], "text": "Change in progress"}
    assert api.game_dev_save_workspace(first, "Keep brief", None, {"note": draft})["ok"]
    assert not api.game_dev_workspace(second).get("drafts")
    loaded = api.game_dev_workspace(first)
    assert loaded["notes"] == [note] and loaded["drafts"]["note"] == draft
    assert api.game_dev_save_workspace(first, None, None, {"note": None})["ok"]
    loaded = api.game_dev_workspace(first)
    assert not loaded.get("drafts") and loaded["notes"] == [note]
    assert loaded["workspace"]["brief"] == "Keep brief"


def test_committed_game_note_does_not_resurface_after_later_delete(desktop, ready_editors):
    api, account = desktop
    game = api.game_dev_create_workspace("Echo", "godot4", [17])["workspace"]["game_id"]
    note = {"id": None, "key": "c" * 32, "text": "  A fading echo  "}
    feedback = {"request_id": "d" * 32, "text": "More quiet"}
    assert api.game_dev_save_workspace(game, "Main", None, {"note": note, "feedback": feedback})["ok"]
    assert api.game_dev_note(game, "add", note["key"], note["text"])["ok"]
    # Crash before the UI clears its draft. The next session sees a committed note.
    reopened = app.DesktopAPI(desktop_origin=ORIGIN)
    reopened._window = NativeWindow()
    assert reopened.game_dev_workspace(game)["drafts"] == {"feedback": feedback}
    assert reopened.game_dev_note(game, "remove", note["key"])["notes"] == []
    restored = reopened.game_dev_workspace(game)
    assert restored["drafts"] == {"feedback": feedback}
    assert restored["workspace"]["brief"] == "Main"


def test_interrupted_note_cleanup_keeps_the_committed_copy(desktop, ready_editors, monkeypatch):
    api, account = desktop
    game = api.game_dev_create_workspace("Rain", "godot4", [17])["workspace"]["game_id"]
    note = api.game_dev_note(game, "add", None, "Original")["notes"][0]
    draft = {**note, "key": note["id"], "text": "Updated"}
    assert api.game_dev_save_workspace(game, None, None, {"note": draft})["ok"]
    assert api.game_dev_note(game, "edit", note["id"], draft["text"])["ok"]
    write = game_dev.DesktopGameDev._write_workspace

    def fail_note_write(self, folder, data, filename="loomis-game.json"):
        if filename == "loomis-notes.json":
            raise OSError("No space left")
        return write(self, folder, data, filename)

    with monkeypatch.context() as patch:
        patch.setattr(game_dev.DesktopGameDev, "_write_workspace", fail_note_write)
        assert not api.game_dev_note(game, "remove", note["id"])["ok"]
    saved = api.game_dev_workspace(game)
    assert saved["notes"] == [{**note, "text": "Updated"}] and not saved.get("drafts")
    assert api.game_dev_note(game, "edit", note["id"], "Last")["ok"]
    assert not api.game_dev_workspace(game).get("drafts")

"""Portable acceptance is selectable and cannot overwrite a user's existing profile."""
from pathlib import Path
from zipfile import ZipFile

import pytest

from scripts import check_windows_build as qa


@pytest.mark.parametrize("detail,code", [
    ("OpenBLAS error: Memory allocation still failed after 10 retries, giving up.", 1),
    ("MemoryError", 1), ("[WinError 1455]", 1), ("", 0xC0000017), ("", 0xC000012D), ("", -1073741523),
])
def test_backend_startup_memory_help(detail, code):
    from desktop.app import backend_startup_error

    assert "не хватило памяти" in backend_startup_error(detail, code)
    assert backend_startup_error("Port in use", 1).endswith("Port in use")
    assert "памяти" not in backend_startup_error("[WinError 80]", 1)


def test_desktop_startup_tolerates_transient_port_file_lock(tmp_path, monkeypatch):
    from backend.core.local_ports import read_desktop_port

    path = tmp_path / "port"
    assert read_desktop_port(path) is None
    path.write_text("60981", encoding="ascii")
    with monkeypatch.context() as locked:
        def busy(*args, **kwargs):
            raise PermissionError("Temporary sharing violation")

        locked.setattr(Path, "read_text", busy)
        assert read_desktop_port(path) is None
    assert read_desktop_port(path) == 60981
    path.write_text("65536", encoding="ascii")
    with pytest.raises(ValueError):
        read_desktop_port(path)


REQUIRED_TEMPLATES = [
    "Loomis/_internal/worker/gamedev/godot_runtime/parkour.gd",
    "Loomis/_internal/worker/gamedev/godot_runtime/collection.gd",
    "Loomis/_internal/worker/gamedev/godot_runtime/world.gd",
    "Loomis/_internal/worker/gamedev/godot_runtime/player.gd",
    "Loomis/_internal/worker/gamedev/godot_runtime/smoke_test.gd",
    "Loomis/_internal/worker/gamedev/roblox_runtime/parkour.server.luau",
    "Loomis/_internal/worker/gamedev/roblox_runtime/collection.server.luau",
    "Loomis/_internal/worker/gamedev/roblox_runtime/collection.client.luau",
    "Loomis/_internal/worker/gamedev/roblox_runtime/side.client.luau",
    *("Loomis/_internal/worker/gamedev/native_runtime/" + name
      for name in ("Arcade.inc", "World.inc", "World.cpp.inc", "World.cs.inc", "Loomis.shader",
                   "LoomisGame.cs", "Loomis.unity", "LoomisMode.cpp", "LoomisMode.h")),
    *(f"Loomis/_internal/desktop/ui/engines/{engine}.svg" for engine in ("godot", "roblox", "unity", "unreal")),
]


@pytest.fixture
def tour(tmp_path, monkeypatch):
    folder = tmp_path / "ui/tour"
    folder.mkdir(parents=True)
    (folder.parent / "app.js").write_bytes(b"beta")
    for lang in ("ru", "en"):
        for key in ("1", "1-home", "2", "2-home", "2-game", "2-game-home", "3", "3-game",
                    "4", "5", "5-game", "6", "6-home", "6-game"):
            for extension in ("webm", "webp"):
                name = f"{lang}-{key}.{extension}"
                (folder / name).write_bytes(name.encode())
    monkeypatch.setattr(qa, "TOUR_DIR", folder)
    return folder


def build_archive(path, second=None, *, media=None, replace=None):
    with ZipFile(path, "w") as archive:
        archive.writestr("Loomis/Loomis.exe", b"MZfake executable")
        for name in ("msedgewebview2.exe", "msedge.dll", "icudtl.dat", "resources.pak"):
            archive.writestr("Loomis/_internal/WebView2/" + name, b"runtime")
        for template in REQUIRED_TEMPLATES:
            archive.writestr(template, "test runtime")
        if media:
            archive.writestr("Loomis/_internal/desktop/ui/app.js", (replace or {}).get("app.js", b"beta"))
            for file in media.iterdir():
                data = (replace or {}).get(file.name, file.read_bytes())
                if data is not None:
                    archive.writestr("Loomis/_internal/desktop/ui/tour/" + file.name, data)
        if second:
            archive.writestr(second, "unexpected")


def test_missing_webview_blocks_package_and_desktop(tmp_path):
    from types import SimpleNamespace
    from desktop.app import configure_webview_runtime

    view = SimpleNamespace(settings={})
    folder = tmp_path / "Приложение" / "WebView2"
    folder.mkdir(parents=True)
    with ZipFile(tmp_path / "missing.zip", "w") as archive:
        for name in ("msedgewebview2.exe", "msedge.dll", "icudtl.dat"):
            (folder / name).write_bytes(b"runtime")
            archive.writestr("Loomis/_internal/WebView2/" + name, b"runtime")
        with pytest.raises(RuntimeError, match="resources.pak"):
            qa.assert_webview_runtime(archive)
    with pytest.raises(FileNotFoundError):
        configure_webview_runtime(view, folder.parent)
    assert not view.settings
    (folder / "resources.pak").write_bytes(b"runtime")
    configure_webview_runtime(view, folder.parent)
    assert view.settings["WEBVIEW2_RUNTIME_PATH"] == str(folder)


def test_portable_only_runs_from_a_disposable_directory(tmp_path, monkeypatch, tour):
    file = tmp_path / "chosen-portable.zip"
    build_archive(file, media=tour)
    calls = []

    def stub(command, cwd, profile):
        exe, flag = command
        assert exe.is_file() and flag == "--loomis-backend"
        assert exe.parent == cwd
        assert not profile.exists() and profile.parent == cwd.parent
        assert not cwd.is_relative_to(tmp_path)
        calls.append(profile.parent)

    monkeypatch.setattr(qa, "check_game_design_transport", stub)
    qa.main(["--portable", str(file)])
    assert len(calls) == 1 and not calls[0].exists()
    assert file.is_file()


@pytest.mark.parametrize("entry", ["another-app/file", "Loomis/../outside.txt", "/Loomis/invalid", "loomis/Loomis.exe",
                                  "Loomis/_internal/config:invalid", "Loomis/loomis.exe"])
def test_package_rejects_bad_entries_before_running(tmp_path, monkeypatch, entry):
    file = tmp_path / "bad.zip"
    build_archive(file, entry)
    monkeypatch.setattr(qa, "check_game_design_transport", lambda *_: pytest.fail("the package is not safe to run"))
    with pytest.raises(RuntimeError, match="invalid entry|duplicate paths"):
        qa.check_portable(file)


def test_default_package_selection_is_unambiguous(tmp_path):
    installer = tmp_path / "Loomis-Setup-v1.2.3.exe"
    installer.write_bytes(b"MZfake")
    assert qa.locate_packages(release=tmp_path) == tmp_path / "Loomis-v1.2.3-win64-portable.zip"
    (tmp_path / "Loomis-Setup-v1.2.4.exe").write_bytes(b"MZfake")
    with pytest.raises(RuntimeError, match="exactly one"):
        qa.locate_packages(release=tmp_path)
    assert qa.locate_packages(Path("manual.zip"), release=tmp_path) == Path("manual.zip")


@pytest.mark.parametrize("name,data", [
    ("app.js", b"old!"),
    ("ru-5-game.webm", None),
    ("en-6-game.webp", b""),
    ("ru-2-game-home.webm", b"truncated"),
    ("en-1-home.webm", b"ru-1-home.webm"),  # Same length, wrong language.
])
def test_bad_tour_blocks_launch(tmp_path, tour, monkeypatch, name, data):
    archive = tmp_path / "incomplete.zip"
    build_archive(archive, media=tour, replace={name: data})
    monkeypatch.setattr(qa, "check_game_design_transport", lambda *_: pytest.fail("launched with broken tour"))
    with pytest.raises(RuntimeError, match=name):
        qa.check_portable(archive)


def test_tour_only_never_launches(tmp_path, tour, monkeypatch):
    archive = tmp_path / "tour.zip"
    build_archive(archive, media=tour)
    monkeypatch.setattr(qa, "check_game_design_transport", lambda *_: pytest.fail("unexpected launch"))
    monkeypatch.setattr(ZipFile, "extractall", lambda *_: pytest.fail("unexpected extraction"))
    qa.main(["--portable", str(archive), "--tour-only"])

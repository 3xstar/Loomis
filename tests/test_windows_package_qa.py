"""Portable acceptance is selectable and cannot overwrite a user's existing profile."""
from pathlib import Path
from zipfile import ZipFile

import pytest

from scripts import check_windows_build as qa


REQUIRED_TEMPLATES = [
    "Loomis/_internal/worker/gamedev/godot_runtime/parkour.gd",
    "Loomis/_internal/worker/gamedev/godot_runtime/collection.gd",
    "Loomis/_internal/worker/gamedev/godot_runtime/player.gd",
    "Loomis/_internal/worker/gamedev/godot_runtime/smoke_test.gd",
    "Loomis/_internal/worker/gamedev/roblox_runtime/parkour.server.luau",
    "Loomis/_internal/worker/gamedev/roblox_runtime/collection.server.luau",
    "Loomis/_internal/worker/gamedev/roblox_runtime/collection.client.luau",
    *(f"Loomis/_internal/desktop/ui/engines/{engine}.svg" for engine in ("godot", "roblox", "unity", "unreal")),
]


def build_archive(path, second=None):
    with ZipFile(path, "w") as archive:
        archive.writestr("Loomis/Loomis.exe", b"MZfake executable")
        for template in REQUIRED_TEMPLATES:
            archive.writestr(template, "test runtime")
        if second:
            archive.writestr(second, "unexpected")


def test_portable_only_runs_from_a_disposable_directory(tmp_path, monkeypatch):
    file = tmp_path / "chosen-portable.zip"
    build_archive(file)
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

"""Acceptance checks for the local-only Godot parkour build entry point."""

import json
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import sys
import wave
import zlib
from uuid import uuid4

import pytest

from worker.gamedev import build_godot_parkour
from worker.gamedev.godot import _build_validated_spec
from worker.gamedev.spec import load_assets, load_spec


REPO = Path(__file__).resolve().parents[1]
EXAMPLE = REPO / "docs" / "examples" / "godot-parkour.json"
SMOKE_PASS = "LOOMIS_PARKOUR_SMOKE_PASS"
SMOKE_COVERAGE = "checkpoint=passed respawn=hazard finish=passed restart=passed"


def write_spec(path, spec):
    path.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    return path


def example():
    return json.loads(EXAMPLE.read_text(encoding="utf-8"))


def snapshot(directory):
    """Include directory names so an empty/partial revision changes the snapshot."""
    return {
        item.relative_to(directory).as_posix(): item.read_bytes() if item.is_file() else None
        for item in directory.rglob("*")
    }


def png(pixel):
    def chunk(tag, payload):
        content = tag + payload
        return struct.pack(">I", len(payload)) + content + struct.pack(">I", zlib.crc32(content))

    # Real dependency-free 2x2 RGB PNG for the Godot importer.
    header = struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress((b"\0" + pixel * 2) * 2))
            + chunk(b"IEND", b""))


def with_assets(directory):
    directory.mkdir()
    background = directory / "небо и облака.png"
    background.write_bytes(png(b"\x33\x55\x99"))
    sound = directory / "checkpoint.wav"
    with wave.open(str(sound), "wb") as stream:
        stream.setparams((1, 2, 22050, 0, "NONE", "not compressed"))
        stream.writeframes(b"\0\0" * 2205)
    spec = example()
    spec["assets"] = {"background": background.name, "checkpoint_sound": sound.name}
    return write_spec(directory / "game.json", spec), background, sound


def cli(spec, output):
    return subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-m", "worker.gamedev", "build",
         "--spec", str(spec), "--output-root", str(output)],
        cwd=REPO, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
        errors="replace", timeout=20,
    )


def cli_build(spec, output):
    result = cli(spec, output)
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert len(lines) == 1, result.stdout
    revision = Path(lines[0])
    assert revision.is_absolute()
    assert revision.parent == output.resolve() / example()["game_id"]
    assert revision.name.startswith("rev-")
    assert (revision / "project.godot").is_file()
    return revision


def test_cli_builds_editable_project_without_a_model_or_server(tmp_path):
    revision = cli_build(EXAMPLE, tmp_path / "сборки Godot")
    paths = snapshot(revision)
    assert any(name.endswith(".tscn") and content for name, content in paths.items())
    assert any(name.endswith(".gd") and content for name, content in paths.items())


def test_revision_keeps_game_identity_and_copies_local_assets_offline(tmp_path, monkeypatch):
    def no_network(*args, **kwargs):
        pytest.fail("The local generator must not request the network")

    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket.socket, "connect_ex", no_network)

    source, background, sound = with_assets(tmp_path / "materials")
    output = tmp_path / "builds"
    before = build_godot_parkour(source, output)
    old = snapshot(before)
    assert background.read_bytes() in old.values()
    assert sound.read_bytes() in old.values()

    spec = json.loads(source.read_text(encoding="utf-8"))
    spec["title"] += " II"
    spec["platforms"][-1]["x"] += 8
    background.write_bytes(png(b"\x88\x55\x22"))
    after = build_godot_parkour(write_spec(source, spec), output)
    assert before != after
    assert before.parent == after.parent == output.resolve() / spec["game_id"]
    assert snapshot(before) == old
    assert (before / "project.godot").read_bytes() != (after / "project.godot").read_bytes()
    assert background.read_bytes() in snapshot(after).values()
    saved_spec = after / "source" / "game-spec.json"
    saved = json.loads(saved_spec.read_text(encoding="utf-8"))
    assert saved["title"] == spec["title"]
    assert saved["platforms"] == spec["platforms"]
    assert saved["game_id"] == spec["game_id"]
    # A revision contains enough to rebuild even without the original asset files.
    background.unlink()
    sound.unlink()
    rebuilt = build_godot_parkour(saved_spec, output)
    assert rebuilt.parent == after.parent and rebuilt not in {before, after}
    assert (rebuilt / "project.godot").is_file()
    assert snapshot(before) == old


def test_same_spec_build_does_not_overwrite_a_manually_edited_revision(tmp_path):
    output = tmp_path / "builds"
    first = build_godot_parkour(EXAMPLE, output)
    settings = first / "project.godot"
    settings.write_bytes(settings.read_bytes() + b"\n; edited locally\n")
    before = snapshot(first)

    second = build_godot_parkour(EXAMPLE, output)
    assert first != second and first.parent == second.parent
    assert snapshot(first) == before
    assert b"; edited locally" not in (second / "project.godot").read_bytes()


@pytest.mark.parametrize("invalid", [
    "unsupported_version", "unsafe_id", "reserved_windows_id", "missing_checkpoint",
    "checkpoint_equals_finish", "unreachable_jump", "overlapping_platforms",
    "asset_parent", "asset_parent_windows", "asset_absolute", "asset_url", "asset_missing", "asset_invalid_png",
])
def test_bad_input_leaves_previous_revision_and_build_directory_intact(tmp_path, invalid):
    material = tmp_path / "materials"
    material.mkdir()
    output = tmp_path / "builds"
    first = cli_build(EXAMPLE, output)
    old = snapshot(output)
    spec = example()
    if invalid == "unsupported_version":
        spec["version"] = 2
    elif invalid == "unsafe_id":
        spec["game_id"] = "../outside"
    elif invalid == "reserved_windows_id":
        spec["game_id"] = "nul"
    elif invalid == "missing_checkpoint":
        spec.pop("checkpoint_platform")
    elif invalid == "checkpoint_equals_finish":
        spec["checkpoint_platform"] = spec["finish_platform"]
    elif invalid == "unreachable_jump":
        spec["platforms"][-1]["x"] = 640
    elif invalid == "overlapping_platforms":
        spec["platforms"][-1]["x"] = 400
    else:
        outside = tmp_path / "outside.png"
        outside.write_bytes(png(b"\x33\x55\x99"))
        (material / "invalid.png").write_bytes(b"not an image")
        spec["assets"] = {"background": {
            "asset_parent": "../outside.png",
            "asset_parent_windows": r"..\outside.png",
            "asset_absolute": str(outside.resolve()),
            "asset_url": "https://example.invalid/outside.png",
            "asset_missing": "not-present.png",
            "asset_invalid_png": "invalid.png",
        }[invalid]}

    result = cli(write_spec(material / "game.json", spec), output)
    assert result.returncode == 2, result.stdout + "\n" + result.stderr
    assert result.stderr.strip()
    assert "Traceback" not in result.stderr, result.stderr
    assert not result.stdout.strip(), result.stdout
    assert snapshot(output) == old
    assert (first / "project.godot").is_file()


def test_asset_symlink_cannot_read_outside_the_material_directory(tmp_path):
    material = tmp_path / "materials"
    material.mkdir()
    outside = tmp_path / "outside.png"
    outside.write_bytes(png(b"\x33\x55\x99"))
    alias = material / "background.png"
    try:
        alias.symlink_to(outside)
    except OSError:
        pytest.skip("Test requires permission to create a symbolic link")
    spec = example()
    spec["assets"] = {"background": alias.name}
    output = tmp_path / "builds"
    result = cli(write_spec(material / "game.json", spec), output)
    assert result.returncode == 2, result.stdout + "\n" + result.stderr
    assert not output.exists() or not list(output.rglob("*"))


def run_godot(binary, args, env):
    return subprocess.run(
        [binary, *args], env=env, stdin=subprocess.DEVNULL, capture_output=True,
        encoding="utf-8", errors="replace", timeout=60,
    )


def godot_engine(tmp_path):
    configured = os.environ.get("LOOMIS_TEST_GODOT")
    binary = configured or shutil.which("godot4") or shutil.which("godot")
    if not binary:
        pytest.skip("Godot editor not installed; set LOOMIS_TEST_GODOT to its executable")
    env = os.environ.copy()
    # Do not let the editor inspect or alter the user's normal Godot profile.
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
        folder = tmp_path / key
        folder.mkdir(parents=True)
        env[key] = str(folder)
    version = run_godot(binary, ["--version"], env)
    match = re.search(r"(?m)^\s*4\.(\d+)", version.stdout)
    if version.returncode != 0 or not match or int(match[1]) < 3:
        if configured:
            pytest.fail(f"Expected a Godot 4.3+ editor: {version.stdout}\n{version.stderr}")
        pytest.skip("Godot 4.3+ editor not installed")
    return binary, env


def assert_godot_ok(result):
    log = result.stdout + "\n" + result.stderr
    assert result.returncode == 0, log
    assert not re.search(r"(?m)^\s*(?:SCRIPT )?ERROR:", log), log
    return log


@pytest.mark.parametrize("entry", ["cli", "direct-revision"])
def test_generated_game_imports_and_runs_the_physics_smoke(tmp_path, entry):
    binary, env = godot_engine(tmp_path / "profile")
    source, _, _ = with_assets(tmp_path / "materials")
    output = tmp_path / "builds"

    def build(path):
        if entry == "cli":
            return cli_build(path, output)
        checked = load_spec(path)
        assets = load_assets(checked, path.parent)
        request_id = uuid4()
        result = _build_validated_spec(checked, assets, output, request_id=request_id)
        assert _build_validated_spec(checked, assets, output, request_id=request_id) == result
        return result

    first = build(source)
    spec = json.loads(source.read_text(encoding="utf-8"))
    # Exercise the supported jump boundary in the revised route: 125 px across, 65 px up.
    spec["platforms"][-1].update(x=565, y=300)
    second = build(write_spec(source, spec))
    assert first != second and first.parent == second.parent

    for revision in (first, second):
        prefix = ["--headless", "--path", str(revision)]
        assert_godot_ok(run_godot(binary, [*prefix, "--import"], env))
        result = run_godot(binary, [*prefix, "--fixed-fps", "60", "--", "--smoke-test"], env)
        log = assert_godot_ok(result)
        assert SMOKE_PASS in result.stdout.splitlines(), log
        assert SMOKE_COVERAGE in result.stdout.splitlines(), log


def test_engine_smoke_accepts_versions_with_and_without_patch():
    from scripts.check_godot_gamedev import supported_version

    for version in ("4.3.stable.official", "4.4.1.stable.official", "4.8.stable.official.6b1d9928d"):
        assert supported_version("notice\r\n" + version + "\r\n") == version
    for invalid in ("4.2.3.stable.official", "4.8.", "3.6.stable", "unreadable"):
        with pytest.raises(RuntimeError):
            supported_version(invalid)

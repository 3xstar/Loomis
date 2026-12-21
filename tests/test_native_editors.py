"""Check the Windows editor runner without assuming an editor is installed."""
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from scripts import check_native_editors as qa
from worker.gamedev.native import build_native


@pytest.mark.parametrize("shared", [None, "D:/Shared"])
def test_unity_package_manager_sees_shared_config_without_inheriting_secrets(monkeypatch, shared):
    monkeypatch.setenv("ProgramData", "C:/ProgramData")
    monkeypatch.setenv("SECRET_KEY", "private")
    monkeypatch.delenv("ALLUSERSPROFILE", raising=False)
    if shared:
        monkeypatch.setenv("ALLUSERSPROFILE", shared)
    env = qa._editor_environment(Path("UNITY.exe"))
    assert env["ALLUSERSPROFILE"] == (shared or "C:/ProgramData")
    assert "SECRET_KEY" not in env
    assert "ALLUSERSPROFILE" not in qa._editor_environment(Path("UnrealEditor.exe"))


@pytest.mark.parametrize("kind", ["parkour", "collection"])
def test_verify_the_scenario_in_generated_cpp(tmp_path, kind):
    compiler = shutil.which("g++") or shutil.which("clang++")
    if not compiler:
        pytest.skip("Optional C++17 compiler")
    project = qa.prepare(tmp_path, "unreal", kind, None, "MARKER")
    source = project / "Source/LoomisGame"
    host = (source / "LoomisMode.cpp").read_text()
    assert host.index("Game.Restart();") < host.index("Game.LoomisVerify()") < host.index("MARKER=%d")
    harness = tmp_path / "test.cpp"
    harness.write_text('#include "LoomisArcade.h"\nint main() { FLoomisArcade g{}; g.Restart(); return g.LoomisVerify(); }')
    exe = tmp_path / "check.exe"
    def compile_check():
        subprocess.run([compiler, "-std=c++17", "-Wall", "-Wextra", "-Werror",
                        "-I", str(source), str(harness), "-o", str(exe)], check=True, timeout=30)
        return subprocess.run([str(exe)], cwd=tmp_path, timeout=10).returncode
    assert compile_check() == 0
    # Deliberately break just the disposable copy. The test must catch the wrong game.
    header = source / "LoomisArcade.h"
    text = header.read_text()
    if kind == "parkour":
        text = text.replace("SpeedY = -530;", "SpeedY = -10;")
    else:
        text = text.replace("Next == Goal && Collected == Count", "Next == Goal")
    header.write_text(text)
    assert compile_check() == (11 if kind == "parkour" else 22)


@pytest.mark.parametrize("kind", ["parkour", "collection"])
def test_unity_checks_loaded_scene_and_play(tmp_path, kind):
    editor = tmp_path / "Unity Hub/6000.0.51f1/Editor/Unity.exe"
    project = qa.prepare(tmp_path, "unity", kind, editor, "MARKER")
    script = (project / "Assets/Editor/LoomisPlayCheck.cs").read_text()
    assert script.index("OpenScene(") < script.index("EnterPlaymode()")
    assert "EnteredPlayMode" in script and "game.LoomisVerify()" in script
    assert 'const string Key = "MARKER";' in script
    assert "public int LoomisVerify()" in (project / "Assets/Scripts/LoomisGame.cs").read_text()
    [(stage, launch)] = qa.commands(editor, "unity", project, tmp_path / "runtime.log")
    assert stage == "play" and "-quit" not in launch
    assert launch[launch.index("-projectPath") + 1] == project


@pytest.mark.parametrize("engine", ["unity", "unreal"])
def test_no_qa_hooks_in_distributed_games(tmp_path, engine):
    spec = qa.load_spec(qa.ROOT / "docs/examples/godot-parkour.json")
    project = build_native(spec, {}, tmp_path, engine=engine, editor=None)
    for path in project.rglob("*"):
        if path.is_file():
            assert not any(token in path.read_bytes() for token in
                           (b"LoomisVerify", b"RequestExit(", b"EditorApplication.Exit(", b"LOOMIS_PLAY_"))


def test_unreal_commands_for_editor_install(tmp_path):
    base = tmp_path / "UE_5.6/Engine"
    editor = base / "Binaries/Win64/UnrealEditor.exe"
    build = base / "Build/BatchFiles/Build.bat"
    build.parent.mkdir(parents=True)
    build.touch()
    project = tmp_path / "New Game"
    log = tmp_path / "runtime.log"
    (a, compile_args), (b, run) = qa.commands(editor, "unreal", project, log)
    assert (a, b) == ("build", "play")
    assert compile_args[:4] == [build, "LoomisGameEditor", "Win64", "Development"]
    assert run[:3] == [editor, project / "LoomisGame.uproject", "-game"]
    assert f"-abslog={log}" in run and "-nullrhi" in run
    with pytest.raises(ValueError):
        qa.commands(editor, "unreal", tmp_path/"bad&name", log)


@pytest.mark.parametrize("payload", [
    "", "token=11", "earlier=0", "token=0\ntoken=0", "token=0\nfatal error: crash",
    "token=0x", "token=0\nNullReferenceException: test", "token=0\nerror CS1234",
])
def test_reject_ambiguous_or_failed_play(tmp_path, payload):
    log = tmp_path / "runtime.log"
    log.write_text(payload)
    with pytest.raises(RuntimeError):
        qa.verify(log, "token")
    log.write_bytes(b"LogTemp: Display: token=0\r\n")
    qa.verify(log, "token")


def test_cleanup_retries_a_windows_sharing_violation_only(monkeypatch, tmp_path):
    attempts = []
    class Directory:
        name = str(tmp_path)

        def cleanup(self):
            attempts.append(1)
            if len(attempts) == 1:
                error = OSError("busy")
                error.winerror = 32
                raise error
            if len(attempts) == 3:
                raise OSError("another error")

    monkeypatch.setattr(qa.tempfile, "TemporaryDirectory", lambda **kwargs: Directory())
    monkeypatch.setattr(qa, "sleep", lambda _: None)
    with qa.temporary_project() as folder:
        assert folder == str(tmp_path)
    assert len(attempts) == 2
    with pytest.raises(OSError, match="another error"):
        with qa.temporary_project():
            pass


def test_runner_rejects_nonzero_exit_and_timeout(tmp_path):
    with pytest.raises(RuntimeError, match="exit 9"):
        qa.execute([Path(sys.executable), "-c", "raise SystemExit(9)"], tmp_path/"exit.txt", 15)
    with pytest.raises(subprocess.TimeoutExpired):
        qa.execute([Path(sys.executable), "-c", "import time; time.sleep(20)"], tmp_path/"timeout.txt", 0.3)

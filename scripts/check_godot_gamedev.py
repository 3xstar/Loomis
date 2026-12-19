"""Opt-in local acceptance run. Never installs tools or models, uses a disposable profile."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PIL import Image

from desktop.game_dev import DesktopGameDev, _discover_godot, _ENGINE_ENV, _godot_editor, bridge_reply
from worker.gamedev import build_godot_parkour
from worker.gamedev.ollama_local import DEFAULT_OLLAMA_URL

EXAMPLE = ROOT / "docs" / "examples" / "godot-parkour.json"
PASS = "LOOMIS_PARKOUR_SMOKE_PASS"
ENGINE_ERROR = re.compile(r"(?mi)^\s*(?:(?:SCRIPT )?ERROR:|WARNING: .* (?:leaked|still in use))")


def isolated_env(directory):
    env = {key: value for key, value in os.environ.items()
           if key.upper() in _ENGINE_ENV or key.upper().startswith("LC_")}
    env.update(HOME=str(directory), USERPROFILE=str(directory))
    for key in ("APPDATA", "LOCALAPPDATA", "XDG_DATA_HOME", "XDG_CONFIG_HOME",
                "XDG_CACHE_HOME", "XDG_STATE_HOME", "TMP", "TEMP"):
        folder = directory / key.lower()
        folder.mkdir(parents=True, exist_ok=True)
        env[key] = str(folder)
    return env


def run_godot(editor, args, env, label):
    result = subprocess.run(
        [str(editor), *map(str, args)], cwd=editor.parent, env=env, shell=False,
        stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace", timeout=60,
    )
    log = result.stdout + "\n" + result.stderr
    if result.returncode or ENGINE_ERROR.search(log):
        raise RuntimeError(f"{label} failed (exit {result.returncode}):\n{log.strip()[-4000:]}")
    return log


def game_smoke(editor, project, env, *, visual):
    run_godot(editor, ["--headless", "--path", project, "--import"], env, "Godot import")
    mode = ["--max-fps", "60"] if visual else ["--headless", "--fixed-fps", "60"]
    log = run_godot(editor, [*mode, "--path", project, "--", "--smoke-test"], env, "Game physics")
    if PASS not in log.splitlines():
        raise RuntimeError("Godot did not report a playable route. On Windows choose Godot's _console.exe.")
    print(next((line for line in log.splitlines() if line.startswith("checkpoint=")), PASS))


def snapshot(project):
    return {path.relative_to(project): hashlib.sha256(path.read_bytes()).digest()
            for path in project.rglob("*") if path.is_file()}


def checked(operation, *args):
    result = bridge_reply(operation, *args)
    if not result["ok"]:
        raise RuntimeError(result["error"])
    return result


def model_revisions(workspace, model, url):
    background = workspace / "пример.png"
    sound = workspace / "чекпоинт.wav"
    Image.new("RGB", (32, 32), (58, 69, 102)).save(background)
    with wave.open(str(sound), "wb") as stream:
        stream.setparams((1, 2, 22050, 0, "NONE", "not compressed"))
        stream.writeframes(b"\0\0" * 2205)
    materials = {"background": str(background), "checkpoint_sound": str(sound)}
    bridge = DesktopGameDev(workspace / "game-dev", materials.get)
    tokens = {role: checked(bridge.select_asset, role)["asset"]["token"] for role in materials}
    options = {"model": model, "ollama_url": url, "game_id": "godot-acceptance"}
    first = checked(bridge.generate, {
        **options, **tokens,
        "request": ("Create a short 2D parkour titled Loomis QA Original. Make three platforms: "
                    "start at x=35 y=410 width=180, checkpoint at x=270 y=365 width=170, "
                    "finish at x=505 y=320 width=176. All 24 px thick. Lava at x=0 y=500 "
                    "width=960 height=40. Use the middle platform as checkpoint."),
    })["revision"]
    old = Path(first["project_path"]).parent
    original = snapshot(old)
    revised_title = "Loomis QA Revised"
    second = checked(bridge.generate, {
        **options, "prior_revision": first["revision_id"],
        "request": (f"Change only the title to {revised_title}. Keep every platform, ID, "
                    "position, size, checkpoint, finish and hazard unchanged."),
    })["revision"]
    new = Path(second["project_path"]).parent
    if old == new or snapshot(old) != original or first["game_id"] != second["game_id"]:
        raise RuntimeError("Revising the game overwrote or detached its previous revision.")
    source = "source/game-spec.json"
    old_spec = json.loads((old / source).read_text(encoding="utf-8"))
    new_spec = json.loads((new / source).read_text(encoding="utf-8"))
    if new_spec != {**old_spec, "title": revised_title} or old_spec["title"] == revised_title:
        raise RuntimeError("The chosen local model did not apply only the requested title change.")
    for material in ("source/background.png", "source/checkpoint.wav"):
        if (old / material).read_bytes() != (new / material).read_bytes():
            raise RuntimeError("Revising the game did not preserve an original material.")
    return old, new


def supported_version(output):
    # First stable releases omit the patch number (4.8.stable vs 4.8.1.stable).
    match = re.search(r"(?m)^[ \t]*(4\.(\d+)\.(?:\d+\.)?[a-zA-Z0-9][^\r\n]*)", output)
    if not match or int(match[2]) < 3:
        raise RuntimeError("Godot 4.3 or later is required; on Windows use Godot's _console.exe.")
    return match[1].strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--godot", type=Path, help="already installed Godot 4 executable (_console.exe on Windows)")
    parser.add_argument("--ollama-url", default=DEFAULT_OLLAMA_URL, help="trusted local loopback Ollama URL")
    parser.add_argument("--visual", action="store_true", help="show the Godot game window during the playtest")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--model", help="installed local Ollama model to exercise via the desktop bridge")
    mode.add_argument("--engine-only", action="store_true", help="check the engine; do not contact a model")
    args = parser.parse_args()
    try:
        editor = _godot_editor(args.godot.absolute()) if args.godot else _discover_godot()
        if editor is None:
            raise RuntimeError("Choose an already installed Godot 4 executable with --godot.")
        with TemporaryDirectory(prefix="loomis-godot-acceptance-") as directory:
            workspace = Path(directory).resolve()
            env = isolated_env(workspace / "godot-profile")
            version = run_godot(editor, ["--headless", "--version"], env, "Godot version")
            detected = supported_version(version)
            print("Godot:", detected, flush=True)
            if args.engine_only:
                project = build_godot_parkour(EXAMPLE, workspace / "projects")
                game_smoke(editor, project, env, visual=args.visual)
                print("GODOT_ENGINE_ONLY_PASS: no model or native WebView exercised.")
            else:
                for project in model_revisions(workspace, args.model, args.ollama_url):
                    game_smoke(editor, project, env, visual=args.visual)
                print("LOOMIS_LOCAL_MODEL_GODOT_PASS: two revisions; native WebView not exercised.")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.exit(2, f"GameDev acceptance failed: {exc}\n")


if __name__ == "__main__":
    main()

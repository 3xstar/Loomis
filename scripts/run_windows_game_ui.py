"""Open a packaged Windows Loomis using a disposable account and a loopback model."""

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import gettempdir, mkdtemp

import jwt
if __package__:
    from .check_game_design_transport import _OWNER, _backend, _model_double, _seed
else:
    from check_game_design_transport import _OWNER, _backend, _model_double, _seed

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO))
from backend.release import PROFILE_FOLDER


def _detected_editors():
    # Probe the normal installation paths before sandboxing LOCALAPPDATA.
    # This only reads editor paths; no live account files or preferences.
    from desktop.game_dev import _discover_godot, _discover_studio

    result = {}
    for key, discover in (("godot_path", _discover_godot), ("studio_path", _discover_studio)):
        if editor := discover():
            result[key] = str(editor)
    return result


def _seed_test_session(profile, secret, editors):
    storage = profile / PROFILE_FOLDER
    now = datetime.now(timezone.utc)
    token = jwt.encode({"sub": str(_OWNER), "iat": now, "exp": now + timedelta(hours=4)}, secret, algorithm="HS256")
    # Synthetic local-only JWT. No keys, account files, or credentials from the user profile.
    (storage / "desktop_session.json").write_text(json.dumps({"access_token": token}), encoding="utf-8")
    settings = storage / "game-dev" / "accounts" / "account-10101" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps(editors), encoding="utf-8")


def _gui_environment(profile, certificate, secret):
    env_names = ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PATH", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA",
                 "COMSPEC", "USERNAME", "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS")
    environment = {key: os.environ[key] for key in env_names if key in os.environ}
    temporary = profile / "tmp"
    temporary.mkdir(exist_ok=True)
    environment.update(
        HOME=str(profile), USERPROFILE=str(profile), LOCALAPPDATA=str(profile), APPDATA=str(profile),
        TEMP=str(temporary), TMP=str(temporary), TMPDIR=str(temporary),
        WEBVIEW2_USER_DATA_FOLDER=str(profile / "WebView2"),
        SSL_CERT_FILE=str(certificate), SECRET_KEY=secret,
        LOOMIS_RELAY_URL="http://127.0.0.1:1", NO_PROXY="127.0.0.1,localhost",
        HF_HUB_OFFLINE="1", GIT_CONFIG_NOSYSTEM="1",
    )
    if profile.drive:
        environment["HOMEDRIVE"] = profile.drive
        environment["HOMEPATH"] = str(profile)[len(profile.drive):]
    return environment


def _editor_artifacts(profile):
    from desktop.game_dev import DesktopGameDev

    workspace = DesktopGameDev(profile / PROFILE_FOLDER / "game-dev/accounts/account-10101", select_file=None)
    records = workspace._recent()
    return {
        label: sorted(
            [{"game_id": row["game_id"], "revision_id": row["revision_id"], "title": row["title"],
              **({"kind": row["kind"]} if row.get("kind") else {}),
              **({"team": row["team"]} if row.get("team") else {})}
             for row in records if row["engine"] == engine],
            key=lambda row: (row["game_id"], row["revision_id"]),
        )
        for label, engine in (("godot", "godot4"), ("roblox", "roblox-studio"))
    }


def _new_qa_profile(local_appdata, temporary_root):
    """Keep test workspaces outside Temp, without touching the live Loomis profile."""
    if not local_appdata:
        raise RuntimeError("LOCALAPPDATA is required for persistent Windows QA files.")
    raw = Path(local_appdata)
    if not raw.is_absolute():
        raise RuntimeError("LOCALAPPDATA must be an absolute path.")
    root = raw.resolve(strict=True) / "Loomis-QA"
    temp = Path(temporary_root).resolve()
    if root.is_relative_to(temp) or root.resolve() != root:
        raise RuntimeError("Use a permanent LOCALAPPDATA path. Windows QA cannot store games in Temp or a redirected folder.")
    root.mkdir(exist_ok=True)
    return Path(mkdtemp(prefix="run-", dir=root))


def launch_qa_window(exe):
    if sys.platform != "win32":
        raise RuntimeError("The packaged WebView check requires Windows.")
    exe = exe.resolve(strict=True)
    if exe.name.lower() != "loomis.exe":
        raise RuntimeError("Select the isolated build's Loomis.exe.")
    editors = _detected_editors()
    profile = _new_qa_profile(os.environ.get("LOCALAPPDATA"), gettempdir())
    (profile / PROFILE_FOLDER).mkdir()
    secret = secrets.token_hex(32)
    storage = profile / PROFILE_FOLDER
    games_dir = storage / "game-dev" / "accounts" / "account-10101" / "workspaces"
    print(f"Папка тестовых игр по умолчанию: {games_dir}", flush=True)
    with _model_double(profile) as (model_url, cert, calls, probes):
        with _backend([exe, "--loomis-backend"], exe.parent, profile, cert, secret, source=False):
            _seed(storage / "loomis.db", model_url)
        _seed_test_session(profile, secret, editors)
        print("Open Games → Create game, choose an engine and select QA fixture. Close only the test Loomis window when finished.", flush=True)
        env = _gui_environment(profile, cert, secret)
        completed = subprocess.run([exe], cwd=exe.parent, env=env, check=False)
        if completed.returncode:
            raise RuntimeError(f"The test Loomis window exited with code {completed.returncode}.")
        print(f"Isolated window closed; local model calls={len(calls)}, local address checks={len(probes)}.", flush=True)
        return {"artifacts": _editor_artifacts(profile), "calls": list(calls), "probes": len(probes),
                "default_games_dir": str(games_dir)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve(strict=True)
    summary = launch_qa_window(args.exe)
    (output / "QA-GUI-RESULT.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()

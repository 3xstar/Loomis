"""Check fresh CI outputs without installing or publishing them."""

import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener
from zipfile import ZipFile


def check_backend(exe, profile):
    profile.mkdir()
    port_file = profile / "port"
    log = profile / "backend.log"
    system = {key: os.environ[key] for key in ("SYSTEMROOT", "PATH", "TEMP", "TMP")}
    env = dict(system, USERPROFILE=str(profile), LOCALAPPDATA=str(profile),
               APPDATA=str(profile), LOOMIS_DESKTOP_CHILD="1", LOOMIS_DESKTOP_EMBEDDED="1",
               LOOMIS_PORT="0", LOOMIS_DESKTOP_PORT_FILE=str(port_file),
               LOOMIS_DESKTOP_STDERR=str(log), LOOMIS_RELAY_URL="http://127.0.0.1:1",
               HF_HUB_OFFLINE="1", GIT_CONFIG_NOSYSTEM="1")
    http = build_opener(ProxyHandler({}))
    with subprocess.Popen([exe, "--loomis-backend"], cwd=exe.parent, env=env,
                          stdin=subprocess.PIPE) as server:
        try:
            deadline = time.monotonic() + 60
            while server.poll() is None and time.monotonic() < deadline:
                time.sleep(0.25)
                if not port_file.exists():
                    continue
                port = int(port_file.read_text(encoding="ascii"))
                try:
                    with http.open(f"http://127.0.0.1:{port}/health", timeout=2) as response:
                        health = json.load(response)
                except (URLError, TimeoutError):
                    continue
                if health != {"status": "ok", "active_work": False}:
                    raise RuntimeError(f"Unexpected health response {health}")
                if not (profile / "Loomis/loomis.db").is_file():
                    raise RuntimeError("Missing test profile database")
                return
            raise RuntimeError(log.read_text(errors="replace") if log.exists() else "Backend unavailable")
        finally:
            server.stdin.close()
            try:
                server.wait(timeout=15)
            except subprocess.TimeoutExpired:
                server.kill()
                raise


def assert_no_private_config(package):
    blocked = {".env", "loomis_relay_secret"}
    if any(entry.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].casefold() in blocked
           for entry in package.namelist()):
        raise RuntimeError("Private configuration found in the portable package")


def assert_game_templates(package):
    root = "Loomis/_internal/worker/gamedev/godot_runtime/"
    required = {root + template for template in ("parkour.gd", "player.gd", "smoke_test.gd")}
    required.add("Loomis/_internal/worker/gamedev/roblox_runtime/parkour.server.luau")
    contents = {entry.filename.replace("\\", "/"): entry.file_size for entry in package.infolist()}
    missing = sorted(entry for entry in required if not contents.get(entry))
    if missing:
        raise RuntimeError(f"Missing GameDev templates in portable package: {', '.join(missing)}")


def main():
    release = Path("release")
    installer, = release.glob("Loomis-Setup-v*.exe")
    with installer.open("rb") as stream:
        if stream.read(2) != b"MZ":
            raise RuntimeError("Invalid installer header")
    version = installer.stem.removeprefix("Loomis-Setup-")
    archive = release / f"Loomis-{version}-win64-portable.zip"
    with TemporaryDirectory() as directory:
        root = Path(directory)
        with ZipFile(archive) as package:
            assert_no_private_config(package)
            assert_game_templates(package)
            package.extractall(root)
        check_backend(root / "Loomis/Loomis.exe", root / "profile")


if __name__ == "__main__":
    main()

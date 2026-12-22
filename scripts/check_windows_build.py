"""Check fresh CI outputs without installing or publishing them."""

import argparse
from hashlib import file_digest
from pathlib import Path, PurePosixPath
import stat
from tempfile import TemporaryDirectory
from zipfile import ZipFile

if __package__:
    from .check_game_design_transport import check_game_design_transport
else:
    from check_game_design_transport import check_game_design_transport


TOUR_DIR = Path(__file__).resolve().parents[1] / "desktop/ui/tour"
TOUR_CLIPS = ("1", "1-home", "2", "2-home", "2-game", "2-game-home", "3", "3-game",
              "4", "5", "5-game", "6", "6-home", "6-game")


def assert_same_asset(package, entries, source, relative):
    if not source.is_file() or not source.stat().st_size:
        raise RuntimeError(f"Missing or empty UI source: {relative}")
    entry = entries.get("Loomis/_internal/desktop/ui/" + relative)
    if entry is None or entry.file_size != source.stat().st_size:
        raise RuntimeError(f"Missing or wrong size in portable UI: {relative}")
    with package.open(entry) as actual, source.open("rb") as expected:
        if file_digest(actual, "sha256").digest() != file_digest(expected, "sha256").digest():
            raise RuntimeError(f"Portable UI differs from source: {relative}")


def assert_tour_media(package, *, full_ui=False):
    """Check all routes even if an asset was lost before packaging."""
    entries = {item.filename.replace("\\", "/"): item for item in package.infolist()}
    for language in ("ru", "en"):
        for clip in TOUR_CLIPS:
            for ext in ("webm", "webp"):
                name = f"{language}-{clip}.{ext}"
                assert_same_asset(package, entries, TOUR_DIR / name, "tour/" + name)
    if full_ui:
        for path in TOUR_DIR.parent.rglob("*"):
            if path.is_file() and TOUR_DIR not in path.parents:
                assert_same_asset(package, entries, path, path.relative_to(TOUR_DIR.parent).as_posix())


def assert_no_private_config(package):
    blocked = {".env", "loomis_relay_secret", ".secret_key", ".github-token-key", ".git",
               "desktop_session.json", "desktop_preferences.json", "relay_cache.json", "loomis.db"}
    for entry in package.namelist():
        parts = entry.replace("\\", "/").casefold().rstrip("/").split("/")
        name = parts[-1]
        if (blocked.intersection(parts) or name.startswith("loomis.db-")
                or (name.startswith(".env.") and name != ".env.example")):
            raise RuntimeError("Private configuration found in the portable package")


def assert_game_templates(package):
    root = "Loomis/_internal/worker/gamedev/godot_runtime/"
    required = {root + template for template in ("parkour.gd", "player.gd", "smoke_test.gd", "collection.gd", "world.gd")}
    required.update("Loomis/_internal/worker/gamedev/roblox_runtime/" + name
                    for name in ("parkour.server.luau", "collection.server.luau", "collection.client.luau", "side.client.luau"))
    required.update("Loomis/_internal/worker/gamedev/native_runtime/" + name
                    for name in ("Arcade.inc", "World.inc", "World.cpp.inc", "World.cs.inc", "Loomis.shader",
                                 "LoomisGame.cs", "Loomis.unity", "LoomisMode.cpp", "LoomisMode.h"))
    required.update(f"Loomis/_internal/desktop/ui/engines/{engine}.svg"
                    for engine in ("godot", "roblox", "unity", "unreal"))
    contents = {entry.filename.replace("\\", "/"): entry.file_size for entry in package.infolist()}
    missing = sorted(entry for entry in required if not contents.get(entry))
    if missing:
        raise RuntimeError(f"Missing GameDev templates in portable package: {', '.join(missing)}")


def assert_webview_runtime(package):
    entries = {item.filename.replace("\\", "/"): item.file_size for item in package.infolist()}
    for name in ("msedgewebview2.exe", "msedge.dll", "icudtl.dat", "resources.pak"):
        if not entries.get("Loomis/_internal/WebView2/" + name):
            raise RuntimeError(f"Incomplete WebView2 runtime: {name}")


def assert_direct_package_members(package):
    """Only accept the portable package's single directory, without redirects or aliases."""
    names = set()
    for entry in package.infolist():
        name = entry.filename.replace("\\", "/").rstrip("/")
        path = PurePosixPath(name)
        parts = name.split("/")
        if (path.is_absolute() or parts[0] != "Loomis"
                or any(not part or part in {".", ".."} or ":" in part for part in parts)
                or stat.S_ISLNK(entry.external_attr >> 16)):
            raise RuntimeError("The portable package contains an invalid entry.")
        key = name.casefold()
        if key in names:
            raise RuntimeError("The portable package contains duplicate paths.")
        names.add(key)


def locate_packages(portable=None, installer=None, *, release=None):
    if portable is None and installer is None:
        candidates = sorted((release or Path("release")).glob("Loomis-Setup-v*.exe"))
        if len(candidates) != 1:
            raise RuntimeError("Specify --portable or leave exactly one installer in release.")
        [installer] = candidates
    if installer is not None:
        with installer.open("rb") as stream:
            if stream.read(2) != b"MZ":
                raise RuntimeError("Invalid installer header")
    if portable is None:
        if not installer.stem.startswith("Loomis-Setup-v"):
            raise RuntimeError("Specify --portable when using a renamed installer.")
        version = installer.stem.removeprefix("Loomis-Setup-")
        portable = installer.parent / f"Loomis-{version}-win64-portable.zip"
    return portable


def check_portable(archive):
    with TemporaryDirectory(prefix="loomis-portable-qa-") as directory:
        root = Path(directory)
        with ZipFile(archive) as package:
            assert_direct_package_members(package)
            assert_no_private_config(package)
            assert_game_templates(package)
            assert_webview_runtime(package)
            assert_tour_media(package, full_ui=True)
            package.extractall(root)
        exe = root / "Loomis/Loomis.exe"
        with exe.open("rb") as stream:
            if stream.read(2) != b"MZ":
                raise RuntimeError("Invalid portable executable header")
        check_game_design_transport([exe, "--loomis-backend"], exe.parent, root / "profile")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--portable", type=Path, help="Explicit path to the portable ZIP")
    parser.add_argument("--installer", type=Path, help="Optional installer to check without running it")
    parser.add_argument("--tour-only", action="store_true",
                        help="Check packaged tour against this checkout without extracting or launching it")
    arguments = parser.parse_args(argv)
    archive = locate_packages(arguments.portable, arguments.installer)
    if arguments.tour_only:
        with ZipFile(archive) as package:
            assert_direct_package_members(package)
            assert_no_private_config(package)
            assert_tour_media(package)
        print(f"Tour OK: {len(TOUR_CLIPS) * 2} videos and matching posters")
        return
    check_portable(archive)


if __name__ == "__main__":
    main()

"""Check fresh CI outputs without installing or publishing them."""

import argparse
from pathlib import Path, PurePosixPath
import stat
from tempfile import TemporaryDirectory
from zipfile import ZipFile

if __package__:
    from .check_game_design_transport import check_game_design_transport
else:
    from check_game_design_transport import check_game_design_transport


def assert_no_private_config(package):
    blocked = {".env", "loomis_relay_secret"}
    if any(entry.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].casefold() in blocked
           for entry in package.namelist()):
        raise RuntimeError("Private configuration found in the portable package")


def assert_game_templates(package):
    root = "Loomis/_internal/worker/gamedev/godot_runtime/"
    required = {root + template for template in ("parkour.gd", "player.gd", "smoke_test.gd", "collection.gd")}
    required.update("Loomis/_internal/worker/gamedev/roblox_runtime/" + name
                    for name in ("parkour.server.luau", "collection.server.luau", "collection.client.luau"))
    required.update(f"Loomis/_internal/desktop/ui/engines/{engine}.svg"
                    for engine in ("godot", "roblox", "unity", "unreal"))
    contents = {entry.filename.replace("\\", "/"): entry.file_size for entry in package.infolist()}
    missing = sorted(entry for entry in required if not contents.get(entry))
    if missing:
        raise RuntimeError(f"Missing GameDev templates in portable package: {', '.join(missing)}")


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
    arguments = parser.parse_args(argv)
    check_portable(locate_packages(arguments.portable, arguments.installer))


if __name__ == "__main__":
    main()

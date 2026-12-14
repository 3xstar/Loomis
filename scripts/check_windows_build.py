"""Check fresh CI outputs without installing or publishing them."""

from pathlib import Path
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
        exe = root / "Loomis/Loomis.exe"
        check_game_design_transport([exe, "--loomis-backend"], exe.parent, root / "profile")


if __name__ == "__main__":
    main()

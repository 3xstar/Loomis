"""QA smoke test using only a newly created temporary workspace and files."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from desktop.game_dev import DesktopGameDev


def main():
    with TemporaryDirectory(prefix="Loomis-Delete-QA-") as directory:
        root = Path(directory).resolve()
        neighbor = root / "keep.txt"
        neighbor.write_bytes(b"keep")
        games = DesktopGameDev(root / "profile", select_file=None)
        with patch.object(games, "editor_environment", return_value={"found": True}):
            created = games.create_workspace("Проверка удаления", "godot4", [])
        game_id = created["workspace"]["game_id"]
        folder = Path(created["folder_path"])
        nested = folder / "materials" / "assets"
        nested.mkdir(parents=True)
        (nested / "игра.txt").write_bytes(b"disposable")
        info = games.workspace_action(game_id, "delete_info")
        if not info.get("can_delete_files") or info.get("folder_path") != str(folder):
            raise RuntimeError("Unable to confirm the temporary game folder")
        result = games.workspace_action(game_id, "delete", delete_files=True, delete_token=info["delete_token"])
        if (result != {"ok": True, "files_deleted": True} or folder.exists()
                or games.catalog()["workspaces"] or neighbor.read_bytes() != b"keep"):
            raise RuntimeError("Temporary game folder was not removed correctly")


if __name__ == "__main__":
    main()

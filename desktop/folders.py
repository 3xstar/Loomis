"""Open an already validated folder from the visible desktop process."""

import os
from pathlib import Path


def open_in_explorer(folder: Path) -> None:
    # Let the active desktop process ask the shell to reveal this directory.
    os.startfile(str(folder))

"""Small top-down rooms, with a data-only layout and a verified route."""
import json
from collections import deque
from dataclasses import dataclass
from unicodedata import category

from .spec import GameSpecError, MAX_SPEC_BYTES, _name, _pairs

COLLECTION = "collection"
COLS, ROWS = 20, 12
FIELDS = ("title", "grid")


@dataclass(frozen=True)
class CollectionSpec:
    game_id: str
    title: str
    grid: tuple[str, ...]

    def editable(self):
        return {"title": self.title, "grid": list(self.grid)}

    def json_value(self):
        return {"version": 1, "game_id": self.game_id, "kind": COLLECTION, **self.editable()}


def collection_spec(game_id, data):
    if not isinstance(data, dict) or set(data) != set(FIELDS):
        raise GameSpecError("A collection room requires exactly title and grid.")
    title, grid = data["title"], data["grid"]
    if (not isinstance(title, str) or not 1 <= len(title.strip()) <= 80
            or any(category(char).startswith("C") or category(char) in {"Zl", "Zp"} for char in title)):
        raise GameSpecError("A collection room needs a printable, single-line title.")
    if not isinstance(grid, list) or len(grid) != ROWS or any(
        not isinstance(row, str) or len(row) != COLS or set(row) - set("#.PCE") for row in grid
    ):
        raise GameSpecError("Expected 12 rows of 20 cells using only # . P C E.")
    if grid[0] != "#" * COLS or grid[-1] != "#" * COLS or any(row[0] != "#" or row[-1] != "#" for row in grid):
        raise GameSpecError("The room must have a wall border.")
    cells = {(x, y): cell for y, row in enumerate(grid) for x, cell in enumerate(row) if cell != "#"}
    start = [pos for pos, cell in cells.items() if cell == "P"]
    exit_cell = [pos for pos, cell in cells.items() if cell == "E"]
    collectibles = {pos for pos, cell in cells.items() if cell == "C"}
    if len(start) != 1 or len(exit_cell) != 1 or not 1 <= len(collectibles) <= 16:
        raise GameSpecError("Use one player spawn, one exit and 1–16 collectible cells.")
    seen = {start[0]}
    frontier = deque(start)
    while frontier:
        x, y = frontier.popleft()
        for adjacent in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
            if adjacent in cells and adjacent not in seen:
                seen.add(adjacent)
                frontier.append(adjacent)
    if not (collectibles | set(exit_cell)) <= seen:
        raise GameSpecError("The exit and every collectible must be reachable from the spawn.")
    return CollectionSpec(_name(game_id, "game_id"), title.strip(), tuple(grid))


def read_collection(raw):
    if not 1 <= len(raw) <= MAX_SPEC_BYTES:
        raise GameSpecError("The collection room exceeds the spec limit.")
    try:
        data = json.loads(raw, object_pairs_hook=_pairs)
    except (ValueError, RecursionError):
        raise GameSpecError("Invalid collection-room JSON.") from None
    if (not isinstance(data, dict) or set(data) != {*FIELDS, "kind", "version", "game_id"}
            or type(data["version"]) is not int or data["version"] != 1 or data["kind"] != COLLECTION):
        raise GameSpecError("Invalid collection-room format.")
    return collection_spec(data["game_id"], {key: data[key] for key in FIELDS})

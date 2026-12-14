"""The version-one data contract: a bounded, single-screen parkour level."""

import json
import re
import wave
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from PIL import Image

WORLD_W = 960
WORLD_H = 540
MAX_SPEC_BYTES = 32 * 1024
MAX_ASSET_BYTES = 4 * 1024 * 1024
ID = re.compile(r"[a-z][a-z0-9-]{0,47}\Z")
DEVICE_NAME = re.compile(r"(?i)(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?\Z")
ASSET_PATHS = {"background": ("background.png", ".png"), "checkpoint_sound": ("checkpoint.wav", ".wav")}
REQUIRED = {
    "version", "title", "game_id", "platforms", "start_platform",
    "checkpoint_platform", "finish_platform", "hazards",
}


class GameSpecError(ValueError):
    """The input game specification or material cannot be built."""


@dataclass(frozen=True)
class Rect:
    id: str
    x: int
    y: int
    width: int
    height: int

    @property
    def right(self):
        return self.x + self.width

    @property
    def bottom(self):
        return self.y + self.height

    @property
    def center_x(self):
        return self.x + self.width / 2

    def overlaps(self, other):
        return (self.x < other.right and self.right > other.x
                and self.y < other.bottom and self.bottom > other.y)

    def json_value(self):
        return {key: getattr(self, key) for key in ("id", "x", "y", "width", "height")}


@dataclass(frozen=True)
class GameSpec:
    game_id: str
    title: str
    platforms: tuple[Rect, ...]
    checkpoint_index: int
    hazards: tuple[Rect, ...]
    assets: tuple[tuple[str, str], ...]

    def json_value(self):
        data = {
            "version": 1,
            "game_id": self.game_id,
            "title": self.title,
            "platforms": [part.json_value() for part in self.platforms],
            "start_platform": self.platforms[0].id,
            "checkpoint_platform": self.platforms[self.checkpoint_index].id,
            "finish_platform": self.platforms[-1].id,
            "hazards": [part.json_value() for part in self.hazards],
        }
        if self.assets:
            data["assets"] = {role: ASSET_PATHS[role][0] for role, _ in self.assets}
        return data


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise GameSpecError("Duplicate JSON fields are not supported.")
        result[key] = value
    return result


def _read_file(path, limit, label):
    if path.is_symlink() or not path.is_file():
        raise GameSpecError(f"{label} must be a regular file, not a link.")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if not data or len(data) > limit:
        raise GameSpecError(f"{label} must be between 1 and {limit} bytes.")
    return data


def _name(value, label):
    if not isinstance(value, str) or not ID.fullmatch(value) or DEVICE_NAME.fullmatch(value):
        raise GameSpecError(f"{label} must start with a lowercase ASCII letter and contain only "
                            "lowercase ASCII letters, digits or hyphens (up to 48 characters).")
    return value


def _rects(items, label, *, minimum, maximum):
    if not isinstance(items, list) or not minimum <= len(items) <= maximum:
        raise GameSpecError(f"{label} must have between {minimum} and {maximum} entries.")
    rects = []
    for index, value in enumerate(items):
        where = f"{label}[{index}]"
        if not isinstance(value, dict) or set(value) != {"id", "x", "y", "width", "height"}:
            raise GameSpecError(f"{where} requires id, x, y, width and height.")
        name = _name(value["id"], where + ".id")
        bounds = [value[key] for key in ("x", "y", "width", "height")]
        if not all(type(number) is int for number in bounds):
            raise GameSpecError(f"{where} coordinates and size must be integers.")
        rect = Rect(name, *bounds)
        if not (0 <= rect.x < WORLD_W and 0 <= rect.y < WORLD_H
                and 0 < rect.width and rect.right <= WORLD_W
                and 0 < rect.height and rect.bottom <= WORLD_H):
            raise GameSpecError(f"{where} must fit inside the {WORLD_W}×{WORLD_H} playfield.")
        rects.append(rect)
    return tuple(rects)


def _asset_name(name, extension):
    if (not isinstance(name, str) or not 1 <= len(name) <= 120
            or not name.isprintable() or name != name.strip()
            or any(char in name for char in '<>:"/\\|?*')
            or DEVICE_NAME.fullmatch(name) or Path(name).suffix.lower() != extension):
        raise GameSpecError(f"An asset must be a local {extension} filename next to the spec (no paths).")
    return name


def load_spec(path: Path) -> GameSpec:
    return parse_spec(_read_file(path, MAX_SPEC_BYTES, "GameSpec"))


def parse_spec(raw: bytes) -> GameSpec:
    """Apply the same data contract to files and generated specs."""
    if not raw or len(raw) > MAX_SPEC_BYTES:
        raise GameSpecError(f"GameSpec must be between 1 and {MAX_SPEC_BYTES} bytes.")
    try:
        obj = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_pairs)
    except (ValueError, RecursionError) as exc:
        if isinstance(exc, GameSpecError):
            raise
        raise GameSpecError("GameSpec must be UTF-8 JSON.") from exc
    if not isinstance(obj, dict) or REQUIRED - obj.keys() or obj.keys() - REQUIRED - {"assets"}:
        raise GameSpecError("GameSpec must contain version, game_id, title, platforms, start_platform, "
                            "checkpoint_platform, finish_platform, hazards, and optionally assets.")
    if type(obj["version"]) is not int or obj["version"] != 1:
        raise GameSpecError("Only GameSpec version 1 is supported.")
    game_id = _name(obj["game_id"], "game_id")
    title = obj["title"]
    if not isinstance(title, str) or not 1 <= len(title.strip()) <= 80 or not title.isprintable():
        raise GameSpecError("title must be 1–80 printable characters on one line.")
    platforms = _rects(obj["platforms"], "platforms", minimum=3, maximum=8)
    hazards = _rects(obj["hazards"], "hazards", minimum=0, maximum=12)
    if len({r.id for r in platforms + hazards}) != len(platforms) + len(hazards):
        raise GameSpecError("Platform and hazard IDs must be unique.")
    ids = [platform.id for platform in platforms]
    if (obj["start_platform"] != ids[0] or obj["finish_platform"] != ids[-1]
            or obj["checkpoint_platform"] not in ids[1:-1]):
        raise GameSpecError("Use the first platform for start, the last for finish, and an interior one for checkpoint.")
    for platform in platforms:
        if not (16 <= platform.x and platform.right <= WORLD_W - 16
                and 100 <= platform.y <= 470 and platform.bottom <= 500
                and platform.width >= 64 and 10 <= platform.height <= 40):
            raise GameSpecError("Platforms require a 16 px side margin, top y=100–470, bottom ≤500, "
                                "width ≥64 and height 10–40.")
    for left, right in zip(platforms, platforms[1:]):
        if not (44 <= right.x - left.right <= 125 and abs(right.y - left.y) <= 65):
            raise GameSpecError("Order platforms left to right with 44–125 px gaps and at most 65 px height changes.")
    for index, hazard in enumerate(hazards):
        if hazard.y < max(platform.bottom for platform in platforms):
            raise GameSpecError("Hazards must be below all platforms.")
        if any(hazard.overlaps(other) for other in hazards[:index]):
            raise GameSpecError("Hazards cannot overlap.")
    assets = obj.get("assets", {})
    if not isinstance(assets, dict) or assets.keys() - ASSET_PATHS.keys():
        raise GameSpecError("assets supports only background (PNG) and checkpoint_sound (PCM WAV).")
    names = tuple((role, _asset_name(assets[role], extension))
                  for role, (_, extension) in ASSET_PATHS.items() if role in assets)
    return GameSpec(game_id, title.strip(), platforms, ids.index(obj["checkpoint_platform"]), hazards, names)


def _valid_background(data):
    try:
        with Image.open(BytesIO(data), formats=["PNG"]) as image:
            if (max(image.size) > 2048 or min(image.size) < 1
                    or getattr(image, "is_animated", False)):
                return False
            image.load()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return False
    return True


def _valid_sound(data):
    try:
        with wave.open(BytesIO(data), "rb") as audio:
            if (audio.getnchannels() not in (1, 2) or audio.getsampwidth() not in (1, 2)
                    or not 8000 <= audio.getframerate() <= 48000
                    or not 1 <= audio.getnframes() <= 15 * audio.getframerate()):
                return False
            expected = audio.getnframes() * audio.getnchannels() * audio.getsampwidth()
            return len(audio.readframes(audio.getnframes())) == expected
    except (wave.Error, EOFError, ValueError):
        return False


def load_asset(role, path):
    """Validate a user-selected material by its fixed purpose and content."""
    _, extension = ASSET_PATHS[role]
    if path.suffix.lower() != extension:
        raise GameSpecError(f"{role} must use a {extension} file.")
    data = _read_file(path, MAX_ASSET_BYTES, role)
    check = _valid_background if role == "background" else _valid_sound
    if not check(data):
        requirement = ("a still PNG at most 2048×2048"
                       if role == "background" else "mono/stereo 8/16-bit PCM WAV up to 15 seconds")
        raise GameSpecError(f"{role} must be {requirement}.")
    return data


def load_assets(spec, parent):
    """Load only validated, direct siblings of the input JSON and no more than 4 MiB each."""
    data_by_role = {}
    for role, filename in spec.assets:
        path = parent / filename
        if path.resolve(strict=False).parent != parent:
            raise GameSpecError("Asset paths must stay next to the spec.")
        data_by_role[role] = load_asset(role, path)
    return data_by_role

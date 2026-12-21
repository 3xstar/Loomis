"""Emit an editable Roblox XML place from the bounded parkour GameSpec.

This adapter writes an artifact only. It never runs Studio, executes the course
script, invokes a model, publishes a place, or uploads user materials.
"""

import hashlib
import itertools
import json
import os
import tempfile
from pathlib import Path
from uuid import uuid4
from xml.etree import ElementTree as ET

from .collection import COLLECTION, COLS, ROWS, CollectionSpec
from .spec import ASSET_PATHS, WORLD_H, WORLD_W, GameSpecError, _read_file, load_assets, load_spec


_RUNTIME = Path(__file__).with_name("roblox_runtime") / "parkour.server.luau"
_PLACE = "parkour.rbxlx"
_SCALE = 0.05  # One stud for each 20 pixels in the shared level coordinates.
_DEPTH = 10
_IDENTITY = (1, 0, 0, 0, 1, 0, 0, 0, 1)
_FACE_RIGHT = (0, 0, -1, 0, 1, 0, 1, 0, 0)
_NAVY = 0x456183
_START = 0x68D8F6
_CHECKPOINT = 0x76FFD5
_FINISH = 0xFFCF75
_HAZARD = 0xE04966


def _text(parent, tag, value, **attributes):
    node = ET.SubElement(parent, tag, attributes)
    node.text = _number(value)
    return node


def _number(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return format(value, ".8g")
    return str(value)


class _Place:
    """Small writer for the fixed set of Roblox v4 serialized properties used here."""

    def __init__(self):
        self.root = ET.Element("roblox", version="4")
        self.ids = itertools.count(1)
        _text(self.root, "External", "null")
        _text(self.root, "External", "nil")

    def item(self, parent, kind, name):
        node = ET.SubElement(parent, "Item", {"class": kind, "referent": f"RBX{next(self.ids)}"})
        props = ET.SubElement(node, "Properties")
        _text(props, "string", name, name="Name")
        return node, props

    @staticmethod
    def prop(parent, tag, name, value):
        return _text(parent, tag, value, name=name)

    @staticmethod
    def fields(parent, tag, name, keys, values):
        node = ET.SubElement(parent, tag, name=name)
        for key, value in zip(keys, values, strict=True):
            _text(node, key, value)

    def part(self, parent, kind, name, center, size, color, *, collide, touch,
             transparency=0.0, rotation=_IDENTITY):
        node, props = self.item(parent, kind, name)
        for key, flag in (
            ("Anchored", True), ("CanCollide", collide), ("CanTouch", touch),
            ("CanQuery", collide), ("CastShadow", transparency < 1),
        ):
            self.prop(props, "bool", key, flag)
        self.prop(props, "float", "Transparency", transparency)
        self.prop(props, "Color3uint8", "Color3uint8", 0xFF000000 | color)
        # Roblox serializes BasePart.Size as lower-case "size".
        self.fields(props, "Vector3", "size", ("X", "Y", "Z"), size)
        self.fields(props, "CoordinateFrame", "CFrame",
                    ("X", "Y", "Z", "R00", "R01", "R02", "R10", "R11", "R12", "R20", "R21", "R22"),
                    (*center, *rotation))
        return node, props

    def sign(self, marker, caption):
        gui, props = self.item(marker, "BillboardGui", "Sign")
        self.prop(props, "bool", "AlwaysOnTop", True)
        self.prop(props, "float", "MaxDistance", 70)
        self.fields(props, "UDim2", "Size", ("XS", "XO", "YS", "YO"), (0, 138, 0, 25))
        self.fields(props, "Vector3", "StudsOffsetWorldSpace", ("X", "Y", "Z"), (0, 3, 0))
        _, label = self.item(gui, "TextLabel", "Caption")
        self.fields(label, "UDim2", "Size", ("XS", "XO", "YS", "YO"), (1, 0, 1, 0))
        self.fields(label, "Color3", "BackgroundColor3", ("R", "G", "B"), (0.06, 0.09, 0.15))
        self.fields(label, "Color3", "TextColor3", ("R", "G", "B"), (0.96, 0.98, 1))
        self.prop(label, "float", "BackgroundTransparency", 0.2)
        self.prop(label, "bool", "TextScaled", True)
        self.prop(label, "string", "Text", caption)

    def bytes(self):
        ET.indent(self.root, space="  ")
        return ET.tostring(self.root, encoding="utf-8", xml_declaration=True) + b"\n"


def _platform_center(rect):
    return ((rect.center_x - WORLD_W / 2) * _SCALE,
            (WORLD_H - rect.y - rect.height / 2) * _SCALE, 0)


def _marker_position(rect, height):
    return ((rect.center_x - WORLD_W / 2) * _SCALE,
            (WORLD_H - rect.y) * _SCALE + height / 2, 0)


def _place_bytes(spec, runtime, flat=False):
    place = _Place()
    workspace, props = place.item(place.root, "Workspace", "Workspace")
    place.prop(props, "float", "Gravity", 196.2)
    place.prop(props, "float", "FallenPartsDestroyHeight", -45)
    course, _ = place.item(workspace, "Model", "LoomisParkour")
    _, title = place.item(course, "StringValue", "CourseTitle")
    place.prop(title, "string", "Value", spec.title)
    platforms, _ = place.item(course, "Folder", "Platforms")
    hazards, _ = place.item(course, "Folder", "Hazards")

    for index, rect in enumerate(spec.platforms):
        color = (_START if index == 0 else _FINISH if index == len(spec.platforms) - 1
                 else _CHECKPOINT if index == spec.checkpoint_index else _NAVY)
        place.part(platforms, "Part", rect.id, _platform_center(rect),
                   (rect.width * _SCALE, rect.height * _SCALE, _DEPTH), color,
                   collide=True, touch=False)
    for rect in spec.hazards:
        place.part(hazards, "Part", rect.id, _platform_center(rect),
                   (rect.width * _SCALE, rect.height * _SCALE, _DEPTH + 8), _HAZARD,
                   collide=False, touch=True, transparency=0.42)
    # This separate invisible catch plane also handles a brief with no hazard rectangles.
    place.part(hazards, "Part", "FallGuard", (0, -7, 0), (100, 1, 44), _HAZARD,
               collide=False, touch=True, transparency=1)

    start, properties = place.part(
        course, "SpawnLocation", "Start", _marker_position(spec.platforms[0], 0.2),
        (2.8, 0.2, 2.8), _START, collide=False, touch=False, rotation=_FACE_RIGHT,
    )
    for name in ("Enabled", "Neutral"):
        place.prop(properties, "bool", name, True)
    place.prop(properties, "bool", "AllowTeamChangeOnTouch", False)
    place.prop(properties, "int", "Duration", 0)
    place.sign(start, "START")

    _, checkpoint_spawn = place.part(
        course, "SpawnLocation", "CheckpointSpawn",
        _marker_position(spec.platforms[spec.checkpoint_index], 0.2),
        (2.8, 0.2, 2.8), _CHECKPOINT, collide=False, touch=False, transparency=1,
        rotation=_FACE_RIGHT,
    )
    place.prop(checkpoint_spawn, "bool", "Enabled", True)
    place.prop(checkpoint_spawn, "bool", "Neutral", True)
    place.prop(checkpoint_spawn, "bool", "AllowTeamChangeOnTouch", False)
    place.prop(checkpoint_spawn, "int", "Duration", 0)

    for name, rect, caption, color in (
        ("Checkpoint", spec.platforms[spec.checkpoint_index], "CHECKPOINT", _CHECKPOINT),
        ("Finish", spec.platforms[-1], "FINISH", _FINISH),
    ):
        marker, _ = place.part(course, "Part", name, _marker_position(rect, 4),
                               (min(3, rect.width * _SCALE), 4, _DEPTH), color,
                               collide=False, touch=True, transparency=0.83)
        place.sign(marker, caption)

    _, player = place.item(place.root, "StarterPlayer", "StarterPlayer")
    place.prop(player, "bool", "CharacterUseJumpPower", True)
    place.prop(player, "float", "CharacterJumpPower", 58)
    place.prop(player, "float", "CharacterWalkSpeed", 16)

    if flat:
        for z in (-2.5, 2.5):
            place.part(course, "Part", "LaneWall", (0, 16, z), (100, 90, 1), _NAVY,
                       collide=True, touch=False, transparency=1)
        scripts, _ = place.item(player, "StarterPlayerScripts", "StarterPlayerScripts")
        _, camera = place.item(scripts, "LocalScript", "LoomisSide")
        place.prop(camera, "ProtectedString", "Source", _RUNTIME.with_name("side.client.luau").read_text(encoding="utf-8"))
    server, _ = place.item(place.root, "ServerScriptService", "ServerScriptService")
    _, logic = place.item(server, "Script", "LoomisParkourRules")
    place.prop(logic, "bool", "Disabled", False)
    place.prop(logic, "ProtectedString", "Source", runtime)
    return place.bytes()



def _collection_place(spec, flat=False):
    place = _Place()
    workspace, props = place.item(place.root, "Workspace", "Workspace")
    place.prop(props, "bool", "StreamingEnabled", False)
    room, _ = place.item(workspace, "Model", "LoomisCollection")
    _, title = place.item(room, "StringValue", "RoomTitle")
    place.prop(title, "string", "Value", spec.title)
    walls, _ = place.item(room, "Folder", "Walls")
    collectibles, _ = place.item(room, "Folder", "Collectibles")
    cell = 6
    place.part(room, "Part", "Floor", (0, -0.5, 0), (COLS * cell, 1, ROWS * cell), 0x172538,
               collide=True, touch=False)
    for y, row in enumerate(spec.grid):
        for x, tile in enumerate(row):
            px = (x + 0.5 - COLS / 2) * cell
            pz = (y + 0.5 - ROWS / 2) * cell
            if tile == "#":
                place.part(walls, "Part", f"Wall{x}-{y}", (px, 4, pz), (cell, 8, cell),
                           _NAVY, collide=True, touch=False)
            elif tile == "C":
                place.part(collectibles, "Part", f"Item{x}_{y}", (px, 1.6, pz), (2, 2.8, 2),
                           _FINISH, collide=False, touch=True)
            elif tile == "E":
                trigger, _ = place.part(room, "Part", "Exit", (px, 1, pz), (4.4, 2, 4.4),
                                        _CHECKPOINT, collide=False, touch=True, transparency=0.25)
                place.sign(trigger, "EXIT")
            elif tile == "P":
                _, spawn = place.part(room, "SpawnLocation", "Start", (px, 0.1, pz), (3, 0.2, 3),
                                      _START, collide=False, touch=False, transparency=1)
                place.prop(spawn, "bool", "Enabled", True)
                place.prop(spawn, "bool", "Neutral", True)
                place.prop(spawn, "int", "Duration", 0)
    server, _ = place.item(place.root, "ServerScriptService", "ServerScriptService")
    player, settings = place.item(place.root, "StarterPlayer", "StarterPlayer")
    place.prop(settings, "bool", "CharacterUseJumpPower", True)
    place.prop(settings, "float", "CharacterJumpPower", 0)
    place.prop(settings, "float", "CharacterJumpHeight", 0)
    locals_, _ = place.item(player, "StarterPlayerScripts", "StarterPlayerScripts")
    for folder, kind, suffix in ((server, "Script", "server"), (locals_, "LocalScript", "client")):
        _, logic = place.item(folder, kind, "LoomisCollection")
        place.prop(logic, "bool", "Disabled", False)
        path = _RUNTIME.with_name(f"collection.{suffix}.luau")
        script = path.read_text(encoding="utf-8")
        if flat and suffix == "client":
            script = script.replace("local flatView = false", "local flatView = true")
        place.prop(logic, "ProtectedString", "Source", script)
    return place.bytes()


def _direct_child(parent, name):
    child = parent / name
    # A revision must never be redirected by a game-folder symlink or junction.
    if child.parent != parent or child == parent or child.is_symlink() or child.resolve(strict=False) != child:
        raise GameSpecError("The Roblox build directory cannot be a symbolic link or junction.")
    child.mkdir(exist_ok=True)
    return child


def build_roblox_parkour(spec_path: Path | str, output_root: Path | str) -> Path:
    """Build a local .rbxlx in a fresh revision, keeping selected media source-only."""
    path = Path(spec_path)
    spec = load_spec(path)
    assets = load_assets(spec, path.parent.resolve(strict=True))
    return _build_roblox_spec(spec, assets, output_root)


def _build_roblox_spec(spec, assets, output_root, *, request_id=None, series_name=None, dimension=None):
    """Build a direct revision for a saved design; standalone exports keep the old layout."""
    collection = isinstance(spec, CollectionSpec)
    filename = "collection.rbxlx" if collection else _PLACE
    flat = dimension == "2D"
    artifact = _collection_place(spec, flat) if collection else _place_bytes(spec, _RUNTIME.read_text(encoding="utf-8"), flat)
    canonical_spec = (json.dumps(spec.json_value(), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    input_hash = hashlib.sha256(canonical_spec)
    for role, value in assets.items():
        input_hash.update(role.encode("ascii") + b"\0" + hashlib.sha256(value).digest())

    root = Path(output_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    engine_root = root if request_id is not None else _direct_child(root, "roblox")
    series = _direct_child(engine_root, series_name if series_name is not None else spec.game_id)
    revision = "rev-" + (uuid4().hex if request_id is None else request_id.hex)[:16]
    target = series / revision
    if os.path.lexists(target):
        receipt_path = target / "loomis-build.json"
        place_path = target / filename
        if (request_id is not None and target.resolve() == target
                and all(p.resolve() == p and p.is_file() for p in (receipt_path, place_path))):
            try:
                match = json.loads(_read_file(receipt_path, 4096, "Build record"))
            except (OSError, ValueError):
                match = None
            if (isinstance(match, dict) and match.get("request_id") == str(request_id)
                    and match.get("dimension") == dimension
                    and match.get("input_sha256") == input_hash.hexdigest() and match.get("engine") == "roblox-studio"):
                return target
        raise GameSpecError("The Roblox revision path already exists. No previous build was changed.")
    with tempfile.TemporaryDirectory(prefix=".stage-", dir=series) as tmp:
        stage = Path(tmp)
        source = stage / "source"
        source.mkdir()
        (source / "game-spec.json").write_bytes(canonical_spec)
        for role, data in assets.items():
            (source / ASSET_PATHS[role][0]).write_bytes(data)
        (stage / filename).write_bytes(artifact)
        receipt = {
            **({"dimension": dimension} if dimension else {}),
            "engine": "roblox-studio", "game_id": spec.game_id, "revision": revision,
            "place": filename, **({"kind": COLLECTION} if collection else {}), "input_sha256": input_hash.hexdigest(), "playtest": "not_run",
            "materials": {role: "source_only" for role in assets},
            **({"request_id": str(request_id)} if request_id is not None else {}),
        }
        (stage / "loomis-build.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        if os.path.lexists(target):
            raise GameSpecError("The Roblox revision path already exists. No previous build was changed.")
        stage.rename(target)
    return target

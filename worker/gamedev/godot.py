"""Emit an editable Godot project from validated data, never from model-supplied code."""

import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path
from uuid import uuid4

from .collection import CollectionSpec
from .spec import ASSET_PATHS, WORLD_H, WORLD_W, GameSpecError, load_assets, load_spec

RUNTIME = Path(__file__).with_name("godot_runtime")
PLAYER_W, PLAYER_H = 24, 32
ACTIONS = {
    "move_left": (65, 4194319),    # A, Left
    "move_right": (68, 4194321),   # D, Right
    "jump": (32, 4194320),         # Space, Up
    "restart": (82,),             # R
}


def _quote(text):
    return json.dumps(text, ensure_ascii=False)


def _project_config(title, collection=False, spatial=False):
    actions = []
    mappings = ({"move_left": ACTIONS["move_left"], "move_right": ACTIONS["move_right"],
                 "move_up": (87, 4194320), "move_down": (83, 4194322), "restart": ACTIONS["restart"]}
                if collection else ACTIONS)
    if spatial and not collection:
        mappings = {**mappings, "move_up": (87, 4194320), "move_down": (83, 4194322), "jump": (32,)}
    scene = "collection.tscn" if collection else "parkour.tscn"
    for action, keys in mappings.items():
        events = ", ".join(f'Object(InputEventKey,"physical_keycode":{key})' for key in keys)
        actions.append(f'{action}={{"deadzone":0.5,"events":[{events}]}}')
    return f"""config_version=5

[application]

config/name={_quote(title)}
run/main_scene="res://{scene}"
config/features=PackedStringArray("4.3", "GL Compatibility")

[display]

window/size/viewport_width={WORLD_W}
window/size/viewport_height={WORLD_H}
window/stretch/mode="canvas_items"

[input]

{chr(10).join(actions)}

[rendering]

renderer/rendering_method="gl_compatibility"
renderer/rendering_method.mobile="gl_compatibility"
"""


def _vec(x, y):
    return f"Vector2({x}, {y})"


def _color(value):
    return "Color(" + ", ".join(str(round(channel / 255, 4))
                                  for channel in bytes.fromhex(value)) + ")"


class _Scene:
    def __init__(self):
        self.resources = []
        self.nodes = []

    def external(self, name, kind, path):
        self.resources.append(f'[ext_resource type="{kind}" path="res://{path}" id="{name}"]')
        return f'ExtResource("{name}")'

    def resource(self, name, kind, **properties):
        header = f'[sub_resource type="{kind}" id="{name}"]'
        self.resources.append(self._section(header, properties))
        return f'SubResource("{name}")'

    def box(self, name, width, height):
        return self.resource(name, "RectangleShape2D", size=_vec(width, height))

    def node(self, name, kind, parent=None, **properties):
        header = f'[node name="{name}" type="{kind}"'
        if parent is not None:
            header += f' parent="{parent}"'
        self.nodes.append(self._section(header + "]", properties))

    def fill(self, name, parent, x, y, width, height, color):
        self.node(name, "ColorRect", parent, offset_left=x, offset_top=y, offset_right=x + width,
                  offset_bottom=y + height, mouse_filter=2, color=_color(color))

    def label(self, name, parent, x, y, width, text, size, color, **properties):
        self.node(name, "Label", parent, offset_left=x, offset_top=y, offset_right=x + width,
                  mouse_filter=2, **{"theme_override_colors/font_color": _color(color),
                                     "theme_override_font_sizes/font_size": size},
                  text=_quote(text), **properties)

    @staticmethod
    def _section(header, properties):
        return "\n".join([header] + [f"{key} = {value}" for key, value in properties.items()])

    def dump(self):
        # Godot expects all external resources before any sub-resources.
        resources = sorted(self.resources, key=lambda section: section.startswith("[sub_"))
        header = f"[gd_scene load_steps={len(resources) + 1} format=3]"
        return "\n\n".join([header, *resources, *self.nodes]) + "\n"


def _marker(scene, name, x, y, caption, color):
    if name != "Start":
        trigger = scene.box(f"{name}Trigger", 44, 44)
        scene.node(name, "Area2D", ".", position=_vec(x, y - 22), collision_layer=0, collision_mask=2)
        scene.node("Collision", "CollisionShape2D", name, shape=trigger)
        scene.node("Spawn", "Marker2D", name, position=_vec(0, 5))
        flag_y = -48
    else:
        scene.node(name, "Marker2D", ".", position=_vec(x, y - 17))
        flag_y = -53
    scene.fill("Pole", name, -1, flag_y + 12, 2, 20, color + "9e")
    scene.fill("Flag", name, -37, flag_y, 74, 19, "172238ed")
    scene.label("Caption", name, -37, flag_y + 1, 74, caption, 12, color + "ff",
                horizontal_alignment=1)


def _scene(spec, assets):
    scene = _Scene()
    game = scene.external("Game", "Script", "parkour.gd")
    player = scene.external("Player", "Script", "player.gd")
    smoke = scene.external("Smoke", "Script", "smoke_test.gd")
    background = (scene.external("Background", "Texture2D", "source/background.png")
                  if "background" in assets else None)
    sound = (scene.external("Chime", "AudioStream", "source/checkpoint.wav")
             if "checkpoint_sound" in assets else None)
    gradient = scene.resource("Sky", "Gradient",
                              colors="PackedColorArray(0.055, 0.075, 0.126, 1, 0.12, 0.18, 0.29, 1)")
    sky = scene.resource("SkyTexture", "GradientTexture2D", gradient=gradient,
                         fill_to=_vec(0.7, 1), width=256, height=256)
    scene.node("Parkour", "Node2D", script=game, game_title=_quote(spec.title),
               checkpoint_index=spec.checkpoint_index, smoke_script=smoke)
    scene.node("Sky", "TextureRect", ".", offset_right=WORLD_W, offset_bottom=WORLD_H,
               mouse_filter=2, expand_mode=1, texture=sky)
    if background:
        scene.node("Material", "TextureRect", ".", offset_right=WORLD_W, offset_bottom=WORLD_H,
                   mouse_filter=2, texture=background, expand_mode=1, stretch_mode=6,
                   modulate=_color("ffffff68"))
    # Low-contrast guides keep the route readable without competing with uploaded art.
    scene.node("Guides", "Node2D", ".")
    for pos in (110, 211, 312, 413):
        scene.fill(f"Guide{pos}", "Guides", 0, pos, WORLD_W, 1, "aac1f30e")
    scene.node("Platforms", "Node2D", ".")
    for index, platform in enumerate(spec.platforms):
        name = platform.id
        tint = ("68d8f6" if index == 0 else "ffcf75" if index == len(spec.platforms) - 1
                else "76ffd5" if index == spec.checkpoint_index else "7d9cdb")
        shape = scene.box(f"Platform{index}", platform.width, platform.height)
        scene.node(name, "StaticBody2D", "Platforms", position=_vec(platform.x, platform.y), collision_mask=0)
        scene.node("Collision", "CollisionShape2D", f"Platforms/{name}", shape=shape,
                   position=_vec(platform.width / 2, platform.height / 2))
        scene.fill("Body", f"Platforms/{name}", 0, 0, platform.width, platform.height, "263651ff")
        scene.fill("Edge", f"Platforms/{name}", 0, 0, platform.width, 4, tint + "ff")
        scene.fill("Underlight", f"Platforms/{name}", 0, platform.height - 2,
                   platform.width, 2, tint + "48")
    scene.node("Hazards", "Node2D", ".")
    for index, hazard in enumerate(spec.hazards):
        shape = scene.box(f"Hazard{index}", hazard.width, hazard.height)
        scene.node(hazard.id, "Area2D", "Hazards", position=_vec(hazard.x, hazard.y),
                   collision_layer=0, collision_mask=2)
        node = f"Hazards/{hazard.id}"
        scene.node("Collision", "CollisionShape2D", node, shape=shape,
                   position=_vec(hazard.width / 2, hazard.height / 2))
        scene.fill("Glow", node, 0, 0, hazard.width, hazard.height, "aa385e72")
        scene.fill("Surface", node, 0, 0, hazard.width, min(3, hazard.height), "ff6b82ff")
    for name, platform, caption, tint in (
        ("Start", spec.platforms[0], "START", "68d8f6"),
        ("Checkpoint", spec.platforms[spec.checkpoint_index], "CHECKPOINT", "76ffd5"),
        ("Finish", spec.platforms[-1], "FINISH", "ffcf75"),
    ):
        _marker(scene, name, platform.center_x, platform.y, caption, tint)
    player_shape = scene.box("PlayerShape", PLAYER_W, PLAYER_H)
    scene.node("Player", "CharacterBody2D", ".", script=player, collision_layer=2, collision_mask=1)
    scene.node("Collision", "CollisionShape2D", "Player", shape=player_shape)
    scene.fill("Suit", "Player", -PLAYER_W / 2, -PLAYER_H / 2, PLAYER_W, PLAYER_H, "dceefeff")
    scene.fill("Visor", "Player", -7, -9, 14, 8, "324967ff")
    scene.fill("Glint", "Player", 2, -7, 3, 3, "76ffd5ff")
    scene.node("CheckpointSound", "AudioStreamPlayer", ".", **({"stream": sound} if sound else {}))
    scene.node("HUD", "CanvasLayer", ".")
    scene.label("Title", "HUD", 24, 17, WORLD_W - 48, spec.title, 28, "f0f5ffff", clip_text="true")
    scene.label("Status", "HUD", 24, 55, WORLD_W - 48, "Reach the checkpoint, then the finish.", 16, "a9bedfff")
    scene.label("Controls", "HUD", 24, WORLD_H - 30, WORLD_W - 48,
                "A/D or ←/→  •  Space/↑ to jump  •  R to restart", 15, "e3ecfaff")
    return scene.dump()


def _write_text(path, contents):
    path.write_bytes(contents.encode("utf-8"))


def build_godot_parkour(spec_path: Path | str, output_root: Path | str) -> Path:
    """Build a new editable project directory. Rebuilding never updates earlier revisions."""
    spec_path = Path(spec_path)
    spec = load_spec(spec_path)
    assets = load_assets(spec, spec_path.parent.resolve(strict=True))
    return _build_validated_spec(spec, assets, output_root)


def _world(spec, assets):
    scene = _Scene()
    script = scene.external("Level", "Script", "world.gd")
    if isinstance(spec, CollectionSpec):
        layout = {"grid": "PackedStringArray(" + ", ".join(map(_quote, spec.grid)) + ")"}
    else:
        coords = [v for block in (*spec.platforms, *spec.hazards) for v in (block.x, block.y, block.width, block.height)]
        layout = {"blocks": "PackedInt32Array(" + ", ".join(map(str, coords)) + ")",
                  "checkpoint": spec.checkpoint_index, "platform_count": len(spec.platforms)}
    scene.node("Level", "Node3D", script=script, game_title=_quote(spec.title), **layout)
    if "background" in assets:
        image = scene.external("Image", "Texture2D", "source/background.png")
        scene.node("Backdrop", "Sprite3D", ".", texture=image)
    if "checkpoint_sound" in assets:
        sound = scene.external("Chime", "AudioStream", "source/checkpoint.wav")
        scene.node("CheckpointSound", "AudioStreamPlayer", ".", stream=sound)
    return scene.dump()


def _build_validated_spec(spec, assets, output_root, *, request_id=None, series_name=None, dimension=None):
    canonical_spec = json.dumps(spec.json_value(), ensure_ascii=False, indent=2) + "\n"
    collection = isinstance(spec, CollectionSpec)
    spatial = dimension == "3D"
    if spatial:
        blueprint = _world(spec, assets)
    elif collection:
        scene = _Scene()
        script = scene.external("Collection", "Script", "collection.gd")
        grid = "PackedStringArray(" + ", ".join(_quote(row) for row in spec.grid) + ")"
        scene.node("Collection", "Node2D", script=script, room_title=_quote(spec.title), grid=grid)
        blueprint = scene.dump()
    else:
        blueprint = _scene(spec, assets)
    input_hash = hashlib.sha256(canonical_spec.encode("utf-8"))
    for role, data in assets.items():
        input_hash.update(role.encode("ascii") + b"\0" + hashlib.sha256(data).digest())

    root = Path(output_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    series = root / (series_name if series_name is not None else spec.game_id)
    if series.parent != root or series == root:
        raise GameSpecError("The game output directory must be a direct child.")
    series.mkdir(exist_ok=True)
    if series.resolve() != series:
        raise GameSpecError("The game output directory cannot be a symbolic link or junction.")
    revision = "rev-" + (uuid4().hex if request_id is None else request_id.hex)[:16]
    target = series / revision
    if os.path.lexists(target):
        if request_id is not None and (target / "project.godot").is_file() and target.resolve() == target:
            try:
                from .spec import _read_file
                match = json.loads(_read_file(target / "loomis-build.json", 4096, "Build record"))
            except (OSError, ValueError):
                match = None
            if (isinstance(match, dict) and match.get("request_id") == str(request_id)
                    and match.get("dimension") == dimension and match.get("input_sha256") == input_hash.hexdigest()):
                return target
        raise GameSpecError("The revision path already exists. No previous build was changed.")
    with tempfile.TemporaryDirectory(prefix=".stage-", dir=series) as staged:
        stage = Path(staged)
        source = stage / "source"
        source.mkdir()
        _write_text(stage / "project.godot", _project_config(spec.title, collection, spatial))
        _write_text(stage / ("collection.tscn" if collection else "parkour.tscn"), blueprint)
        _write_text(source / "game-spec.json", canonical_spec)
        scripts = ("collection.gd",) if collection else ("parkour.gd", "player.gd", "smoke_test.gd")
        for file in (("world.gd",) if spatial else scripts):
            shutil.copyfile(RUNTIME / file, stage / file)
        for role, data in assets.items():
            (source / ASSET_PATHS[role][0]).write_bytes(data)
        _write_text(stage / "loomis-build.json", json.dumps({
            **({"dimension": dimension} if dimension else {}),
            "engine": "godot4", "game_id": spec.game_id, "revision": revision,
            **({"kind": "collection"} if collection else {}),
            "input_sha256": input_hash.hexdigest(), "playtest": "not_run",
            **({"request_id": str(request_id)} if request_id is not None else {}),
        }, indent=2) + "\n")
        if os.path.lexists(target):
            raise GameSpecError("The revision path already exists. No previous build was changed.")
        stage.rename(target)
    return target

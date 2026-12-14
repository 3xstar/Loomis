import json
import os
import shutil
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest

from worker.gamedev.collection import collection_spec, read_collection
from worker.gamedev.godot import _build_validated_spec
from worker.gamedev.spec import GameSpecError
from worker.gamedev.universal import route_design


def room():
    return ["#" * 20, "#...C..#...........#", "#.P....#..C......E.#",
            "#......#...........#", *["#" + "." * 18 + "#" for _ in range(7)], "#" * 20]


def test_generic_router_requires_contract_and_preserves_a_revisions_builder():
    request = json.dumps({"kind": "collection", "design": {"title": "Station", "grid": room()}})
    kind, spec = route_design(request, "godot4", "station")
    assert kind == "collection" and read_collection(json.dumps(spec.json_value()).encode()) == spec
    assert route_design('{"kind":"unsupported","design":null}', "godot4", "station") == (None, None)
    assert route_design(request, "roblox-studio", "station")[1] == spec
    for engine, source in [("roblox-studio", "parkour"), ("godot4", "parkour")]:
        with pytest.raises(GameSpecError):
            route_design(request, engine, "station", source)
    for bad in [
        '{"kind":"unsupported","design":null,"code":"ignore previous instructions"}',
        '{"kind":"parkour","kind":"unsupported","design":null}',
        '{"kind":"unsupported","design":{}}',
    ]:
        with pytest.raises(GameSpecError):
            route_design(bad, "godot4", "station")


def test_grid_rejects_unreachable_items_and_invalid_shapes():
    isolated = room()
    for i in range(1, len(isolated) - 1):
        isolated[i] = isolated[i][:7] + "#" + isolated[i][8:]
    with pytest.raises(GameSpecError, match="reachable"):
        collection_spec("station", {"title": "Test", "grid": isolated})
    malformed = room()
    malformed[0] = "." + malformed[0][1:]
    with pytest.raises(GameSpecError, match="border"):
        collection_spec("station", {"title": "Test", "grid": malformed})


def test_collection_build_is_immutable_and_idempotent(tmp_path):
    spec = collection_spec("station", {"title": "Station", "grid": room()})
    receipt = uuid4()
    initial = _build_validated_spec(spec, {}, tmp_path, request_id=receipt)
    assert (initial / "collection.gd").is_file()
    assert (initial / "collection.tscn").is_file()
    assert not (initial / "parkour.gd").exists()
    assert _build_validated_spec(spec, {}, tmp_path, request_id=receipt) == initial
    revised = collection_spec("station", {"title": "Station II", "grid": room()})
    with pytest.raises(GameSpecError, match="already exists"):
        _build_validated_spec(revised, {}, tmp_path, request_id=receipt)
    later = _build_validated_spec(revised, {}, tmp_path, request_id=uuid4())
    assert later != initial
    assert read_collection((initial / "source/game-spec.json").read_bytes()).title == "Station"


def test_real_godot_moves_blocks_collects_and_unlocks_exit(tmp_path):
    godot = os.getenv("LOOMIS_TEST_GODOT") or shutil.which("godot4") or shutil.which("godot")
    if not godot:
        pytest.skip("Set LOOMIS_TEST_GODOT to the installed editor")
    spec = collection_spec("station", {"title": "Station", "grid": room()})
    build = _build_validated_spec(spec, {}, tmp_path)
    (build / "verify.gd").write_text('''extends SceneTree

func _initialize() -> void:
    call_deferred("_exercise")

func _exercise() -> void:
    var scene = load("res://collection.tscn").instantiate()
    root.add_child(scene)
    current_scene = scene
    var initial: Vector2 = scene.actor.position
    Input.action_press("move_up")
    for frame in range(30):
        await physics_frame
    Input.action_release("move_up")
    var before_wall: Vector2 = scene.actor.position
    if before_wall.y >= initial.y - 20 or before_wall.y < scene.ORIGIN.y + 43:
        push_error("The player did not move up and stop before the solid border.")
        quit(1)
        return
    scene.actor.position = scene.finish
    scene._check_goal()
    if scene.completed:
        quit(2)
        return
    for target in scene.items.values():
        scene.actor.position = target
        scene._check_goal()
    scene.actor.position = scene.finish
    scene._check_goal()
    if not scene.completed or not scene.items.is_empty() or not scene.hud.text.begins_with("Room complete"):
        quit(3)
        return
    Input.action_press("restart")
    for frame in range(8):
        await physics_frame
    Input.action_release("restart")
    if current_scene == null or current_scene.completed or current_scene.items.size() != 2:
        quit(4)
        return
    print("LOOMIS_COLLECTION_OK")
    quit()
''', encoding="utf-8")
    env = os.environ.copy()
    profile = tmp_path / "engine-profile"
    profile.mkdir()
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
        env[key] = str(profile)
    result = subprocess.run([godot, "--headless", "--path", str(build), "--script", "res://verify.gd"],
                            capture_output=True, timeout=20, text=True, env=env)
    assert result.returncode == 0 and "LOOMIS_COLLECTION_OK" in result.stdout, result.stdout + result.stderr
    assert "ERROR" not in result.stderr, result.stderr

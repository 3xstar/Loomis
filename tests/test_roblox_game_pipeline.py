"""Verify exported places and independent game revisions using real Rojo and Luau."""

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from uuid import uuid4
from xml.etree import ElementTree as ET

import pytest

from worker.gamedev import build_roblox_parkour
from worker.gamedev.roblox import _build_roblox_spec
from worker.gamedev.spec import load_spec

from test_godot_game_pipeline import example, snapshot, with_assets, write_spec


REPO = Path(__file__).resolve().parents[1]
EXAMPLE = REPO / "docs" / "examples" / "godot-parkour.json"
RULES = REPO / "worker" / "gamedev" / "roblox_runtime" / "parkour.server.luau"
MOCK_RULES = REPO / "tests" / "fixtures" / "roblox-parkour-contract.luau"


def cli(spec, out):
    return subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-m", "worker.gamedev", "build-roblox",
         "--spec", str(spec), "--output-root", str(out)],
        cwd=REPO, stdin=subprocess.DEVNULL, capture_output=True,
        encoding="utf-8", errors="replace", timeout=20,
    )


def instance(parent, name, kind=None):
    nodes = [
        item for item in parent.findall("Item")
        if item.findtext('./Properties/*[@name="Name"]') == name
        and (kind is None or item.get("class") == kind)
    ]
    assert len(nodes) == 1, (name, kind)
    return nodes[0]


def prop(item, name):
    node = item.find(f'./Properties/*[@name="{name}"]')
    assert node is not None, name
    return node


def xyz(item, name):
    node = prop(item, name)
    return tuple(float(node.findtext(axis)) for axis in ("X", "Y", "Z"))


def course(place):
    return instance(instance(place, "Workspace", "Workspace"), "LoomisParkour", "Model")


def test_export_writes_a_deterministic_local_place_without_running_tools(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("A deterministic Roblox export must not connect or execute a tool")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)

    spec = example()
    spec["title"] = 'Башня <цвет> & "свет"'
    path = write_spec(tmp_path / "source.json", spec)
    output = tmp_path / "builds"
    first = build_roblox_parkour(path, output)
    second = build_roblox_parkour(path, output)
    assert first != second
    assert first.parent == second.parent == output / "roblox" / spec["game_id"]
    artifact = (first / "parkour.rbxlx").read_bytes()
    assert artifact == (second / "parkour.rbxlx").read_bytes()
    assert b"<!DOCTYPE" not in artifact

    root = ET.fromstring(artifact)
    assert root.tag == "roblox" and root.get("version") == "4"
    assert {item.get("class") for item in root.findall("Item")} == {
        "Workspace", "StarterPlayer", "ServerScriptService",
    }
    refs = [node.get("referent") for node in root.iter("Item")]
    assert None not in refs and len(refs) == len(set(refs))
    assert not list(root.iter("Content")) and b"rbxassetid://" not in artifact

    world = course(root)
    assert prop(instance(world, "CourseTitle", "StringValue"), "Value").text == spec["title"]
    parts = instance(world, "Platforms", "Folder")
    assert len(parts.findall("Item")) == len(spec["platforms"])
    first_part = instance(parts, "start", "Part")
    assert xyz(first_part, "CFrame") == pytest.approx((-17.75, 5.9, 0))
    assert xyz(first_part, "size") == pytest.approx((9, 1.2, 10))
    assert prop(first_part, "Anchored").text == prop(first_part, "CanCollide").text == "true"

    start = instance(world, "Start", "SpawnLocation")
    assert prop(start, "Enabled").text == prop(start, "Neutral").text == "true"
    respawn = instance(world, "CheckpointSpawn", "SpawnLocation")
    checkpoint_part = instance(parts, "checkpoint", "Part")
    platform_x, platform_y, platform_z = xyz(checkpoint_part, "CFrame")
    assert xyz(respawn, "CFrame") == pytest.approx((platform_x, platform_y + xyz(checkpoint_part, "size")[1] / 2 + 0.1, platform_z))
    assert prop(respawn, "Enabled").text == prop(respawn, "Neutral").text == "true"
    assert prop(respawn, "CanCollide").text == prop(respawn, "CanTouch").text == "false"
    for name in ("Checkpoint", "Finish"):
        gate = instance(world, name, "Part")
        assert prop(gate, "CanTouch").text == "true"
        assert prop(gate, "CanCollide").text == "false"
    hazards = instance(world, "Hazards", "Folder")
    assert prop(instance(hazards, "pit", "Part"), "CanTouch").text == "true"
    assert prop(instance(hazards, "FallGuard", "Part"), "CanCollide").text == "false"
    player = instance(root, "StarterPlayer", "StarterPlayer")
    assert prop(player, "CharacterUseJumpPower").text == "true"
    assert float(prop(player, "CharacterJumpPower").text) == 58

    server = instance(root, "ServerScriptService", "ServerScriptService")
    assert len(list(root.iter("Item"))) > 10
    assert len(root.findall('.//Item[@class="Script"]')) == 1
    assert prop(instance(server, "LoomisParkourRules", "Script"), "Source").text == RULES.read_text(encoding="utf-8")
    receipt = json.loads((first / "loomis-build.json").read_text(encoding="utf-8"))
    assert receipt["engine"] == "roblox-studio"
    assert receipt["game_id"] == spec["game_id"]
    assert receipt["revision"] == first.name and receipt["place"] == "parkour.rbxlx"
    assert receipt["playtest"] == "not_run"


def test_rebuild_keeps_the_same_game_id_and_previous_editor_changes(tmp_path):
    output = tmp_path / "edition with spaces"
    first = build_roblox_parkour(EXAMPLE, output)
    edited = first / "parkour.rbxlx"
    edited.write_bytes(edited.read_bytes() + b"<!-- local editor change -->\n")
    old = snapshot(first)

    spec = example()
    spec["platforms"][-1].update(x=565, y=300)
    result = cli(write_spec(tmp_path / "revised.json", spec), output)
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
    lines = result.stdout.splitlines()
    assert len(lines) == 1, result.stdout
    second = Path(lines[0])
    assert second.is_absolute() and first.parent == second.parent and first != second
    assert snapshot(first) == old
    assert b"<!-- local editor change -->" not in (second / "parkour.rbxlx").read_bytes()
    part = instance(instance(course(ET.parse(second / "parkour.rbxlx").getroot()), "Platforms"), "finish")
    assert xyz(part, "CFrame") == pytest.approx((8.65, 11.4, 0))


def test_media_is_preserved_in_source_without_being_an_asset_id_or_dependency(tmp_path):
    source, background, wav = with_assets(tmp_path / "materials")
    output = tmp_path / "builds"
    revision = build_roblox_parkour(source, output)
    saved = revision / "source" / "game-spec.json"
    variant = json.loads(saved.read_text(encoding="utf-8"))
    assert (saved.parent / variant["assets"]["background"]).read_bytes() == background.read_bytes()
    assert (saved.parent / variant["assets"]["checkpoint_sound"]).read_bytes() == wav.read_bytes()
    receipt = json.loads((revision / "loomis-build.json").read_text(encoding="utf-8"))
    assert receipt["materials"] == {"background": "source_only", "checkpoint_sound": "source_only"}
    world = (revision / "parkour.rbxlx").read_text(encoding="utf-8")
    for name in (background.name, "background.png", "checkpoint.wav", "rbxasset://", "rbxassetid://"):
        assert name not in world
    shutil.rmtree(source.parent)
    repeated = build_roblox_parkour(saved, output)
    assert (repeated / "parkour.rbxlx").read_bytes() == (revision / "parkour.rbxlx").read_bytes()


@pytest.mark.parametrize("invalid", ["invalid_layout", "alternate_script", "outside_material"])
def test_failed_export_does_not_change_previous_revision(tmp_path, invalid):
    output = tmp_path / "builds"
    first = build_roblox_parkour(EXAMPLE, output)
    before = snapshot(output)
    spec = example()
    if invalid == "invalid_layout":
        spec["platforms"][-1]["x"] += 126
    elif invalid == "alternate_script":
        spec["script_source"] = "not accepted"
    else:
        spec["assets"] = {"background": "../outside.png"}
    result = cli(write_spec(tmp_path / "broken.json", spec), output)
    assert result.returncode == 2, result.stdout + "\n" + result.stderr
    assert result.stderr.strip() and "Traceback" not in result.stderr
    assert not result.stdout.strip()
    assert snapshot(output) == before
    assert (first / "parkour.rbxlx").is_file()


def local_tool(variable, command):
    configured = os.environ.get(variable)
    executable = shutil.which(configured or command)
    if not executable:
        if configured:
            pytest.fail(f"{variable} does not name an executable: {configured}")
        pytest.skip(f"Optional independent {command} check; set {variable} to its executable")
    return str(Path(executable).resolve())


def run_tool(args, cwd):
    result = subprocess.run(
        args, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
        encoding="utf-8", errors="replace", timeout=25,
    )
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
    return result.stdout


@pytest.fixture(params=["export", "direct-revision"])
def engine_place(request, tmp_path):
    output = tmp_path / "build"
    if request.param == "export":
        return build_roblox_parkour(EXAMPLE, output) / "parkour.rbxlx"
    base = load_spec(EXAMPLE)
    before = _build_roblox_spec(base, {}, output, request_id=uuid4()) / "parkour.rbxlx"
    original = before.read_bytes()
    variant = example()
    variant["title"] = "Loomis QA · revised"
    variant["platforms"][-1]["x"] += 8
    revised = load_spec(write_spec(tmp_path / "revised.json", variant))
    request_id = uuid4()
    after = _build_roblox_spec(revised, {}, output, request_id=request_id) / "parkour.rbxlx"
    assert after.parent.parent == before.parent.parent == output / base.game_id
    assert after != before and before.read_bytes() == original
    assert _build_roblox_spec(revised, {}, output, request_id=request_id) == after.parent
    return after


def test_rojo_can_decode_the_place_and_roundtrip_managed_instances(tmp_path, engine_place):
    rojo = local_tool("LOOMIS_TEST_ROJO", "rojo")
    original = engine_place
    project = tmp_path / "verify.project.json"
    tree = {"$className": "DataModel"}
    for service, directory in (("Workspace", "workspace"), ("ServerScriptService", "server")):
        (tmp_path / directory).mkdir()
        tree[service] = {"$className": service, "$path": directory}
    project.write_text(json.dumps({"name": "LoomisVerify", "tree": tree}), encoding="utf-8")
    run_tool([rojo, "syncback", str(project), "--input", str(original), "--non-interactive"], tmp_path)
    assert (tmp_path / "server" / "LoomisParkourRules.server.luau").read_text(
        encoding="utf-8") == RULES.read_text(encoding="utf-8")
    output = tmp_path / "roundtrip.rbxlx"
    run_tool([rojo, "build", str(project), "--output", str(output)], tmp_path)
    before = course(ET.parse(original).getroot())
    after = course(ET.parse(output).getroot())
    assert len(list(before.iter("Item"))) == len(list(after.iter("Item")))
    for name in ("Checkpoint", "CheckpointSpawn", "Finish", "Start"):
        assert xyz(instance(before, name), "CFrame") == pytest.approx(xyz(instance(after, name), "CFrame"))
    assert xyz(instance(instance(before, "Platforms"), "finish"), "size") == pytest.approx(
        xyz(instance(instance(after, "Platforms"), "finish"), "size"))


def test_luau_rules_preserve_player_checkpoint_and_require_it_for_finish(tmp_path, engine_place):
    luau = local_tool("LOOMIS_TEST_LUAU", "luau")
    place = ET.parse(engine_place).getroot()
    server = instance(place, "ServerScriptService", "ServerScriptService")
    source = prop(instance(server, "LoomisParkourRules", "Script"), "Source").text
    script = tmp_path / "verify.luau"
    script.write_text(
        MOCK_RULES.read_text(encoding="utf-8")
        + "\nexercise(function(game, Instance, Vector3, Vector2, UDim2, Color3, task)\n" + source + "\nend)\n",
        encoding="utf-8",
    )
    stdout = run_tool([luau, str(script)], tmp_path)
    assert "LOOMIS_ROBLOX_RULES_PASS" in stdout.splitlines(), stdout


def test_collection_place_roundtrips_and_its_rules_keep_players_independent(tmp_path):
    from worker.gamedev.collection import collection_spec

    stage = ["#" * 20, "#.P.C..#...........#", "#......#..C......E.#",
             *["#" + "." * 18 + "#" for _ in range(8)], "#" * 20]
    room = collection_spec("room", {"title": "Room", "grid": stage})
    build = _build_roblox_spec(room, {}, tmp_path / "outputs", request_id=uuid4())
    place = build / "collection.rbxlx"
    assert not (build / "parkour.rbxlx").exists()
    root = ET.parse(place).getroot()
    workspace = instance(root, "Workspace", "Workspace")
    world = instance(workspace, "LoomisCollection", "Model")
    assert len(list(instance(world, "Collectibles", "Folder").findall("Item"))) == 2
    assert prop(instance(world, "Exit", "Part"), "CanTouch").text == "true"
    server = instance(root, "ServerScriptService", "ServerScriptService")
    source = prop(instance(server, "LoomisCollection", "Script"), "Source").text
    starter = instance(root, "StarterPlayer", "StarterPlayer")
    assert prop(starter, "CharacterJumpPower").text == "0"
    player_scripts = instance(starter, "StarterPlayerScripts", "StarterPlayerScripts")
    camera = prop(instance(player_scripts, "LoomisCollection", "LocalScript"), "Source").text
    assert 'Enum.CameraType.Scriptable' in camera
    rojo = local_tool("LOOMIS_TEST_ROJO", "rojo")
    paths = {}
    for service in ("Workspace", "ServerScriptService", "StarterPlayer"):
        (tmp_path / service).mkdir()
        paths[service] = {"$className": service, "$path": service}
    tree = {"$className": "DataModel", **paths}
    project = tmp_path / "collection.project.json"
    project.write_text(json.dumps({"name": "LoomisVerify", "tree": tree}), encoding="utf-8")
    run_tool([rojo, "syncback", str(project), "--input", str(place), "--non-interactive"], tmp_path)
    output = tmp_path / "roundtrip.rbxlx"
    run_tool([rojo, "build", str(project), "--output", str(output)], tmp_path)
    new_root = ET.parse(output).getroot()
    new_player_scripts = instance(instance(new_root, "StarterPlayer"), "StarterPlayerScripts")
    assert prop(instance(new_player_scripts, "LoomisCollection", "LocalScript"), "Source").text == camera
    new_server = instance(new_root, "ServerScriptService")
    assert prop(instance(new_server, "LoomisCollection", "Script"), "Source").text == source

    harness = tmp_path / "collection.luau"
    harness.write_text(r'''
local function signal()
    local hooks = {}
    return {
        Connect = function(_, callback) table.insert(hooks, callback) end,
        fire = function(_, ...) for _, callback in ipairs(hooks) do callback(...) end end
    }
end
local all = {}
local players = {
    PlayerAdded = signal(), PlayerRemoving = signal(),
    GetPlayers = function() return all end,
    GetPlayerFromCharacter = function(_, character) return character.owner end,
}
local service = {GetService = function() return players end}
local function part(name) return {Name = name, Touched = signal()} end
local first, second, exit = part("A"), part("B"), part("Exit")
local room = {Collectibles = {GetChildren = function() return {first, second} end}, Exit = exit}
room.WaitForChild = function(self, name) return self[name] end
local workspace = {WaitForChild = function() return room end}
local function player()
    local result = {CharacterAdded = signal(), attributes = {}}
    function result:SetAttribute(key, value) self.attributes[key] = value end
    result.Character = {owner = result, FindFirstChildOfClass = function() return {Health = 100} end}
    local hit = {FindFirstAncestorOfClass = function() return result.Character end}
    return result, hit
end
local a, aHit = player()
local b, bHit = player()
all = {a, b}
local function script(game, workspace)
''' + source + r'''
end
local function parseClient(game, workspace)
''' + camera + r'''
end
script(service, workspace)
exit.Touched:fire(aHit)
assert(a.attributes.LoomisWon == false)
first.Touched:fire(aHit)
first.Touched:fire(aHit)
assert(a.attributes.LoomisCount == 1 and b.attributes.LoomisCount == 0)
second.Touched:fire(aHit)
exit.Touched:fire(aHit)
exit.Touched:fire(bHit)
assert(a.attributes.LoomisWon and not b.attributes.LoomisWon)
a.CharacterAdded:fire()
assert(a.attributes.LoomisCount == 0 and not a.attributes.LoomisWon and not a.attributes.Loomis_A)
print("LOOMIS_ROBLOX_COLLECTION_PASS")
''', encoding="utf-8")
    luau = local_tool("LOOMIS_TEST_LUAU", "luau")
    assert "LOOMIS_ROBLOX_COLLECTION_PASS" in run_tool([luau, str(harness)], tmp_path)

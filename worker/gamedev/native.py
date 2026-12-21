"""Generate editable, offline 2D and 3D game projects from an already validated design."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from textwrap import indent
from uuid import uuid4

from .collection import CollectionSpec
from .spec import GameSpecError, _read_file

RUNTIME = Path(__file__).with_name("native_runtime")
ENTRY = {"unity": "Assets/Scenes/Loomis.unity", "unreal": "LoomisGame.uproject"}
SCRIPT_ID = "620cae840af34eb4a3d92dd71d963b51"
SCENE_ID = "3b57399a7cdd4d9383c18fea41e09950"


def _layout(spec, cpp, spatial=False):
    room = isinstance(spec, CollectionSpec)
    cells, blocks = [], []
    spawn = goal = check = count = 0
    if room:
        grid = "".join(spec.grid)
        spawn, goal = grid.index("P"), grid.index("E")
        for char in grid:
            cells.append(-1 if char == "#" else 1 << count if char == "C" else 0)
            count += char == "C"
    else:
        count, check = len(spec.platforms), spec.checkpoint_index
        for rect in (*spec.platforms, *spec.hazards):
            blocks.extend([rect.x, rect.y, rect.width, rect.height])
    fields = {"Spawn": spawn, "Goal": goal, "Count": count, "Check": check, "Total": len(blocks)//4}
    # All executable expressions are fixed. Encode title bytes independently of syntax.
    qualifier = "static constexpr" if cpp else "static readonly"
    lines = [f"{qualifier} bool Collection = {str(room).lower()};"]
    lines.append(f"{qualifier} bool Spatial = {str(spatial).lower()};")
    lines += [f"{qualifier} int {name} = {value};" for name, value in fields.items()]
    for name, values in (("Cells", cells), ("Blocks", blocks)):
        declaration = f"int {name}[]" if cpp else f"int[] {name}"
        lines.append(f"{qualifier} {declaration} = {{" + ",".join(map(str, values or [0])) + "};")
    if cpp:
        escaped = "".join(f"\\x{byte:02x}" for byte in spec.title.encode("utf-8"))
        lines.append(f'static constexpr char LevelTitle[] = "{escaped}";')
    else:
        lines.append("const string LevelTitle = " + json.dumps(spec.title, ensure_ascii=True) + ";")
    return "\n".join(lines)


def _template(name):
    return (RUNTIME / name).read_text(encoding="utf-8")


def _unity(spec, version, spatial=False):
    script = _template("LoomisGame.cs").replace("    // @simulation", indent(_template("Arcade.inc"), "    "))
    dependencies = {"com.unity.modules.imgui": "1.0.0"}
    if spatial:
        dependencies["com.unity.modules.physics"] = "1.0.0"
        world = _template("World.cs.inc") + "\n" + _template("World.inc")
        script = script.replace("    // @world", indent(world, "    "))
        script = script.replace("// @setup", "SetupWorld();").replace("// @sync", "SyncWorld();")
    script = script.replace("    // @layout", indent(_layout(spec, False, spatial), "    "))
    return unity_project(version, script, dependencies)


def unity_project(version, script, dependencies):
    scene = ENTRY["unity"]
    return {
        "Assets/Scripts/LoomisGame.cs": script,
        "Assets/Scripts/LoomisGame.cs.meta": f"fileFormatVersion: 2\nguid: {SCRIPT_ID}\n",
        scene: _template("Loomis.unity"),
        scene + ".meta": f"fileFormatVersion: 2\nguid: {SCENE_ID}\n",
        "Packages/manifest.json": json.dumps({"dependencies": dependencies}, indent=2),
        "ProjectSettings/ProjectVersion.txt": f"m_EditorVersion: {version}\n",
        "ProjectSettings/ProjectSettings.asset": """%YAML 1.1
%TAG !u! tag:unity3d.com,2011:
--- !u!129 &1
PlayerSettings:
  m_ObjectHideFlags: 0
  companyName: Loomis
  productName: LoomisGame
  activeInputHandler: 0
  defaultScreenWidth: 960
  defaultScreenHeight: 540
  runInBackground: 0
""",
        "ProjectSettings/EditorBuildSettings.asset": f"""%YAML 1.1
%TAG !u! tag:unity3d.com,2011:
--- !u!1045 &1
EditorBuildSettings:
  m_ObjectHideFlags: 0
  serializedVersion: 2
  m_Scenes:
  - enabled: 1
    path: {scene}
    guid: {SCENE_ID}
  m_configObjects: {{}}
""",
        ".gitignore": "/Library/\n/Temp/\n/Logs/\n/obj/\n/UserSettings/\n",
        "README.md": "# Unity 6\n\nOpen this folder as a project. Open Assets/Scenes/Loomis.unity, then Play. "
                     "Edit Assets/Scripts/LoomisGame.cs to change the game.\n",
    }


def _unreal(spec, version, spatial=False):
    sim = _template("Arcade.inc").replace("void Paint()", "template<class FDraw> void Paint(FDraw Box)")
    if spatial:
        sim += "\n" + _template("World.inc").replace("void CreateWorld()", "template<class FBlock> void CreateWorld(FBlock Block)")
    files = unreal_project(version)
    files.update({
        "Source/LoomisGame/LoomisArcade.h": "#pragma once\nstruct FLoomisArcade\n{\n"
             + indent(_layout(spec, True, spatial) + "\n" + sim, "    ") + "};\n",
        "Source/LoomisGame/LoomisMode.h": _template("LoomisMode.h"),
        "Source/LoomisGame/LoomisMode.cpp": _template("LoomisMode.cpp"),
    })
    if spatial:
        header = "Source/LoomisGame/LoomisMode.h"
        source = "Source/LoomisGame/LoomisMode.cpp"
        files[header] = files[header].replace("    FLoomisArcade Game;", """    FLoomisArcade Game;
    TMap<class UStaticMeshComponent*, int> Moving;
    void SetupWorld();
    void SyncWorld();""")
        files[source] = files[source].replace("// @setup", "SetupWorld();").replace("// @sync", "SyncWorld();")
        files[source] += """
#include "Camera/CameraActor.h"
#include "Camera/CameraComponent.h"
#include "Components/LightComponent.h"
#include "Components/StaticMeshComponent.h"
#include "Engine/DirectionalLight.h"
#include "Engine/StaticMesh.h"
#include "Materials/MaterialInstanceDynamic.h"

""" + _template("World.cpp.inc")
        files["README.md"] = files["README.md"].replace("in the HUD", "in a 3D scene")
    return files


def unreal_project(version):
    project = {"FileVersion": 3, "EngineAssociation": version, "Category": "Games",
               "Modules": [{"Name": "LoomisGame", "Type": "Runtime", "LoadingPhase": "Default"}]}
    files = {
        ENTRY["unreal"]: json.dumps(project, indent=2),
        "Config/DefaultEngine.ini": """[/Script/EngineSettings.GameMapsSettings]
GameDefaultMap=/Engine/Maps/Entry
EditorStartupMap=/Engine/Maps/Entry
GlobalDefaultGameMode=/Script/LoomisGame.LoomisMode
""",
        "Content/.gitkeep": "",
        "Source/LoomisGame/LoomisGame.Build.cs": """using UnrealBuildTool;
public class LoomisGame : ModuleRules
{
    public LoomisGame(ReadOnlyTargetRules Target) : base(Target)
    {
        // This small module needs no shared PCH. Avoid long intermediate paths
        // and the memory cost of compiling UnrealEd's shared header.
        PCHUsage = PCHUsageMode.NoPCHs;
        PublicDependencyModuleNames.AddRange(new[] { "Core", "CoreUObject", "Engine", "InputCore" });
    }
}
""",
        ".gitignore": "/Binaries/\n/Intermediate/\n/DerivedDataCache/\n/Saved/\n/.vs/\n*.sln\n",
        "README.md": "# Unreal Engine 5 · C++\n\nUse the C++ toolchain for your Unreal version. "
                     "Open LoomisGame.uproject and rebuild the module if prompted. Alternatively generate "
                     "project files and build LoomisGameEditor in Development Editor / Win64. "
                     "Play in the editor. Click inside the viewport to focus. "
                     "The game runs in the HUD on the engine Entry map. "
                     "Edit Source/LoomisGame/LoomisArcade.h for gameplay and LoomisMode.cpp for rendering.\n",
    }
    for suffix in ("", "Editor"):
        target = f"LoomisGame{suffix}"
        files[f"Source/{target}.Target.cs"] = f"""using UnrealBuildTool;
public class {target}Target : TargetRules
{{
    public {target}Target(TargetInfo Target) : base(Target)
    {{
        Type = TargetType.{suffix or 'Game'};
        DefaultBuildSettings = BuildSettingsVersion.Latest;
        IncludeOrderVersion = EngineIncludeOrderVersion.Latest;
        ExtraModuleNames.Add("LoomisGame");
    }}
}}
"""
    return files


def _version(engine, editor):
    parts = Path(editor).parts if editor else ()
    if engine == "unity":
        return next((p for p in reversed(parts) if re.fullmatch(r"(?:6000|202[23])\.\d+\.\d+f\d+", p)), "6000.0.40f1")
    return next((p[3:] for p in reversed(parts) if re.fullmatch(r"UE_5\.\d+", p)), "")


def build_native(spec, assets, root, *, engine, editor, request_id=None, series_name=None, dimension=None):
    if engine not in ENTRY or assets or getattr(spec, "assets", None):
        raise GameSpecError("Unsupported editor or material role.")
    root = Path(root).resolve()
    series = root / (series_name if series_name is not None else spec.game_id)
    if series.parent != root or series.name in {"", ".", ".."} or series.resolve() != series:
        raise GameSpecError("Invalid game directory.")
    series.mkdir(parents=True, exist_ok=True)
    revision = "rev-" + (request_id or uuid4()).hex[:16]
    target = series / revision
    canonical = json.dumps(spec.json_value(), ensure_ascii=False, indent=2) + "\n"
    metadata = dict(engine=engine, revision=revision, game_id=spec.game_id, playtest="not_run",
                    input_sha256=sha256(canonical.encode()).hexdigest())
    if dimension:
        metadata["dimension"] = dimension
    if request_id:
        metadata["request_id"] = str(request_id)
    if isinstance(spec, CollectionSpec):
        metadata["kind"] = "collection"
    # Windows treats Source and source as the same folder. Always use UE's casing.
    source = ("Source" if engine == "unreal" else "source") + "/game-spec.json"
    if os.path.lexists(target):
        paths = [target / name for name in ("loomis-build.json", ENTRY[engine], source)]
        if request_id and all(p.resolve() == p and p.is_file() for p in paths):
            try:
                if json.loads(_read_file(paths[0], 4096, "Build record")) == metadata:
                    return target
            except (OSError, ValueError, RecursionError):
                pass
        raise GameSpecError("A previous revision already exists.")
    version = _version(engine, editor)
    files = (_unity if engine == "unity" else _unreal)(spec, version, dimension == "3D")
    files[source] = canonical
    files["loomis-build.json"] = json.dumps(metadata, indent=2)
    files["README.md"] += ("\nMove with WASD or arrows. R restarts. "
                           "Collect all gems and reach the gate.\n" if isinstance(spec, CollectionSpec)
                           else "\nA/D to move, Space to jump, R to restart. Reach the green checkpoint, then the finish.\n")
    if dimension == "3D":
        if engine == "unity":
            files["Assets/Resources/Loomis.shader"] = _template("Loomis.shader")
        files["README.md"] = files["README.md"].replace("A/D to move", "WASD to move")
    files["README.md"] += "\nNew Loomis revisions rebuild from the saved design. Keep manual code edits in this revision.\n"
    with TemporaryDirectory(prefix=".stage-", dir=series) as tmp:
        stage = Path(tmp)
        for name, content in files.items():
            path = stage / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content.encode("utf-8"))
        if os.path.lexists(target):
            raise GameSpecError("Another revision was published.")
        stage.rename(target)
    return target

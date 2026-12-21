"""Compile known good and broken snapshots with explicitly selected local editors."""
import argparse
import json
from pathlib import Path
import sys
from time import monotonic

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from desktop.game_dev import _editor_environment
from desktop.source_check import check_godot, check_native
from worker.gamedev.source_project import SourceProject


def fixture(engine, dimension, broken):
    if engine == "godot4":
        name = "Main.gd"
        files = {name: f"extends Node{dimension}\nfunc _ready():\n    pass\n"}
    elif engine == "unity":
        name = "LoomisGame.cs"
        vector = "Vector2" if dimension == "2D" else "Vector3"
        files = {name: "using UnityEngine;\npublic sealed class LoomisGame : MonoBehaviour {\n"
                       f"    public {vector} Position;\n}}\n"}
    else:
        name = "LoomisMode.cpp"
        vector = "FVector2D" if dimension == "2D" else "FVector"
        files = {"LoomisMode.h": '#pragma once\n#include "CoreMinimal.h"\n'
                 '#include "GameFramework/GameModeBase.h"\n#include "LoomisMode.generated.h"\n'
                 'UCLASS()\nclass ALoomisMode : public AGameModeBase {\n    GENERATED_BODY()\n};\n',
                 name: '#include "LoomisMode.h"\n' + f'static_assert(sizeof({vector}) > 0);\n'}
    if broken:
        files[name] += "invalid_declaration = ;\n"
    return SourceProject("qa", engine, "Проверка " + dimension, files), name


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for engine in ("godot4", "unity", "unreal"):
        parser.add_argument("--" + engine, type=Path)
    args = parser.parse_args()
    if not any(vars(args).values()):
        parser.error("Select at least one editor")
    failed = False
    for engine, editor in vars(args).items():
        if not editor:
            continue
        editor = editor.resolve(strict=True)
        check = check_godot if engine == "godot4" else check_native
        for dimension in ("2D", "3D"):
            for broken in (False, True):
                project, name = fixture(engine, dimension, broken)
                started = monotonic()
                report = check(editor, project, _editor_environment(editor))
                ok = (report["status"] == "passed" if not broken else
                      report["status"] == "failed" and any(i.startswith(name + ":") for i in report["issues"]))
                failed |= not ok
                print(json.dumps(dict(engine=engine, dimension=dimension, broken=broken,
                                      seconds=round(monotonic()-started, 1), ok=ok, **report)), flush=True)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())

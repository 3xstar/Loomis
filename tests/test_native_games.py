"""Portable acceptance of the level compiler. Native editor QA is separate."""
from dataclasses import replace
import json
from pathlib import Path
import shutil
import subprocess
from uuid import uuid4

import pytest

from worker.gamedev.collection import collection_spec
from worker.gamedev.native import ENTRY, build_native
from worker.gamedev.spec import GameSpecError, load_spec


def level(mode):
    if mode == "parkour":
        return load_spec(Path(__file__).resolve().parents[1] / "docs/examples/godot-parkour.json")
    return collection_spec("room", {"title": "Станция", "grid": [
        "#"*20, "#PEC...............#", *(["#"+"."*18+"#"]*9), "#"*20]})


@pytest.mark.parametrize("engine", ["unity", "unreal"])
@pytest.mark.parametrize("mode", ["parkour","collection"])
@pytest.mark.parametrize("dimension", [None, "2D", "3D"])
def test_editable_native_project_keeps_manual_edits(tmp_path, engine, mode, dimension):
    spec = replace(level(mode), title='Станция "A" \\ 🚀')
    request_id = uuid4()
    editor = "Unity/Hub/Editor/6000.0.51f1/Editor/Unity.exe" if engine == "unity" else "UE_5.6/Engine/Binaries/Win64/UnrealEditor.exe"
    def build(value, rid=request_id):
        return build_native(value, {}, tmp_path, engine=engine, editor=editor, request_id=rid, series_name="Мой проект", dimension=dimension)
    folder = build(spec)
    assert (folder / ENTRY[engine]).is_file()
    manifest = json.loads((folder/"loomis-build.json").read_bytes())
    assert manifest.get("dimension") == dimension
    assert manifest["engine"] == engine and manifest["playtest"] == "not_run"
    source = folder / ("Source" if engine=="unreal" else "source")
    assert json.loads((source/"game-spec.json").read_bytes()) == spec.json_value()
    if engine=="unity":
        main = folder/"Assets/Scripts/LoomisGame.cs"
        meta = main.with_suffix(".cs.meta").read_text().split("guid: ")[1].strip()
        assert meta in (folder/ENTRY[engine]).read_text()
        assert "6000.0.51f1" in (folder/"ProjectSettings/ProjectVersion.txt").read_text()
        assert json.dumps(spec.title) in main.read_text()
        assert "void Advance(" in main.read_text() and "@layout" not in main.read_text()
    else:
        main = source/"LoomisGame/LoomisMode.cpp"
        assert json.loads((folder/ENTRY[engine]).read_bytes())["EngineAssociation"]=="5.6"
        assert (source/"LoomisGameEditor.Target.cs").is_file()
        assert "PCHUsageMode.NoPCHs" in (source/"LoomisGame/LoomisGame.Build.cs").read_text()
        assert "GlobalDefaultGameMode=/Script/LoomisGame.LoomisMode" in (folder/"Config/DefaultEngine.ini").read_text()
    assert ("SetupWorld();" in main.read_text()) == (dimension == "3D")
    if engine == "unity":
        assert (folder/"Assets/Resources/Loomis.shader").is_file() == (dimension == "3D")
    main.write_text("// manual edit")
    assert build(spec) == folder
    with pytest.raises(GameSpecError):
        build(replace(spec,title="Other"))
    revised = build(replace(spec,title="Other"),uuid4())
    assert revised != folder and (revised/ENTRY[engine]).is_file() and main.read_text()=="// manual edit"
    assert not list(folder.parent.glob(".stage-*"))


@pytest.mark.parametrize("mode", ["parkour","collection"])
def test_cpp_gameplay_without_editor(tmp_path,mode):
    compiler = shutil.which("g++") or shutil.which("clang++")
    if not compiler:
        pytest.skip("Optional C++17 compiler")
    folder = build_native(level(mode), {}, tmp_path, engine="unreal",editor=None)
    source = folder/"Source/LoomisGame"
    harness = tmp_path/"main.cpp"
    harness.write_text("""
#include "LoomisArcade.h"
#include <cassert>
int main() {
    FLoomisArcade G{};
    G.Restart();
    auto tick = [&](int h,int v=0,bool jump=false) { G.Advance(1.f/120,h,v,jump,false); };
    if (G.Collection) {
        tick(-1); assert(G.X==1);
        tick(1); assert(!G.Won && G.Collected==0);
        tick(0); tick(1); assert(G.Collected==1);
        tick(0); tick(-1); assert(G.Won);
    } else {
        tick(1,0,true);
        for (int i=0;i<100;i++) tick(1);
        assert(G.Reached && G.Ground==1 && !G.Won);
        for(int i=0;i<150;i++) tick(0);
        assert(G.Ground==1);
        for(int i=0;i<110;i++) tick(1);
        assert(G.Reached && G.X<440 && !G.Won);
        tick(1,0,true);
        for(int i=0;i<110;i++) tick(1);
        assert(G.Won);
    }
    int boxes=0;
    G.Paint([&](float,float,float w,float h,int){ assert(w>0 && h>0); ++boxes; });
    assert(boxes>10);
    G.Advance(1.f/60,0,0,false,true);
    assert(!G.Won && !G.Reached && G.Collected==0);
}
""")
    exe = tmp_path/"game-test.exe"
    subprocess.run([compiler, "-std=c++17","-Wall","-Wextra","-Werror","-I",str(source),str(harness),"-o",str(exe)],
                   check=True,timeout=30)
    subprocess.run([str(exe)],cwd=tmp_path,check=True,timeout=5)

"""Opt-in Unity/UE acceptance. Only run our freshly generated disposable fixtures."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
from time import monotonic, sleep

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from desktop.game_dev import _direct_file, _editor_binary, _editor_environment, _local_absolute
from worker.gamedev.collection import collection_spec
from worker.gamedev.native import ENTRY, build_native
from worker.gamedev.spec import load_spec

# These statements run inside the actual generated game class, in both languages.
# Only the disposable project gets this test method. No forced positions or state edits.
PARKOUR = """
    Advance(1.0f/120,1,0,true,false);
    for (int I=0; I<100; ++I) Advance(1.0f/120,1,0,false,false);
    if (!Reached || Ground!=1 || Won) return 11;
    bool Fell = false;
    bool Back = false;
    for (int I=0; I<150; ++I) {
        Advance(1.0f/120,1,0,false,false);
        if (Y > 475) Fell = true;
        if (Fell && Ground==1 && Reached && X==355 && Y==365) { Back = true; break; }
    }
    if (!Back) return 12;
    Advance(1.0f/120,1,0,true,false);
    for (int I=0; I<110; ++I) Advance(1.0f/120,1,0,false,false);
    if (!Won) return 13;
"""
ROOM = """
    Advance(1.0f/120,-1,0,false,false);
    if (X!=1 || Y!=1) return 21;
    Advance(1.0f/120,1,0,false,false);
    if (X!=2 || Won) return 22;
    Advance(1.0f/120,0,0,false,false);
    Advance(1.0f/120,1,0,false,false);
    if (X!=3 || Collected!=1 || Won) return 23;
    Advance(1.0f/120,0,0,false,false);
    Advance(1.0f/120,-1,0,false,false);
    if (!Won) return 24;
"""
END = """
    Advance(1.0f/60,0,0,false,true);
    if (Won || Reached || Collected!=0) return 31;
    return 0;
}
"""

UNITY_CHECK = """
#if UNITY_EDITOR
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;

[InitializeOnLoad]
public static class LoomisPlayCheck
{
    const string Key = "@TOKEN@";
    static LoomisPlayCheck() { EditorApplication.playModeStateChanged += StateChanged; }

    public static void Run()
    {
        var scene = EditorSceneManager.OpenScene("Assets/Scenes/Loomis.unity");
        var game = Object.FindFirstObjectByType<LoomisGame>();
        if (game == null || !game.enabled || game.gameObject.scene != scene)
            throw new System.Exception("Missing scene component before Play");
        SessionState.SetBool(Key,true);
        EditorApplication.EnterPlaymode();
    }

    static void StateChanged(PlayModeStateChange state)
    {
        if (state != PlayModeStateChange.EnteredPlayMode || !SessionState.GetBool(Key,false)) return;
        SessionState.SetBool(Key,false);
        EditorApplication.delayCall += Verify;
    }

    static void Verify()
    {
        int result = 90;
        try {
            var game = Object.FindFirstObjectByType<LoomisGame>();
            if (EditorApplication.isPlaying && game != null && game.isActiveAndEnabled && Camera.main != null)
                result = game.LoomisVerify();
        } catch (System.Exception exc) {
            Debug.LogException(exc);
        }
        Debug.Log(Key + "=" + result);
        EditorApplication.Exit(result);
    }
}
#endif
"""
UE_CHECK = """
    const int32 LoomisResult = Game.LoomisVerify();
    UE_LOG(LogTemp, Display, TEXT("@TOKEN@=%d"), LoomisResult);
    FPlatformMisc::RequestExit(false);
"""


def insert(path, anchor, extra):
    code = path.read_text(encoding="utf-8")
    if code.count(anchor) != 1:
        raise RuntimeError(f"Template changed, check QA hook in {path.name}")
    path.write_text(code.replace(anchor, extra + anchor), encoding="utf-8")


def prepare(root, engine, kind, editor, token, dimension=None):
    if kind == "parkour":
        spec = load_spec(ROOT / "docs/examples/godot-parkour.json")
        body = PARKOUR
    elif kind == "collection":
        spec = collection_spec("room", {"title":"Station", "grid":[
            "#"*20, "#PEC...............#", *(["#"+"."*18+"#"]*9), "#"*20]})
        body = ROOM
    else:
        raise ValueError("Unknown game type")
    if dimension == "3D" and kind == "parkour":
        body = """
    Advance(1.0f/60,0,-1,false,false);
    if (Depth<=0) return 41;
    Restart();
    if (Depth!=0) return 42;
""" + body
    folder = build_native(spec, {}, root, engine=engine, editor=editor, dimension=dimension)
    method = "int LoomisVerify()\n{" + body + END
    if engine == "unity":
        insert(folder/"Assets/Scripts/LoomisGame.cs", "    void Paint()", "    public " + method + "\n")
        hooks = folder/"Assets/Editor"
        hooks.mkdir()
        (hooks/"LoomisPlayCheck.cs").write_text(UNITY_CHECK.replace("@TOKEN@",token), encoding="utf-8")
    else:
        source = folder/"Source/LoomisGame"
        insert(source/"LoomisArcade.h", "    template<class FDraw>", "    " + method + "\n")
        insert(source/"LoomisMode.cpp", '#include "Engine/Canvas.h"', '#include "HAL/PlatformMisc.h"\n')
        insert(source/"LoomisMode.cpp", "\n}\n\nvoid ALoomisHUD::DrawHUD()", UE_CHECK.replace("@TOKEN@",token))
    return folder


def commands(editor, engine, project, log):
    if engine == "unity":
        return [("play", [editor,"-batchmode","-nographics","-projectPath",project,
                          "-executeMethod","LoomisPlayCheck.Run","-logFile",log])]
    # Build.bat is the installed engine's entry point. Never run a project-supplied build script.
    if tuple(p.lower() for p in editor.parts[-4:-1]) != ("engine", "binaries", "win64"):
        raise ValueError("Expected Engine/Binaries/Win64/UnrealEditor.exe")
    build = editor.parents[2]/"Build/BatchFiles/Build.bat"
    if not _direct_file(build):
        raise FileNotFoundError("Engine/Build/BatchFiles/Build.bat is missing")
    descriptor = project/ENTRY[engine]
    if any(re.search(r'[&|<>^%!"()\r\n]', str(path)) for path in (build,descriptor)):
        raise ValueError("Choose local UE and TEMP paths without cmd metacharacters")
    return [
        ("build", [build, "LoomisGameEditor","Win64","Development",f"-Project={descriptor}","-NoHotReloadFromIDE"]),
        ("play", [editor,descriptor,"-game","-unattended","-nullrhi","-nosound","-nosplash",
                  "-NoP4","-forcelogflush",f"-abslog={log}"]),
    ]


def execute(args, output, timeout):
    env = _editor_environment(args[0]) if args[0].name.casefold() == "unity.exe" else None
    with output.open("xb") as stream:
        process = subprocess.Popen([str(arg) for arg in args], cwd=Path(args[0]).parent,
                                   env=env, stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT)
        try:
            code = process.wait(timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            if process.poll() is None:
                if os.name == "nt":
                    try:
                        subprocess.run([Path(os.environ["SystemRoot"])/"System32/taskkill.exe",
                                        "/PID",str(process.pid),"/T","/F"],timeout=15,
                                       stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=15)
            raise
    if code:
        raise RuntimeError(f"{output.name} exit {code}")


def verify(log, token):
    if not log.is_file():
        raise RuntimeError("The editor did not write the runtime log")
    text = log.read_text(encoding="utf-8-sig",errors="replace")
    matches = re.findall(r"(?<!\w)" + re.escape(token) + r"=(\d+)[ \t]*\r?$",text,re.M)
    if matches != ["0"]:
        raise RuntimeError(f"Expected one successful runtime check, received {matches}")
    if re.search(r"(?im)error CS\d+|fatal error:|^.*LogWindows: Error:|^.*LogTemp: Error:|"
                 r"^(?:InvalidOperation|MissingReference|NullReference|TypeLoad)Exception:", text):
        raise RuntimeError("The editor reported an error")


@contextmanager
def temporary_project():
    directory = tempfile.TemporaryDirectory(prefix="loomis-play-")
    try:
        yield directory.name
    finally:
        # Unity's helper processes can briefly hold the project directory
        # open on Windows even after the editor has successfully exited.
        for attempt in range(21):
            try:
                directory.cleanup()
                break
            except OSError as error:
                if getattr(error, "winerror", None) != 32 or attempt == 20:
                    raise
                sleep(0.25)


def run_case(engine, kind, editor, output, timeout, dimension=None):
    started = monotonic()
    label = engine + "-" + kind
    token = "LOOMIS_PLAY_" + secrets.token_hex(12)
    record = dict(engine=engine,kind=kind,status="failed")
    if dimension:
        record["dimension"] = dimension
    try:
        if os.name != "nt":
            raise RuntimeError("Requires Windows and an installed editor")
        editor = editor.absolute()
        expected = "Unity.exe" if engine == "unity" else "UnrealEditor.exe"
        if (editor.name.lower() != expected.lower() or not _local_absolute(editor)
                or not _direct_file(editor) or not _editor_binary(editor)):
            raise ValueError(f"Select the installed {expected}")
        with temporary_project() as temp:
            project = prepare(Path(temp).resolve(),engine,kind,editor,token,dimension)
            log = output/(label+"-runtime.log")
            for stage, argv in commands(editor,engine,project,log):
                record["stage"] = stage
                execute(argv,output/(label+"-"+stage+".txt"),timeout)
            verify(log,token)
        record["status"] = "passed"
    except (ValueError,RuntimeError,OSError,subprocess.SubprocessError) as error:
        record["error"] = ("Timed out" if isinstance(error,subprocess.TimeoutExpired) else str(error))
    record["seconds"] = round(monotonic()-started,1)
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--unity",type=Path,help="Path to installed Unity.exe")
    parser.add_argument("--unreal",type=Path,help="Path to installed UnrealEditor.exe")
    parser.add_argument("--output",type=Path,required=True,help="New folder for private logs and summary.json")
    parser.add_argument("--dimension", choices=("2D", "3D"))
    parser.add_argument("--timeout",type=int,default=900,help="Seconds per build or editor invocation")
    args = parser.parse_args()
    if not (args.unity or args.unreal) or args.timeout < 1:
        parser.error("Choose at least one installed editor and a positive timeout")
    output = args.output.resolve()
    output.mkdir()
    results = []
    for engine, editor in (("unity",args.unity), ("unreal",args.unreal)):
        if not editor:
            continue
        for kind in ("parkour","collection"):
            row = run_case(engine,kind,editor,output,args.timeout,args.dimension)
            results.append(row)
            (output/"summary.json").write_text(json.dumps(results,indent=2),encoding="utf-8")
            print(json.dumps(row),flush=True)
    return int(any(row["status"] != "passed" for row in results))


if __name__ == "__main__":
    sys.exit(main())

"""Opt-in compiler checks on disposable project copies. No Play or log upload."""
from contextlib import contextmanager
import os
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from worker.gamedev.source_project import validate_project

ERROR = re.compile(r"SCRIPT ERROR:\s*(Parse Error|Compile Error|Compilation failed):?([^\r\n]*)"
                   r"\s+at: [^\n]*?\(res://([A-Za-z_][A-Za-z_0-9]*\.gd):(\d+)\)")
LOG_LIMIT = 65536


@contextmanager
def _scratch(prefix):
    # Unity helpers can retain handles for a short time after the editor exits.
    directory = TemporaryDirectory(prefix=prefix)
    try:
        # TEMP may use a Windows short name. Canonicalize only the parent
        # before creating files so that child link checks remain strict.
        folder = Path(directory.name)
        yield str(folder.parent.resolve(strict=True) / folder.name)
    finally:
        for attempt in range(41):
            try:
                directory.cleanup()
                break
            except OSError as error:
                if getattr(error, "winerror", None) not in (5, 32, 145) or attempt == 40:
                    raise
                sleep(0.25)


def check_godot(editor, project, env, seconds=35):
    """Check only the immutable generated scripts in a fresh directory, never a user's working tree."""
    if project.engine != "godot4":
        raise ValueError("Not a Godot project.")
    validate_project(project.json_value(), "godot4", project.game_id)
    scripts = sorted((n for n in project.files if n.endswith(".gd")), key=lambda n: (n != "Main.gd", n))
    end = monotonic() + seconds
    result = {"status": "incomplete", "checked": 0, "total": len(scripts), "issues": []}
    with _scratch(prefix="loomis-gdcheck-") as directory:
        root = Path(directory)
        home = root / "home"
        home.mkdir()
        private = {**env, **{key: str(home) for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                   "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "TEMP", "TMP", "TMPDIR")}}
        (root / "project.godot").write_bytes(b"config_version=5\n")
        for name, text in project.files.items():
            (root / name).write_bytes(text.encode("utf-8"))
        for name in scripts:
            remaining = end - monotonic()
            if remaining <= 0:
                return result
            log = root / "check.log"
            log.unlink(missing_ok=True)
            with (root / "output.txt").open("w+b") as output:
                try:
                    code = subprocess.run(
                        [str(editor), "--headless", "--path", str(root), "--log-file", str(log),
                         "--check-only", "--script", "res://" + name],
                        cwd=root, env=private, shell=False, stdin=subprocess.DEVNULL,
                        stdout=output, stderr=subprocess.STDOUT, timeout=min(remaining, 12),
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).returncode
                except (OSError, subprocess.TimeoutExpired):
                    return result
                output.seek(0)
                data = output.read(LOG_LIMIT + 1)
            if log.is_file() and not log.is_symlink():
                with log.open("rb") as stream:
                    data += b"\n" + stream.read(LOG_LIMIT + 1)
            if len(data) > LOG_LIMIT:
                return result
            text = data.decode("utf-8", "replace")
            if "Godot Engine v4." not in text:
                return result
            if code or "ERROR:" in text:
                for kind, _, file, line in ERROR.findall(text):
                    if file not in scripts or len(line) > 7:
                        continue
                    # Only known identifiers, locations and fixed categories leave the process.
                    issue = f"{file}:{line}: {kind}"
                    if issue not in result["issues"]:
                        result["issues"].append(issue)
                    if len(result["issues"]) == 5:
                        break
                if result["issues"]:
                    result["status"] = "failed"
                return result
            result["checked"] += 1
        result["status"] = "passed"
        return result


def native_report(engine, files, text, code, evidence):
    """Only share locations in game files and stable compiler codes, never raw logs/paths."""
    report = {"status": "incomplete", "checked": 0, "total": len(files), "issues": []}
    pattern = (r"(?<![\w.])([a-zA-Z_]\w*\.cs)\((\d{1,7})(?:,\d+)?\)\s*:\s*(?:error|ошибка)\s+(CS\d{4})\b"
               if engine == "unity" else
               r"(?<![\w.])([a-zA-Z_]\w*\.(?:cpp|h))\((\d{1,7})(?:,\d+)?\)\s*:\s*(?:fatal error|error|фатальная ошибка|неустранимая ошибка|ошибка)\s+(C\d{4})\b")
    for name, line, kind in re.findall(pattern, text, re.IGNORECASE):
        kind = kind.upper()
        issue = f"{name}:{line}: {kind}"
        if name in files and issue not in report["issues"]:
            report["issues"].append(issue)
        if len(report["issues"]) == 5:
            break
    if report["issues"]:
        report["status"] = "failed"
    elif code == 0 and evidence and not re.search(r"(?im)\b(?:error|ошибка) (?:CS?|LNK)\d+\b|compilation failed|scripts have compiler errors", text):
        report.update(status="passed", checked=len(files))
    return report


def _run_native(command, work, env, output, timeout):
    with output.open("xb") as stream:
        process = subprocess.Popen([str(arg) for arg in command], cwd=work, env=env, shell=False,
                                   stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            return process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            if process.poll() is None and os.name == "nt":
                try:
                    subprocess.run([Path(os.environ["SystemRoot"]) / "System32/taskkill.exe",
                                    "/PID", str(process.pid), "/T", "/F"], timeout=12,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except (KeyError, OSError, subprocess.TimeoutExpired):
                    pass
            if process.poll() is None:
                process.kill()
                process.wait(timeout=10)
            raise


_LUA_LITERAL = re.compile(
    r"""(?:--)?\[(=*)\[|--[^\n]*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\x60(?:\\.|[^\x60\\])*\x60""",
    re.S,
)


def _luau_code(text):
    """Mask comments and literal contents without moving line or column numbers."""
    chunks, offset = [], 0
    while match := _LUA_LITERAL.search(text, offset):
        chunks.append(text[offset:match.start()])
        offset = match.end()
        if match[1] is not None:
            end = "]" + match[1] + "]"
            stop = text.find(end, offset)
            offset = len(text) if stop < 0 else stop + len(end)
        chunks.append(re.sub(r"[^\n]", " ", text[match.start():offset]))
    return "".join(chunks) + text[offset:]


def luau_warnings(files):
    """Advisory only. Dynamic object creation and aliases require a Studio playtest."""
    warnings = []
    single = len(files) == 1
    for name, text in sorted(files.items()):
        masked = _luau_code(text).split("\n")
        first = next((n for n, part in enumerate(masked, 1) if part.strip()), None)
        creates_instances = "Instance.new" in text
        color_tables = set()
        server = name.endswith(".server.luau")
        for number, line in enumerate(text.split("\n"), 1):
            code = masked[number - 1]
            kind = None
            # Common generated pattern: an array of Color3 values assigned by index.
            if assignment := re.match(r"^\s*(?:local\s+)?(\w+)\s*=(?!=)\s*(.*)", code):
                key, value = assignment.groups()
                color_tables.discard(key)
                if re.match(r"\{\s*Color3\s*\.", value):
                    color_tables.add(key)
            indexed = re.search(r"\.BrickColor\s*=\s*(\w+)\s*\[[^\]]+\]\s*;?\s*$", code)
            if (re.search(r"\.BrickColor\s*=\s*Color3\s*\.", code)
                    or (indexed and indexed[1] in color_tables)):
                kind = "BrickColorType"
            elif server and re.search(r"\.LocalPlayer\b", code) and re.search(
                    r"""\b(?:Players|game\s*:\s*GetService\(\s*["']Players["']\s*\))\s*\.LocalPlayer\b""", line):
                kind = "ServerLocalPlayer"
            elif re.search(r"\bInstance\.new\s*\(", code) and re.search(
                    r"""\bInstance\.new\s*\(\s*["']Baseplate["']""", line):
                kind = "InvalidBaseplate"
            elif single and server and number == first and re.match(
                    r"""^\s*(?:game\.Workspace|workspace):WaitForChild\(\s*["']\w+["']\s*\)\s*$""", line
            ):
                kind = "MissingWorldObject"
            elif single and server and re.search(
                    r"\bgame\.ReplicatedStorage\.\w+\.ClickDetector\b", code
            ) and not creates_instances:
                kind = "MissingSharedObject"
            if kind:
                warnings.append(f"{name}:{number}: {kind}")
                if len(warnings) == 5:
                    return warnings
    return warnings


def check_luau(compiler, project, env):
    """Official luau-compile --null parses and compiles, without executing a place."""
    validate_project(project.json_value(), "roblox-studio", project.game_id)
    report = {"status": "incomplete", "checked": 0, "total": len(project.files), "issues": []}
    if compiler.name.casefold() != "luau-compile.exe":
        return report
    try:
        with _scratch(prefix="loomis-luau-") as directory:
            root = Path(directory)
            for name, text in project.files.items():
                (root / name).write_bytes(text.encode("utf-8"))
            output = root / "compiler.txt"
            code = _run_native([compiler, "--null", *sorted(project.files)], root, env, output, 35)
            if not output.is_file() or output.resolve() != output or output.stat().st_size > LOG_LIMIT:
                return report
            text = output.read_text(encoding="utf-8", errors="replace")
            for name, line, kind in re.findall(
                    r"(?m)^(?:\.[\\/])?([A-Za-z_][\w.]*\.luau)\((\d{1,7}),\d+\): (SyntaxError|CompileError):", text):
                issue = f"{name}:{line}: {kind}"
                if name in project.files and issue not in report["issues"]:
                    report["issues"].append(issue)
                    if len(report["issues"]) == 5:
                        break
            if report["issues"]:
                report["status"] = "failed"
            elif code == 0 and re.fullmatch(r"Compiled \d+ KLOC into \d+ KB bytecode \(read [^\n]+\)\s*", text):
                report.update(status="passed", checked=len(project.files))
                if warnings := luau_warnings(project.files):
                    report["warnings"] = warnings
    except (OSError, RuntimeError, subprocess.SubprocessError):
        pass
    return report


def check_native(editor, project, env):
    """Reconstruct only from a reviewed snapshot and bundled templates. No copied binaries or project hooks."""
    from worker.gamedev.source_project import project_files

    engine = project.engine
    if engine not in {"unity", "unreal"}:
        raise ValueError("Unsupported native project.")
    validate_project(project.json_value(), engine, project.game_id)
    fallback = {"status": "incomplete", "checked": 0, "total": len(project.files), "issues": []}
    try:
        with _scratch(prefix="loomis-compile-") as directory:
            root = Path(directory)
            work = root / "Project"
            for name, text in project_files(project, editor).items():
                path = work / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
            log = root / "editor.log"
            output = root / "compiler.txt"
            if engine == "unity":
                # A successful editor exit alone does not establish script compilation.
                marker = work / "Library/LoomisCompile.ok"
                probe = work / "Assets/Editor/LoomisCompileCheck.cs"
                probe.parent.mkdir()
                probe.write_text(
                    'using System.IO; using UnityEditor; using UnityEngine;\n'
                    'public static class LoomisCompileCheck { public static void Check() {\n'
                    'if (EditorApplication.isCompiling) '
                    '{ EditorApplication.Exit(2); return; }\n'
                    'File.WriteAllText(Path.Combine(Application.dataPath, "../Library/LoomisCompile.ok"), "ok");\n'
                    '} }\n', encoding="utf-8")
                command = [editor, "-batchmode", "-nographics", "-quit", "-projectPath", work,
                           "-executeMethod", "LoomisCompileCheck.Check", "-logFile", log]
            else:
                if tuple(p.lower() for p in editor.parts[-4:-1]) != ("engine", "binaries", "win64"):
                    return fallback
                tool = editor.parents[2] / "Binaries/DotNET/UnrealBuildTool/UnrealBuildTool.exe"
                if not tool.is_file() or tool.resolve() != tool:
                    return fallback
                command = [tool, "LoomisGameEditor", "Win64", "Development",
                           "-Project=" + str(work / "LoomisGame.uproject"), "-NoHotReloadFromIDE", "-NoUBTMakefiles"]
                marker = work / "Binaries/Win64/UnrealEditor-LoomisGame.dll"
            code = _run_native(command, work, env, output, 300 if engine == "unity" else 600)
            text = ""
            for path in (log, output):
                if path.is_file() and path.resolve() == path:
                    with path.open("rb") as stream:
                        data = stream.read(4 * 1024 * 1024 + 1)
                    if len(data) > 4 * 1024 * 1024:
                        return fallback
                    try:
                        text += data.decode("utf-8-sig") + "\n"
                    except UnicodeDecodeError:
                        text += data.decode("mbcs" if os.name == "nt" else "cp1251", "replace") + "\n"
            evidence = marker.is_file() and marker.resolve() == marker and marker.stat().st_size > 0
            if engine == "unity" and evidence:
                evidence = marker.stat().st_size == 2 and marker.read_bytes() == b"ok"
            return native_report(engine, project.files, text, code, evidence)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return fallback

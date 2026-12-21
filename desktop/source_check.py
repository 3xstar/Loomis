"""Opt-in, bounded Godot syntax check. No import, editor launch, Play or log upload."""
import os
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from worker.gamedev.source_project import validate_project

ERROR = re.compile(r"SCRIPT ERROR:\s*(Parse Error|Compile Error|Compilation failed):?([^\r\n]*)"
                   r"\s+at: [^\n]*?\(res://([A-Za-z_][A-Za-z_0-9]*\.gd):(\d+)\)")
LOG_LIMIT = 65536


def check_godot(editor, project, env, seconds=35):
    """Check only the immutable generated scripts in a fresh directory, never a user's working tree."""
    if project.engine != "godot4":
        raise ValueError("Not a Godot project.")
    validate_project(project.json_value(), "godot4", project.game_id)
    scripts = sorted((n for n in project.files if n.endswith(".gd")), key=lambda n: (n != "Main.gd", n))
    end = monotonic() + seconds
    result = {"status": "incomplete", "checked": 0, "total": len(scripts), "issues": []}
    with TemporaryDirectory(prefix="loomis-gdcheck-") as directory:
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

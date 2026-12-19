"""Local, opt-in installation of fixed Windows packages. No model-supplied commands."""
import os
import subprocess
from pathlib import Path

from backend.release import PROFILE_FOLDER
from threading import Lock

from worker.tools import resolve_tool_binary

PACKAGES = {
    "pytest": "pip · pytest (--user)", "tsc": "npm · typescript (Loomis)",
    "node": "OpenJS.NodeJS.LTS", "npm": "OpenJS.NodeJS.LTS", "python": "Python.Python.3.12",
    "git": "Git.Git", "dotnet": "Microsoft.DotNet.SDK.10", "sqlcmd": "Microsoft.Sqlcmd",
    "go": "GoLang.Go", "java": "Microsoft.OpenJDK.21", "javac": "Microsoft.OpenJDK.21",
    "cmake": "Kitware.CMake", "docker": "Docker.DockerDesktop", "godot": "GodotEngine.GodotEngine",
    "rust": "Rustlang.Rustup", "rustc": "Rustlang.Rustup", "cargo": "Rustlang.Rustup",
}
_INSTALL_LOCK = Lock()


def installation_command(package, winget, root):
    if package == PACKAGES["pytest"]:
        python = resolve_tool_binary("python", update_path=False)
        if not python or python.suffix.lower() != ".exe":
            return None
        return [str(python), "-I", "-m", "pip", "--isolated", "install", "--user", "--only-binary=:all:",
                "--disable-pip-version-check", "--no-input", "--index-url", "https://pypi.org/simple", "pytest"]
    if package == PACKAGES["tsc"]:
        node = resolve_tool_binary("node", update_path=False)
        if not node or node.suffix.lower() != ".exe":
            return None
        cli = node.parent / "node_modules/npm/bin/npm-cli.js"
        if not cli.is_file():
            return None
        return [str(node), str(cli), "install", "--prefix", str(root / f"{PROFILE_FOLDER}/Tools/TypeScript"),
                "--ignore-scripts", "--no-audit", "--no-fund", "--registry=https://registry.npmjs.org", "typescript"]
    if not winget.is_file():
        return None
    return [str(winget), "install", "--source", "winget", "--exact", "--id", package,
            "--no-upgrade", "--disable-interactivity"]


def install(names, confirm, current, english=False):
    if (not isinstance(names, list) or not 1 <= len(names) <= len(PACKAGES)
            or any(not isinstance(k, str) or k not in PACKAGES for k in names)):
        return {"ok": False, "code": "unsupported"}
    if not _INSTALL_LOCK.acquire(blocking=False):
        return {"ok": False, "code": "busy"}
    try:
        root = Path(os.environ.get("LOCALAPPDATA", ""))
        winget = root / "Microsoft/WindowsApps/winget.exe"
        if os.name != "nt" or not root.is_absolute() or not root.is_dir():
            return {"ok": False, "code": "winget"}
        ids = list(dict.fromkeys(PACKAGES[name] for name in names))
        ids.sort(key=lambda package: package in (PACKAGES["pytest"], PACKAGES["tsc"]))
        message = ("Install these packages on this PC using WinGet, pip or npm?"
                   if english else "Установить эти пакеты на этот ПК через WinGet, pip или npm?")
        if not current() or not confirm("Loomis", message + "\n\n" + "\n".join(ids)):
            return {"ok": False, "code": "cancelled"}
        failed = []
        for package in ids:
            if not current():
                return {"ok": False, "code": "cancelled"}
            try:
                argv = installation_command(package, winget, root)
                if not argv:
                    failed.append(package)
                    continue
                result = subprocess.run(
                    argv,
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    shell=False, cwd=root, timeout=900, creationflags=subprocess.CREATE_NO_WINDOW,
                )
            except subprocess.TimeoutExpired:
                # The installer may still be running. Never retry an unknown outcome.
                return {"ok": False, "code": "timeout"}
            except OSError:
                return {"ok": False, "code": "winget"}
            if result.returncode:
                failed.append(package)
        return {"ok": not failed, "code": "failed" if failed else "done", "failed": failed}
    finally:
        _INSTALL_LOCK.release()

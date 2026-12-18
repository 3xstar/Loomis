"""Local, opt-in installation of fixed Windows packages. No model-supplied commands."""
import os
import subprocess
from pathlib import Path
from threading import Lock

PACKAGES = {
    "node": "OpenJS.NodeJS.LTS", "npm": "OpenJS.NodeJS.LTS", "python": "Python.Python.3.12",
    "git": "Git.Git", "dotnet": "Microsoft.DotNet.SDK.10", "sqlcmd": "Microsoft.Sqlcmd",
    "go": "GoLang.Go", "java": "Microsoft.OpenJDK.21", "javac": "Microsoft.OpenJDK.21",
    "cmake": "Kitware.CMake", "docker": "Docker.DockerDesktop", "godot": "GodotEngine.GodotEngine",
    "rust": "Rustlang.Rustup", "rustc": "Rustlang.Rustup", "cargo": "Rustlang.Rustup",
}
_INSTALL_LOCK = Lock()


def install(names, confirm, current, english=False):
    if (not isinstance(names, list) or not 1 <= len(names) <= len(PACKAGES)
            or any(not isinstance(k, str) or k not in PACKAGES for k in names)):
        return {"ok": False, "code": "unsupported"}
    if not _INSTALL_LOCK.acquire(blocking=False):
        return {"ok": False, "code": "busy"}
    try:
        root = Path(os.environ.get("LOCALAPPDATA", ""))
        winget = root / "Microsoft/WindowsApps/winget.exe"
        if os.name != "nt" or not root.is_absolute() or not winget.is_file():
            return {"ok": False, "code": "winget"}
        ids = list(dict.fromkeys(PACKAGES[name] for name in names))
        message = ("Install these packages on this PC with Windows Package Manager?"
                   if english else "Установить эти пакеты на этот ПК через диспетчер пакетов Windows?")
        if not current() or not confirm("Loomis · WinGet", message + "\n\n" + "\n".join(ids)):
            return {"ok": False, "code": "cancelled"}
        failed = []
        for package in ids:
            if not current():
                return {"ok": False, "code": "cancelled"}
            try:
                result = subprocess.run(
                    [str(winget), "install", "--source", "winget", "--exact", "--id", package,
                     "--no-upgrade", "--disable-interactivity"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    shell=False, cwd=winget.parent, timeout=900, creationflags=subprocess.CREATE_NO_WINDOW,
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

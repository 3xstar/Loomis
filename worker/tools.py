"""Resolve host CLI tools for environment checks and project commands."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import shutil
import sys
from fnmatch import fnmatch
from pathlib import Path

from backend.release import PROFILE_FOLDER
from threading import Lock

from worker.processes import ToolBlocked, preflight_check_tool

# Plan output is untrusted. Only identifiers are accepted, never shell fragments.
PROBES = ThreadPoolExecutor(max_workers=4, thread_name_prefix="loomis-probe")
TOOL_ALIASES = {"nodejs": "node", "node.js": "node", ".net": "dotnet",
                ".net sdk": "dotnet", "python3": "python", "godot4": "godot",
                "typescript": "tsc", "node js": "node"}


def declared_tools(plan):
    names = {}
    for line in re.findall(r"^[ \t]*(?:[-*] )?[*`]*REQUIRED_TOOLS[*`]*:[ \t]*([^\r\n]*)",
                           plan or "", re.MULTILINE | re.IGNORECASE):
        for item in line.split(","):
            name = item.strip(" *`\t").lower().removesuffix(".exe")
            name = TOOL_ALIASES.get(name, name)
            if name and name not in {"none", "нет", "n/a", "-"}:
                if name in {"pytest", "pip"}:
                    names["python"] = None
                if name in {"tsc", "npm"}:
                    names["node"] = None
                names[name] = None
    return names


TOOL_BINARIES = {
    "unity": ("unity",),
    "godot": ("godot", "godot4", "Godot*_console.exe", "Godot*.exe"),
    "node": ("node",),
    "tsc": ("tsc",),
    "pytest": ("pytest",),
    "curl": ("curl",),
    "go": ("go",),
    "cargo": ("cargo",),
    "cmake": ("cmake",),
    "javac": ("javac",),
    "rustc": ("rustc",),
    "npm": ("npm",),
    "git": ("git",),
    "python": ("python", "python3"),
    "dotnet": ("dotnet",),
    "sqlcmd": ("sqlcmd",),
    "gcc": ("gcc",),
    "java": ("java",),
    "rust": ("rustc",),
    "docker": ("docker",),
}

WINDOWS_TOOL_LOCATIONS = {
    "unity": ("Unity/Hub/Editor/*/Editor", "Unity/Editor"),
    "godot": ("Godot", "Godot/*", "Microsoft/WinGet/Links"),
    "node": ("nodejs", "Programs/nodejs", "nvm/v*", "fnm/node-versions/*/installation"),
    "npm": ("nodejs", "Programs/nodejs", "npm", "nvm/v*", "fnm/node-versions/*/installation"),
    "git": ("Git/cmd", "Git/bin", "Programs/Git/cmd", "Programs/Git/bin"),
    "python": ("Programs/Python/Python*", "Python*", "Python/Python*"),
    "pytest": ("Python/Python*/Scripts", "Programs/Python/Python*/Scripts"),
    "tsc": (f"{PROFILE_FOLDER}/Tools/TypeScript/node_modules/.bin", "npm"),
    "go": ("Go/bin", "Programs/Go/bin"),
    "cmake": ("CMake/bin",),
    "javac": ("Java/*/bin", "Eclipse Adoptium/*/bin", "Microsoft/jdk*/bin"),
    "dotnet": ("dotnet",),
    "sqlcmd": ("Microsoft SQL Server/Client SDK/ODBC/*/Tools/Binn", "sqlcmd"),
    "gcc": ("mingw*/bin", "msys64/ucrt64/bin", "msys64/mingw64/bin"),
    "java": ("Java/*/bin", "Eclipse Adoptium/*/bin", "Microsoft/jdk*/bin", "Amazon Corretto/*/bin"),
    "docker": ("Docker/Docker/resources/bin", "Docker/resources/bin", "Programs/Docker/Docker/resources/bin", "Docker/bin"),
}

TOOL_NAME = re.compile(r"[a-z0-9][a-z0-9_+-]{0,63}")
WINDOWS_EXTENSIONS = (".exe", ".cmd", ".bat", ".com")
INSTALL_SUBDIRECTORIES = ("", "resources/bin", "bin", "cmd", "Editor")
PATH_LOCK = Lock()
HOST_TOOL_PATHS = {}


def add_to_path(directories):
    with PATH_LOCK:
        entries = os.environ.get("PATH", "").split(os.pathsep)
        seen = {os.path.normcase(os.path.normpath(entry.strip('"'))) for entry in entries if entry}
        for directory in directories:
            entry = str(directory)
            key = os.path.normcase(os.path.normpath(entry))
            if entry and key not in seen:
                entries.append(entry)
                seen.add(key)
        os.environ["PATH"] = os.pathsep.join(filter(None, entries))


def registry_value(hive, key, value, view=0):
    import winreg

    try:
        with winreg.OpenKey(hive, key, 0, winreg.KEY_READ | view) as registry_key:
            result, _ = winreg.QueryValueEx(registry_key, value)
    except OSError:
        return ""
    return result if isinstance(result, str) else ""


def refresh_windows_path():
    if os.name != "nt":
        return
    import winreg

    for hive, key in (
        (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
        (winreg.HKEY_CURRENT_USER, r"Environment"),
    ):
        raw = registry_value(hive, key, "Path")
        expanded = winreg.ExpandEnvironmentStrings(raw)
        directories = (entry.strip().strip('"') for entry in expanded.split(os.pathsep))
        add_to_path(directory for directory in directories if os.path.isabs(directory))


def legacy_tool_paths():
    from backend.settings import PROFILE_ROOT

    try:
        preferences = json.loads((PROFILE_ROOT / "desktop_preferences.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    paths = preferences.get("customToolPaths") if isinstance(preferences, dict) else None
    return paths if isinstance(paths, dict) else {}


def binary_patterns(tool):
    for name in TOOL_BINARIES.get(tool, (tool,)):
        if os.name == "nt" and not Path(name).suffix:
            for extension in ((".exe",) if tool in {"docker", "git"} else WINDOWS_EXTENSIONS):
                yield name + extension
        else:
            yield name


def usable_binary(path, tool):
    if tool == "python" and path.parent.name.casefold() == "windowsapps":
        return False
    try:
        return path.is_file() and os.access(path, os.X_OK)
    except OSError:
        return False


def binary_in_directory(directory, tool):
    for pattern in binary_patterns(tool):
        try:
            candidates = sorted(directory.glob(pattern), reverse=True) if "*" in pattern else (directory / pattern,)
        except OSError:
            return None
        for candidate in candidates:
            if usable_binary(candidate, tool):
                return candidate
    return None


def resolve_selected_binary(tool, value):
    if not TOOL_NAME.fullmatch(tool) or not isinstance(value, str) or not value:
        return None
    try:
        selected = Path(os.path.expandvars(value.strip().strip('"'))).expanduser()
        if not selected.is_absolute() or (os.name == "nt" and selected.drive.startswith("\\")):
            return None
        if os.name == "nt" and selected.resolve(strict=True).drive.startswith("\\"):
            return None
        if selected.is_file():
            if any(fnmatch(selected.name, pattern) for pattern in binary_patterns(tool)) and usable_binary(selected, tool):
                return selected
            selected = selected.parent
        elif not selected.is_dir():
            return None
        for root in (selected, *selected.parents):
            if root == root.parent and root != selected:
                break
            for subdirectory in INSTALL_SUBDIRECTORIES:
                if binary := binary_in_directory(root / subdirectory, tool):
                    return binary
    except (OSError, ValueError, RuntimeError):
        return None
    return None


def windows_installation_binary(tool):
    import winreg

    app_paths = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
    for filename in binary_patterns(tool):
        if "*" in filename:
            continue
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
                value = registry_value(hive, app_paths + "\\" + filename, "", view)
                candidate = Path(os.path.expandvars(value.strip().strip('"')))
                if candidate.is_absolute() and usable_binary(candidate, tool):
                    return candidate

    roots = dict.fromkeys(filter(None, (
        os.environ.get("ProgramW6432"), os.environ.get("ProgramFiles"),
        os.environ.get("ProgramFiles(x86)"), os.environ.get("LOCALAPPDATA"), os.environ.get("APPDATA"),
        os.environ.get("SystemDrive", "C:") + "/Program Files",
        os.environ.get("SystemDrive", "C:") + "/Program Files (x86)",
    )))
    for root in roots:
        for pattern in (*WINDOWS_TOOL_LOCATIONS.get(tool, ()), "Microsoft/WinGet/Links"):
            try:
                directories = sorted(Path(root).glob(pattern), reverse=True)
            except OSError:
                continue
            for directory in directories:
                if binary := binary_in_directory(directory, tool):
                    return binary

    extra = {
        "gcc": (Path(os.environ.get("SystemDrive", "C:") + "/"),),
        "java": (Path(os.environ["JAVA_HOME"]) / "bin",) if os.environ.get("JAVA_HOME") else (),
        "rust": (Path(os.environ.get("CARGO_HOME", Path.home() / ".cargo")) / "bin",),
    }
    for directory in extra.get(tool, ()):
        if tool == "gcc":
            for pattern in WINDOWS_TOOL_LOCATIONS[tool]:
                for folder in directory.glob(pattern):
                    if binary := binary_in_directory(folder, tool):
                        return binary
        elif binary := binary_in_directory(directory, tool):
            return binary
    if tool == "python" and not getattr(sys, "frozen", False):
        candidate = Path(sys.executable)
        if usable_binary(candidate, tool):
            return candidate
    return None


def path_binary(tool):
    names = TOOL_BINARIES.get(tool, (tool,))
    for name in names:
        if "*" not in name and (value := shutil.which(name)):
            candidate = Path(value)
            # Python 3.11 also searches the current directory on Windows.
            if os.name != "nt" or (
                (tool not in {"docker", "git"} or candidate.suffix.lower() == ".exe")
                and candidate.is_absolute() and usable_binary(candidate, tool)
                and any(candidate.parent == Path(entry.strip('"'))
                        for entry in os.get_exec_path() if os.path.isabs(entry.strip('"')))
            ):
                return candidate.absolute()
    if os.name == "nt":
        for entry in os.get_exec_path():
            directory = Path(entry.strip('"'))
            if directory.is_absolute() and (binary := binary_in_directory(directory, tool)):
                return binary
    return None


def resolve_tool_binary(tool_name, custom_paths=None, *, update_path=True, refresh_path=True):
    if not TOOL_NAME.fullmatch(tool_name):
        return None
    paths = {**legacy_tool_paths(), **HOST_TOOL_PATHS} if custom_paths is None else custom_paths
    binary = resolve_selected_binary(tool_name, paths.get(tool_name))
    if binary is None:
        if refresh_path:
            refresh_windows_path()
        binary = path_binary(tool_name)
        if binary is None and os.name == "nt":
            binary = windows_installation_binary(tool_name)
    if binary is not None and update_path:
        add_to_path((binary.parent,))
    return binary


def tool_status(tool, binary):
    ready = binary is not None
    if ready:
        try:
            asyncio.run(preflight_check_tool(tool, binary=binary, strict=True))
        except (OSError, ToolBlocked):
            ready = False
    status = "Не найден"
    if binary is not None:
        status = "Найден" if ready else (
            "Найден (запустите Docker Desktop)" if tool == "docker" else "Найден, но не отвечает"
        )
    if tool == "sqlcmd" and ready:
        status = "Клиент найден. Подключение к SQL Server не проверялось."
    if tool == "dotnet" and binary and not ready:
        status = "dotnet найден. Проверьте установку .NET SDK."
    return {"tool": tool, "installed": binary is not None, "ready": ready, "status": status}

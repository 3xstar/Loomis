"""Native account-owned game files. Design requests use the embedded backend."""

import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
from datetime import datetime, timezone
from hashlib import file_digest, sha256
from itertools import islice
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory, mkdtemp
from threading import Lock
from time import monotonic
from uuid import UUID, uuid4, uuid5

from worker.gamedev import GameSpecError, build_roblox_parkour
from worker.gamedev.collection import COLLECTION, read_collection
from desktop.folders import open_in_explorer
from worker.gamedev.universal import ENGINES
from worker.gamedev.source_project import MAX_FILES, MAX_PROJECT, PROJECT_ENTRY, SOURCE, source_filename, build_source, validate_project, with_source_edits, source_context
from worker.gamedev.native import ENTRY, build_native
from worker.gamedev.generate import _editable, _request_text
from worker.gamedev.godot import _build_validated_spec
from worker.gamedev.roblox import _build_roblox_spec
from worker.gamedev.spec import ASSET_PATHS, MAX_SPEC_BYTES, _name, _read_file, load_asset, load_assets, load_spec, parse_spec

logger = logging.getLogger(__name__)
_REVISION = re.compile(r"rev-[0-9a-f]{16}\Z")
_TOKEN = re.compile(r"[0-9a-f]{32}\Z")
_GODOT = re.compile(r"(?:godot4?|godot_v4\.[0-9][a-z0-9._-]{0,100})(?:\.exe)?\Z", re.IGNORECASE)
_ACTIVE_SAVE = "loomis-active-save.json"
_REMOVED_GAME = ".loomis-removed"
_HELD_RESULT = ".ready-design"
_MAX_DELETE_ENTRIES = 150_000
_MAX_RECENT = 100
_MAX_SCAN = 512
_MAX_CATALOG_REVISION_ENTRIES = 4096
_MAX_CHOICES = 24
_MAX_MATERIAL_ITEMS = 256
_MAX_MATERIAL_FILE = 32 * 1024 * 1024
_MAX_MATERIAL_TOTAL = 128 * 1024 * 1024
_WINDOWS_RESERVED = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)", re.I)
_EDITOR_SCAN_LIMIT = 48
_ADDITIONAL_EDITORS = {"unity": "Unity.exe", "unreal": "UnrealEditor.exe"}
_STUDIO_EXES = ("RobloxStudioBeta.exe", "RobloxStudio.exe")
_STUDIO_VERSION = re.compile(r"version-[a-f0-9]{8,40}\Z", re.IGNORECASE)
_ENGINE_FILE = {"godot4": "project.godot", "roblox-studio": "parkour.rbxlx", **ENTRY}
_GENERATE_FIELDS = {
    "request", "preset_id", "engine", "game_id", "prior_revision", "background", "checkpoint_sound",
    "reviewer_ids", "universal", "approved_plan", "source_project", "review_edits", "extended_output",
}
_ENGINE_ENV = {
    "COMSPEC", "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS", "PATHEXT",
    "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA",
    "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "TMPDIR", "PATH", "HOME", "USER",
    "LOGNAME", "LANG", "LANGUAGE", "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "DBUS_SESSION_BUS_ADDRESS",
}


class GameDevBridgeError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _workspace_summary(data):
    return {key: data[key] for key in ("game_id", "title", "engine", "created_at", "dimension") if key in data}


def _reviewer_ids(data):
    ids = data.get("reviewer_ids", [])
    lead = data.get("preset_id")
    if (type(lead) is not int or not 1 <= lead <= 2**31 - 1
            or not isinstance(ids, list) or len(ids) > 2
            or any(type(value) is not int or not 1 <= value <= 2**31 - 1 or value == lead for value in ids)
            or len(set(ids)) != len(ids)):
        raise GameDevBridgeError("invalid_input", "Choose distinct text models for the game team.")
    return ids


def _material_component(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 100
            or value != value.strip(" .") or re.search(r'[<>:"/\\|?*\x00-\x1f]', value)
            or _WINDOWS_RESERVED.match(value)):
        raise GameDevBridgeError("material_name", "Use a short file or folder name without special characters.")
    return value


def _local_absolute(path: Path) -> bool:
    if not path.is_absolute():
        return False
    if sys.platform == "win32":
        # Avoid UNC and remote drive mappings. The native picker offers local materials.
        if path.drive.startswith("\\\\"):
            return False
        from ctypes import windll

        return windll.kernel32.GetDriveTypeW(str(path.anchor)) not in (0, 1, 4)
    return True


def _direct_directory(path: Path, *, exists=False) -> bool:
    if path.is_symlink() or path.resolve() != path:
        return False
    return path.is_dir() if exists else not path.exists() or path.is_dir()


def _direct_file(path: Path) -> bool:
    return path.is_file() and not path.is_symlink() and path.resolve() == path


def _local_file(selection, *, resolve_alias=False) -> Path:
    path = Path(selection)
    if not _local_absolute(path) or (not resolve_alias and path.is_symlink()):
        raise GameDevBridgeError("invalid_input", "Select an existing file on this computer.")
    resolved = path.resolve(strict=True)
    if not _local_absolute(resolved) or not resolved.is_file():
        raise GameDevBridgeError("invalid_input", "Select an existing file on this computer.")
    return resolved


def _windows_desktop() -> bool:
    return sys.platform == "win32"


def _editor_install_folders(locations):
    """Only these named local directories; no registry, recursive, or drive-wide scan."""
    for variable, components in locations:
        value = os.environ.get(variable, "").strip().strip('"')
        if not value:
            continue
        folder = Path(value).joinpath(*components)
        try:
            if _local_absolute(folder) and _direct_directory(folder, exists=True):
                yield folder
        except (OSError, RuntimeError, ValueError):
            continue


def _editor_entries(folder):
    try:
        # Count every directory entry toward the limit, including junk.
        return list(islice(folder.iterdir(), _EDITOR_SCAN_LIMIT))
    except OSError:
        return []


def _godot_editor(selection) -> Path:
    if not isinstance(selection, (str, Path)):
        raise GameDevBridgeError("no_godot", "Select the Godot 4 editor executable first.")
    selected = Path(selection)
    if not _GODOT.fullmatch(selected.name):
        raise GameDevBridgeError("no_godot", "Select a Godot 4 editor executable, not a script or game export.")
    if _windows_desktop() and (not _local_absolute(selected) or not _direct_file(selected)):
        raise GameDevBridgeError("no_godot", "Select the installed Godot executable, not a shortcut.")
    resolved = _local_file(selected, resolve_alias=not _windows_desktop())
    if (not _GODOT.fullmatch(resolved.name)
            or (resolved.suffix.lower() != ".exe" if _windows_desktop() else not os.access(resolved, os.X_OK))):
        raise GameDevBridgeError("no_godot", "Select a Godot 4 editor executable, not a script or game export.")
    return resolved


def _discover_godot() -> Path | None:
    windows = _windows_desktop()
    suffix = ".exe" if windows else ""
    cwd = Path.cwd().resolve()
    if windows:
        locations = (
            ("LOCALAPPDATA", ("Programs", "Godot")),
            ("LOCALAPPDATA", ("Godot",)),
            ("ProgramFiles", ("Godot",)),
            ("ProgramFiles(x86)", ("Godot",)),
        )
        # WinGet's Links directory contains aliases. Validate the actual file
        # in the installed package, using the same direct-file policy as the picker.
        folders = list(_editor_install_folders(locations))
        for packages in _editor_install_folders((("LOCALAPPDATA", ("Microsoft", "WinGet", "Packages")),)):
            for entry in _editor_entries(packages):
                if entry.name.startswith("GodotEngine.GodotEngine_") and _direct_directory(entry, exists=True):
                    folders.append(entry)
        for folder in folders:
            candidates = sorted(_editor_entries(folder), key=lambda path: path.name.casefold())
            for path in candidates:
                if path.name.casefold().endswith(".console.exe") or not _GODOT.fullmatch(path.name):
                    continue
                try:
                    editor = _godot_editor(path)
                    if _editor_binary(editor):
                        return editor
                except (OSError, ValueError, RuntimeError):
                    continue
    for entry in islice(os.environ.get("PATH", "").split(os.pathsep), 128):
        folder = Path(entry.strip('"'))
        if not _local_absolute(folder) or folder == cwd:
            continue
        for name in ("godot4", "godot"):
            try:
                editor = _godot_editor(folder / (name + suffix))
                if _editor_binary(editor):
                    return editor
            except (OSError, ValueError, RuntimeError):
                continue
    return None


def _studio_editor(selection) -> Path:
    if not isinstance(selection, (str, Path)):
        raise GameDevBridgeError("no_studio", "Select the installed Roblox Studio editor first.")
    selected = Path(selection)
    if (selected.name.casefold() not in ("robloxstudiobeta.exe", "robloxstudio.exe")
            or not _local_absolute(selected) or not _direct_file(selected)):
        raise GameDevBridgeError("no_studio", "Select the installed Roblox Studio executable, not a launcher or shortcut.")
    return selected


def _discover_studio() -> Path | None:
    if not _windows_desktop():
        return None
    # Studio CLI documentation: https://create.roblox.com/docs/studio/cli
    newest = []
    roots = (
        ("LOCALAPPDATA", ("Roblox", "Versions")),
        ("ProgramFiles", ("Roblox", "Versions")),
        ("ProgramFiles(x86)", ("Roblox", "Versions")),
    )
    for folder in _editor_install_folders(roots):
        for version in _editor_entries(folder):
            if not _STUDIO_VERSION.fullmatch(version.name):
                continue
            try:
                if not _local_absolute(version) or not _direct_directory(version, exists=True):
                    continue
                changed = version.stat().st_mtime_ns
            except (OSError, RuntimeError, ValueError):
                continue
            for name in _STUDIO_EXES:
                try:
                    editor = _studio_editor(version / name)
                except (OSError, RuntimeError, ValueError):
                    continue
                if _editor_binary(editor):
                    newest.append((changed, editor))
                    break
    return max(newest, key=lambda match: match[0])[1] if newest else None


def _discover_additional_editor(engine) -> Path | None:
    if not _windows_desktop():
        return None
    locations = (("ProgramFiles", ("Unity", "Hub", "Editor")), ("ProgramFiles", ("Unity",))) if engine == "unity" else (
        ("ProgramFiles", ("Epic Games",)), ("ProgramFiles(x86)", ("Epic Games",)))
    for base in _editor_install_folders(locations):
        for folder in [base, *_editor_entries(base)]:
            try:
                if folder != base and (not _direct_directory(folder, exists=True)
                        or (engine == "unreal" and not folder.name.startswith("UE_"))):
                    continue
                relative = ("Editor", "Unity.exe") if engine == "unity" else ("Engine", "Binaries", "Win64", "UnrealEditor.exe")
                candidate = folder.joinpath(*relative)
                if _direct_file(candidate) and _editor_binary(candidate):
                    return candidate
            except (OSError, ValueError, RuntimeError):
                continue
    return None


def _editor_binary(path):
    if not path:
        return False
    if sys.platform != "win32":
        return path.is_file() and (path.suffix.lower() == ".exe" or os.access(path, os.X_OK))
    # Inspect the executable without starting it or opening an editor window.
    from ctypes import byref, c_ulong, windll

    kind = c_ulong()
    return bool(windll.kernel32.GetBinaryTypeW(str(path), byref(kind))) and kind.value in (0, 6)


def _workspace_component(title, engine):
    # UE 5.7's Windows linker can misread non-ASCII response file paths.
    # Keep the displayed title intact. Match renderLocation's folder preview.
    if engine == "unreal" and (not title.isascii() or len(title) > 24):
        suffix = 0
        for char in title:
            suffix = (31 * suffix + ord(char)) & 0xffffffff
        return f"UE-{suffix:08x}"
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', '-', title).strip(" .") or "game"
    return "_" + name if _WINDOWS_RESERVED.match(name) else name


def _editor_environment(editor):
    env = {key: value for key, value in os.environ.items()
           if key.upper() in _ENGINE_ENV or key.upper().startswith("LC_")}
    if editor.name.casefold() == "unity.exe":
        # Unity 6 Package Manager resolves the shared config from ALLUSERSPROFILE.
        # Minimal Windows environments may expose only its alias ProgramData.
        shared = os.environ.get("ALLUSERSPROFILE") or os.environ.get("ProgramData")
        if shared:
            env["ALLUSERSPROFILE"] = shared
    return env


def _start_editor(editor, *arguments):
    env = _editor_environment(editor)
    try:
        subprocess.Popen(
            [str(editor), *arguments], cwd=editor.parent, env=env, shell=False,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except OSError:
        # Process creation is not a game-file error. Don't expose OS paths or
        # environment details, mutate the build, or try a different executable.
        raise GameDevBridgeError("editor_launch_failed", "The editor process could not be started.") from None


class DesktopGameDev:
    """The renderer cannot send paths or pick a network destination."""

    def __init__(self, root: Path, select_file):
        # Check the profile path before touching it in a bridge action.
        self.root = root
        self.build_root = self.root / "games"
        self.workspace_root = self.root / "workspaces"
        self.export_root = self.root / "exports"
        self._settings_path = self.root / "settings.json"
        self._pending_dir = self.root / "pending-design"
        self._guidance_path = self.root / "game-guidance.json"
        self._select_file = select_file
        self._state_lock = Lock()
        self._generation_lock = Lock()
        self._repair_ticket = self._recheck = None
        self._plan_tools = {}
        self._plan_lock = Lock()
        self._location_choice = None
        self._delete_choice = None
        self._assets: dict[str, tuple[str, Path]] = {}

    @property
    def busy(self) -> bool:
        return self._generation_lock.locked()

    def _storage(self, *, create=False) -> None:
        if not _local_absolute(self.root):
            raise GameDevBridgeError("io_error", "GameDev needs a local desktop profile.")
        for path in (self.root, self.build_root):
            if not _direct_directory(path):
                raise GameDevBridgeError("io_error", "GameDev storage cannot be moved or linked to another folder.")
            if create:
                path.mkdir(mode=0o700, parents=True, exist_ok=True)
                if not _direct_directory(path, exists=True):
                    raise GameDevBridgeError("io_error", "GameDev storage could not be opened safely.")

    def _settings(self) -> dict:
        if not _direct_file(self._settings_path):
            return {}
        try:
            values = json.loads(_read_file(self._settings_path, 8192, "GameDev settings"))
        except (OSError, ValueError, RecursionError):
            return {}
        if not isinstance(values, dict):
            return {}
        return {key: values[key] for key in ("godot_path", "studio_path", "unity_path", "unreal_path")
                if isinstance(values.get(key), str)}

    def _save_settings(self, **updates):
        with self._state_lock:
            self._storage(create=True)
            data = self._settings()
            data.update(updates)
            with NamedTemporaryFile(prefix=".settings-", dir=self.root, delete=False) as stream:
                temp = Path(stream.name)
                try:
                    stream.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))
                    stream.close()
                    temp.replace(self._settings_path)
                finally:
                    temp.unlink(missing_ok=True)

    def _configured_godot(self, settings: dict) -> Path | None:
        if settings.get("godot_path"):
            try:
                editor = _godot_editor(settings["godot_path"])
                if _editor_binary(editor):
                    return editor
            except (OSError, ValueError, RuntimeError):
                pass
        return _discover_godot()

    def _configured_studio(self, settings: dict) -> Path | None:
        if not _windows_desktop():
            return None
        if settings.get("studio_path"):
            try:
                editor = _studio_editor(settings["studio_path"])
                if _editor_binary(editor):
                    return editor
            except (OSError, ValueError, RuntimeError):
                pass
        return _discover_studio()

    def _revision(self, game_id, revision_id):
        _name(game_id, "game_id")
        if not isinstance(revision_id, str) or not _REVISION.fullmatch(revision_id):
            raise GameDevBridgeError("invalid_input", "Select a saved GameDev revision.")
        self._storage()
        series = self._series(game_id)
        folder = series / revision_id
        manifest = folder / "loomis-build.json"
        source = folder / "source" / "game-spec.json"
        if not os.path.lexists(source.parent) and _direct_directory(folder / "Source", exists=True):
            source = folder / "Source" / "game-spec.json"
        missing = GameDevBridgeError("missing_revision", "This GameDev revision could not be opened safely.")
        if (not all(_direct_directory(directory, exists=True) for directory in (series, folder, source.parent))
                or not all(_direct_file(path) for path in (manifest, source))):
            raise missing
        try:
            metadata = json.loads(_read_file(manifest, 4096, "Build record"))
            collection = isinstance(metadata, dict) and metadata.get("kind") == COLLECTION
            generated = isinstance(metadata, dict) and metadata.get("kind") == SOURCE
            if generated:
                snapshot = json.loads(_read_file(source, MAX_PROJECT, "Generated source"))
                spec = validate_project(snapshot, metadata.get("engine"), game_id)
            else:
                spec = (read_collection(_read_file(source, MAX_SPEC_BYTES, "Collection room")) if collection
                        else load_spec(source))
            changed = manifest.stat().st_mtime
        except (OSError, ValueError, RecursionError):
            raise missing from None
        engine = metadata.get("engine") if isinstance(metadata, dict) else None
        if (not isinstance(engine, str) or engine not in _ENGINE_FILE
                or metadata.get("game_id") != game_id or metadata.get("revision") != revision_id
                or spec.game_id != game_id):
            raise missing
        entry = PROJECT_ENTRY[engine] if generated else _ENGINE_FILE[engine]
        project = folder / ("collection.rbxlx" if collection and engine == "roblox-studio" else entry)
        if not _direct_file(project):
            raise missing
        team_file = folder / "loomis-team.json"
        team = {}
        if _direct_file(team_file):
            try:
                roster = json.loads(_read_file(team_file, 1024, "Saved game team"))
                if isinstance(roster, dict) and (ids := _reviewer_ids(roster)):
                    team = {"team": {"preset_id": roster["preset_id"], "reviewer_ids": ids}}
            except (OSError, ValueError, UnicodeError, GameSpecError):
                # Optional roster metadata never hides a verified playable build.
                pass
        return {
            **team,
            **({"dimension": metadata["dimension"]} if metadata.get("dimension") in ("2D", "3D") else {}),
            **({"kind": COLLECTION} if collection else {}),
            **({"kind": SOURCE, "source_files": sorted(spec.files)} if generated else {}),
            "game_id": game_id, "revision_id": revision_id, "title": spec.title,
            "project_path": str(folder if engine == "unity" else project), "engine": engine,
            "created_at": datetime.fromtimestamp(changed, timezone.utc).isoformat(),
            # Import/launch alone is not evidence that the game was played.
            "playtest": "not_run",
            "request_id": metadata.get("request_id"),
        }

    def _recent(self, game_id=None, *, scan_info=None):
        self._storage()
        if game_id is not None:
            _name(game_id, "game_id")
        if not self.build_root.is_dir():
            return []
        series_list = [self.build_root / game_id] if game_id is not None else list(
            islice(self.build_root.iterdir(), _MAX_SCAN)
        )
        candidates = []
        budget = _MAX_SCAN
        for series in series_list:
            if budget <= 0:
                break
            try:
                _name(series.name, "game_id")
                if not _direct_directory(series, exists=True):
                    continue
                series_id = series.name
                series = self._series(series_id)
                for folder in islice(series.iterdir(), budget + 1):
                    if budget <= 0:
                        if scan_info is not None:
                            scan_info["truncated"] = True
                        break
                    budget -= 1
                    if _REVISION.fullmatch(folder.name) and _direct_directory(folder, exists=True):
                        manifest = folder / "loomis-build.json"
                        if _direct_file(manifest):
                            candidates.append((manifest.stat().st_mtime_ns, series_id, folder.name))
            except (OSError, RuntimeError, GameSpecError, GameDevBridgeError):
                continue
        records = []
        for _, name, revision in sorted(candidates, reverse=True):
            try:
                record = self._revision(name, revision)
            except (OSError, RuntimeError, GameDevBridgeError):
                continue
            if len(records) >= _MAX_RECENT:
                if scan_info is not None:
                    scan_info["truncated"] = True
                break
            records.append(record)
        return records

    def bootstrap(self, catalog_only=False):
        self._storage()
        settings = self._settings()
        godot = self._configured_godot(settings)
        studio = self._configured_studio(settings)
        return {
            "ok": True, "godot_path": str(godot) if godot else None,
            "studio_path": str(studio) if studio else None, "studio_supported": _windows_desktop(),
            "build_root": str(self.build_root), "pending": self._pending_view(),
            "guidance": self._guidance_view(),
            "busy": self.busy, **({**self.catalog(), "workspace_root": str(self.workspace_root)} if catalog_only is True else {"revisions": self._recent()}),
        }

    def catalog(self):
        # Browse one valid build per game without letting one series consume the
        # whole scan. History is resolved separately, only for the chosen game.
        self._storage()
        if not self.build_root.is_dir():
            return {"ok": True, "revisions": [], "workspaces": []}
        try:
            entries = list(islice(self.build_root.iterdir(), _MAX_SCAN + 1))
        except OSError:
            raise GameDevBridgeError("io_error", "The game catalogue could not be read.") from None
        truncated = len(entries) > _MAX_SCAN
        series = []
        for candidate in entries[:_MAX_SCAN]:
            try:
                _name(candidate.name, "game_id")
                if _direct_directory(candidate, exists=True):
                    series.append(candidate)
            except (OSError, RuntimeError, GameSpecError):
                continue
        per_game = min(_MAX_SCAN, max(1, _MAX_CATALOG_REVISION_ENTRIES // max(1, len(series))))
        records = []
        for game in series:
            try:
                game_id = game.name
                source_folder = self._series(game_id)
                children = list(islice(source_folder.iterdir(), per_game + 1))
            except GameDevBridgeError as error:
                truncated |= error.code != "workspace_location"
                continue
            except OSError:
                truncated = True
                continue
            truncated |= len(children) > per_game
            candidates = []
            for folder in children[:per_game]:
                try:
                    if _REVISION.fullmatch(folder.name) and _direct_directory(folder, exists=True):
                        # Use the same timestamp as the returned revision and ignore broken builds.
                        manifest = folder / "loomis-build.json"
                        if _direct_file(manifest):
                            candidates.append((manifest.stat().st_mtime_ns, folder.name))
                except OSError:
                    continue
            for _, revision in sorted(candidates, reverse=True):
                try:
                    latest = self._revision(game_id, revision)
                    records.append(self._active_save(game_id, latest))
                except (OSError, RuntimeError, GameDevBridgeError):
                    continue
                break
        records.sort(key=lambda item: (item["created_at"], item["game_id"]), reverse=True)
        workspaces = []
        for game in series:
            try:
                work = self._read_workspace(game.name)
                if work:
                    workspaces.append(_workspace_summary(work))
            except GameDevBridgeError as error:
                if error.code == "workspace_location":
                    # Keep an unavailable disk visible in the account's game list.
                    try:
                        summary = self._location_summary(game)
                        if summary:
                            workspaces.append({**summary, "location_missing": True})
                    except (OSError, ValueError, RecursionError):
                        pass
            except (OSError, ValueError, RecursionError):
                continue
        held = [game.name for game in series if (game / _HELD_RESULT).is_dir()
                and _direct_directory(game / _HELD_RESULT, exists=True)]
        return {"ok": True, "revisions": records, "workspaces": workspaces,
                **({"held_results": held} if held else {}),
                **({"truncated": True} if truncated else {})}

    def _active_save(self, game_id, latest):
        # The pointer lives in the account index, not in external editor files.
        path = self.build_root / game_id / _ACTIVE_SAVE
        try:
            if _direct_file(path):
                selection = json.loads(_read_file(path, 1024, "Active game save"))
                if isinstance(selection, dict) and selection.get("latest_at_restore") == latest["revision_id"]:
                    selected = self._revision(game_id, selection.get("revision"))
                    if selected["engine"] == latest["engine"]:
                        return selected
        except (OSError, RuntimeError, ValueError, RecursionError):
            # Missing/invalid selection never hides otherwise valid builds.
            pass
        return latest

    def source_preview(self, game_id, revision_id):
        record = self._revision(game_id, revision_id)
        if record.get("kind") != SOURCE:
            raise GameDevBridgeError("invalid_input", "Choose a generated source revision.")
        subdir = "Source" if record["engine"] == "unreal" else "source"
        folder = self._series(game_id) / revision_id / subdir
        if not _direct_directory(folder, exists=True):
            raise GameDevBridgeError("missing_revision", "The source snapshot is unavailable.")
        value = json.loads(_read_file(folder / "game-spec.json", MAX_PROJECT, "Generated source"))
        project = validate_project(value, record["engine"], game_id)
        return {"ok": True, "files": project.files}

    def _checked_snapshot(self, game_id, revision):
        record = self._revision(game_id, revision)
        if record.get("kind") != SOURCE or record["engine"] not in ENGINES:
            raise GameDevBridgeError("invalid_input", "Choose a supported source project.")
        folder = self._series(game_id) / revision
        snapshot_dir = "Source" if record["engine"] == "unreal" else "source"
        raw = _read_file(folder / snapshot_dir / "game-spec.json", MAX_PROJECT, "Generated source")
        manifest = json.loads(_read_file(folder / "loomis-build.json", 4096, "Build record"))
        if sha256(raw).hexdigest() != manifest.get("input_sha256"):
            raise GameDevBridgeError("source_changed", "Source changed after publication.")
        return record, validate_project(json.loads(raw), record["engine"], game_id), manifest["input_sha256"]

    def _inspect_scripts(self, game_id, revision, *, offer, compiler=None):
        from desktop.source_check import check_godot, check_luau, check_native

        self._repair_ticket = None
        record, spec, digest = self._checked_snapshot(game_id, revision)
        selected_compiler = None
        if spec.engine == "roblox-studio":
            selection = compiler[0] if compiler else self._select_file("luau")
            if not selection:
                return {"cancelled": True}
            editor = Path(selection)
            if (not _windows_desktop() or editor.name.casefold() != "luau-compile.exe"
                    or not _local_absolute(editor) or not _direct_file(editor) or not _editor_binary(editor)):
                raise GameDevBridgeError("editor_path_invalid", "Choose the official luau-compile.exe.")
            # Reuse only the exact executable approved in this session, never a path from a job.
            with editor.open("rb") as stream:
                selected_compiler = (editor, file_digest(stream, "sha256").digest())
            if compiler and compiler != selected_compiler:
                return {"status": "incomplete"}
            checker = check_luau
        else:
            editor = self._installed_editor(spec.engine)
            if not editor:
                raise GameDevBridgeError("editor_path_invalid", "Choose an installed editor.")
            checker = check_godot if spec.engine == "godot4" else check_native
        report = checker(editor, spec, _editor_environment(editor))
        if offer and report["status"] == "failed":
            ticket = uuid4().hex
            self._repair_ticket = (game_id, revision, record["request_id"], digest, ticket,
                                   selected_compiler, report["issues"][:])
            report["ticket"] = ticket
        return report

    def check_scripts(self, game_id, revision):
        if not self._generation_lock.acquire(blocking=False):
            raise GameDevBridgeError("busy", "Wait for the current build.")
        try:
            return {"ok": True, **self._inspect_scripts(game_id, revision, offer=True)}
        finally:
            self._generation_lock.release()

    def repair_scripts(self, transport, game_id, revision, ticket):
        if not self._generation_lock.acquire(blocking=False):
            raise GameDevBridgeError("busy", "Wait for the current build.")
        try:
            if self._read_job() or os.path.lexists(self._held_directory(game_id)):
                raise GameDevBridgeError("pending", "Resolve the saved build first.")
            record, _, digest = self._checked_snapshot(game_id, revision)
            saved = self._repair_ticket
            if not saved or saved[:5] != (game_id, revision, record["request_id"], digest, ticket):
                raise GameDevBridgeError("source_changed", "Repeat the script check.")
            self._repair_ticket = None
            changes = self.source_changes(game_id, revision)
            if changes["changes"] or changes["skipped"]:
                raise GameDevBridgeError("source_changed", "Review manual changes in a new revision.")
            response = self.plan_get(transport, game_id)
            plan = response.get("plan") or {}
            work = self._plan_workspace(game_id)
            if (plan.get("state") != "approved" or plan.get("engine") != record["engine"]
                    or plan.get("model_ids") != work["model_ids"] or not work["model_ids"]
                    or plan.get("brief") != work["brief"].strip() or response.get("missing_components")):
                raise GameDevBridgeError("plan_required", "This build needs its original approved plan.")
            ref = {k: plan[k] for k in ("request_id", "digest")}
            rid = uuid5(UUID(record["request_id"]), "loomis:compiler-repair:1")
            if self._guidance_revision(game_id, str(rid)):
                raise GameDevBridgeError("repair_done", "A repair was already saved.")
            options = {"game_id": game_id, "prior_revision": revision, "source_project": True,
                       "preset_id": work["model_ids"][0], "request": plan["brief"], "approved_plan": ref}
            job = self._start_job(options, request_id=rid, dimension=work.get("dimension"), issues=saved[-1])
            self._recheck = (str(rid), saved[5]) if record["engine"] in {"godot4", "roblox-studio"} else None
            return self._run_design(transport, job, initial=True)
        finally:
            self._generation_lock.release()

    def source_changes(self, game_id, revision_id):
        record, snapshot, base_digest = self._checked_snapshot(game_id, revision_id)
        files = snapshot.files
        engine = record["engine"]
        root = self._series(game_id) / revision_id
        scripts = root / {"unity": "Assets/Scripts", "unreal": "Source/LoomisGame",
                          "godot4": ".", "roblox-studio": "Scripts"}[engine]
        changes, skipped = {}, []
        remaining = MAX_PROJECT
        if not _direct_directory(scripts, exists=True):
            raise GameDevBridgeError("source_changed", "Check the source directory.")
        known = {name.lower() for name in files}
        added = sorted(p.name for p in islice(scripts.iterdir(), 1024)
                       if p.name.lower() not in known and source_filename(engine, p.name))[:MAX_FILES]
        for name in [*sorted(files), *added]:
            old = files.get(name)
            path = scripts / name
            try:
                try:
                    path.lstat()
                except FileNotFoundError:
                    if old is not None and _direct_directory(scripts, exists=True):
                        changes[name] = {"before": old, "after": None}
                        continue
                    raise
                if not _direct_file(path) or path.stat().st_nlink != 1:
                    raise ValueError()
                data = _read_file(path, MAX_PROJECT, "Local source")
                text = data.decode("utf-8-sig").replace("\r\n", "\n")
                if old is not None and text == old.replace("\r\n", "\n"):
                    continue
                if len(data) > remaining:
                    raise ValueError()
                remaining -= len(data)
                changes[name] = {"before": old, "after": text}
            except (OSError, RuntimeError, ValueError):
                skipped.append(name)
        # Compare an older selected revision with the newest verified snapshot.
        # Only the explicitly ticked local value can enter the outbound request.
        comparison = None
        if changes:
            recent = self._recent(game_id)
            if (recent and recent[0]["revision_id"] != revision_id
                    and recent[0].get("kind") == SOURCE and recent[0]["engine"] == engine):
                latest = recent[0]["revision_id"]
                _, other, _ = self._checked_snapshot(game_id, latest)
                comparison = {"revision": latest, "files": {name: other.files.get(name) for name in changes}}
        digest = sha256(json.dumps([record["request_id"], base_digest, changes, skipped, comparison], sort_keys=True,
                                   ensure_ascii=False).encode()).hexdigest()
        return {"ok": True, "changes": changes, "skipped": skipped, "digest": digest,
                **({"comparison": comparison} if comparison else {})}

    def _selected_edits(self, game, revision, review):
        if (not isinstance(review, dict) or set(review) != {"digest", "names"}
                or not isinstance(review["names"], list) or len(review["names"]) > MAX_FILES * 2
                or not all(isinstance(n, str) for n in review["names"])):
            raise GameDevBridgeError("invalid_input", "Check the selected files.")
        latest = self.source_changes(game, revision)
        names = review["names"]
        if (latest["digest"] != review["digest"] or len(set(names)) != len(names)
                or set(names) - latest["changes"].keys()):
            raise GameDevBridgeError("source_changed", "Source changed after review.")
        return {name: latest["changes"][name]["after"] for name in names}

    def history(self, game_id):
        if game_id is None:
            raise GameDevBridgeError("invalid_input", "Choose a game to see its revisions.")
        scan_info = {"truncated": False}
        revisions = self._recent(game_id, scan_info=scan_info)
        active = self._active_save(game_id, revisions[0]) if revisions else None
        stats = {"builds": len(revisions), **scan_info}
        if active and not any(item["revision_id"] == active["revision_id"] for item in revisions):
            # An explicitly restored older save remains accessible beyond the history limit.
            revisions.append(active)
        return {"ok": True, "revisions": revisions,
                "active_revision_id": active["revision_id"] if active else None, "stats": stats}

    def stats(self, transport, game_id):
        # Validate before constructing a loopback request. A game must belong
        # to this account's local catalogue, including its legacy builds.
        history = self.history(game_id)
        if not history["revisions"] and not self._read_workspace(game_id):
            raise GameDevBridgeError("workspace_location", "This game is not available on this PC.")
        # The renderer cannot submit proof. Read validated published builds in
        # this account's native catalogue, not the current active-save pointer.
        incomplete = history["stats"]["truncated"]
        builds = []
        for revision in history["revisions"][:_MAX_RECENT]:
            try:
                request_id = str(UUID(revision["request_id"]))
            except (TypeError, ValueError, AttributeError):
                incomplete = True
                continue
            builds.append({"request_id": request_id, "engine": revision["engine"]})
        accounting = transport("POST", "stats/" + game_id, {"builds": builds, "incomplete": incomplete})
        if not isinstance(accounting, dict) or type(accounting.get("total_tokens")) is not int:
            raise GameDevBridgeError("connection", "Could not read the recorded game statistics.")
        return {**accounting, "ok": True, "builds": history["stats"]["builds"],
                "builds_truncated": history["stats"]["truncated"]}

    def progress(self, transport, game_id):
        # Do not acquire the generation lock: the team needs live indicators
        # while the original provider request or local build is in progress.
        _name(game_id, "game_id")
        self._storage()
        try:
            job = self._read_job()
        except (FileNotFoundError, GameDevBridgeError):
            if os.path.lexists(self._pending_dir):
                raise
            job = None  # The worker retired it while we were reading.
        current = job is not None and job["game_id"] == game_id
        if not current and not self._read_workspace(game_id) and not self._recent(game_id):
            raise GameDevBridgeError("missing_revision", "The game workspace is no longer available.")
        # An empty result for a staged request means it has not been confirmed;
        # do not accidentally show the previous build's progress as this one.
        suffix = "progress/" + game_id
        if current:
            suffix += "?request_id=" + str(UUID(job["request_id"]))
        status = transport("GET", suffix)
        if not isinstance(status, dict) or not isinstance(status.get("agents"), list):
            raise GameDevBridgeError("connection", "Could not read the recorded game progress.")
        return {"ok": True, **status}

    def _plan_workspace(self, game_id):
        _name(game_id, "game_id")
        self._storage()
        work = self._read_workspace(game_id)
        if not work:
            raise GameDevBridgeError("missing_revision", "Open the saved game workspace before planning.")
        return work

    def _plan_reply(self, response):
        if not isinstance(response, dict) or "plan" not in response:
            raise GameDevBridgeError("connection", "Could not confirm the saved game plan.")
        plan = response["plan"]
        if plan and plan.get("state") in {"ready", "approved"} and plan.get("engine") in ENGINES:
            from worker.tools import declared_tools

            engine = plan["engine"]
            names = tuple(name for name in declared_tools(plan.get("text"))
                          if name not in {engine, "godot" if engine == "godot4" else engine})
            if digest := plan.get("digest"):
                with self._plan_lock:
                    if len(self._plan_tools) >= 128 and digest not in self._plan_tools:
                        self._plan_tools.pop(next(iter(self._plan_tools)))
                    self._plan_tools[digest] = names
            return {"ok": True, **response, "missing_components": self._missing_components(engine, names)}
        return {"ok": True, **response}

    def _missing_components(self, engine, names):
        from worker.tools import PROBES, TOOL_BINARIES, resolve_tool_binary, tool_status

        missing = [] if self.editor_environment(engine)["found"] else [engine]

        def unavailable(tool):
            return tool not in TOOL_BINARIES or not tool_status(tool, resolve_tool_binary(tool))["ready"]

        missing.extend(tool for tool, failed in zip(names, PROBES.map(unavailable, names)) if failed)
        return missing

    def plan_get(self, transport, game_id):
        self._plan_workspace(game_id)
        return self._plan_reply(transport("GET", "plan/" + game_id))

    def plan_start(self, transport, game_id, options):
        work = self._plan_workspace(game_id)
        if os.path.lexists(self._held_directory(game_id)):
            raise GameDevBridgeError("result_held", "Publish the saved result first.")
        if (not isinstance(options, dict) or set(options) - {
                "request_id", "brief", "model_ids", "parent_request_id", "feedback", "prior_revision"}):
            raise GameDevBridgeError("invalid_input", "Check the plan request.")
        brief = _request_text(options.get("brief"))
        ids = self._workspace_team(options.get("model_ids"))
        if brief != work["brief"].strip() or not ids or ids != work["model_ids"]:
            raise GameDevBridgeError("plan_stale", "Save the current brief and team before planning.")
        try:
            rid = str(UUID(options.get("request_id")))
            parent = options.get("parent_request_id")
            parent = str(UUID(parent)) if parent else None
        except (ValueError, AttributeError, TypeError):
            raise GameDevBridgeError("invalid_input", "Check the plan request id.") from None
        feedback = options.get("feedback")
        if feedback is not None and (not isinstance(feedback, str) or len(feedback) > 1500):
            raise GameDevBridgeError("invalid_input", "Check the plan feedback.")
        if job := self._read_job():
            if job["game_id"] == game_id:
                raise GameDevBridgeError("pending", "Resolve the current build before revising the plan.")
        base = None
        if options.get("prior_revision") is not None:
            record = self._revision(game_id, options["prior_revision"])
            if record.get("kind") != SOURCE or record["engine"] != work["engine"]:
                raise GameDevBridgeError("plan_stale", "Check the selected source revision.")
            base = str(UUID(record["request_id"]))
        return self._plan_reply(transport("POST", "plan/" + game_id, {
            **({"base_request_id": base} if base else {}),
            "request_id": rid, "brief": brief, "engine": work["engine"], "model_ids": ids,
            **({"dimension": work["dimension"]} if work.get("dimension") else {}),
            "parent_request_id": parent, "feedback": feedback,
        }))

    @staticmethod
    def _plan_reference(ref):
        if (not isinstance(ref, dict) or set(ref) != {"request_id", "digest"}
                or not isinstance(ref["digest"], str) or not re.fullmatch(r"[a-f0-9]{64}", ref["digest"])):
            raise GameDevBridgeError("plan_required", "Approve the current game plan before building.")
        try:
            return {"request_id": str(UUID(ref["request_id"])), "digest": ref["digest"]}
        except (ValueError, AttributeError, TypeError):
            raise GameDevBridgeError("plan_required", "Approve the current game plan before building.") from None

    def plan_approve(self, transport, game_id, request_id, digest):
        work = self._plan_workspace(game_id)
        ref = self._plan_reference({"request_id": request_id, "digest": digest})
        result = self._plan_reply(transport("GET", "plan/" + game_id))
        plan = result["plan"]
        if (not plan or plan.get("request_id") != ref["request_id"] or plan.get("digest") != ref["digest"]
                or plan.get("engine") != work["engine"] or plan.get("brief") != work["brief"].strip()
                or plan.get("model_ids") != work["model_ids"]):
            raise GameDevBridgeError("plan_stale", "The plan, saved brief or team changed.")
        return self._plan_reply(transport("POST", "plan/" + game_id + "/approve", ref))

    def restore_save(self, game_id, revision_id):
        if not self._generation_lock.acquire(blocking=False):
            raise GameDevBridgeError("busy", "Wait for the current build.")
        try:
            with self._state_lock:
                selected = self._revision(game_id, revision_id)
                pending = self._read_job()
                if pending and pending["game_id"] == game_id:
                    raise GameDevBridgeError("pending", "Resolve this game's saved build request first.")
                recent = self._recent(game_id)
                if not recent or selected["engine"] != recent[0]["engine"]:
                    raise GameDevBridgeError("missing_revision", "This saved game build is not available.")
                index = self.build_root / game_id
                marker = index / _ACTIVE_SAVE
                if os.path.lexists(marker) and not _direct_file(marker):
                    raise GameDevBridgeError("io_error", "The active save could not be stored safely.")
                self._write_workspace(index, {"latest_at_restore": recent[0]["revision_id"],
                                              "revision": revision_id}, _ACTIVE_SAVE)
                return {"ok": True, "revision": selected, "active_revision_id": revision_id}
        finally:
            self._generation_lock.release()

    def _location_summary(self, index):
        path = index / "loomis-location.json"
        if not _direct_file(path):
            return None
        record = json.loads(_read_file(path, 8192, "Game location"))
        summary = record.get("summary") if isinstance(record, dict) else None
        if (isinstance(summary, dict) and summary.get("game_id") == index.name
                and isinstance(summary.get("title"), str) and 1 <= len(summary["title"]) <= 100
                and isinstance(summary.get("engine"), str) and summary["engine"] in ENGINES
                and summary.get("dimension") in (None, "2D", "3D")
                and isinstance(summary.get("created_at"), str)):
            return _workspace_summary(summary)
        return None

    def _series(self, game_id):
        _name(game_id, "game_id")
        index = self.build_root / game_id
        if not _direct_directory(index):
            raise GameDevBridgeError("io_error", "The game folder could not be opened safely.")
        if os.path.lexists(index / _REMOVED_GAME):
            raise GameDevBridgeError("missing_revision", "The game is no longer in the library.")
        locator = index / "loomis-location.json"
        if not os.path.lexists(locator):
            return index
        if not _direct_file(locator):
            raise GameDevBridgeError("io_error", "The game location could not be read.")
        try:
            data = json.loads(_read_file(locator, 8192, "Game location"))
            folder = Path(data["folder"])
            proof = folder / ".loomis-owner"
            if (isinstance(data["proof"], str) and _TOKEN.fullmatch(data["proof"])
                    and folder.name == data.get("component", game_id) and _local_absolute(folder)
                    and _direct_directory(folder, exists=True) and _direct_file(proof)
                    and _read_file(proof, 64, "Game owner").decode("ascii") == data["proof"]):
                return folder
        except (OSError, RuntimeError, TypeError, ValueError, KeyError):
            pass
        raise GameDevBridgeError("workspace_location", "Reconnect the local game folder.")

    def _installed_editor(self, engine):
        settings = self._settings()
        if engine == "godot4":
            return self._configured_godot(settings)
        if engine == "roblox-studio":
            return self._configured_studio(settings)
        if not _windows_desktop():
            return None
        stored = settings.get(f"{engine}_path")
        if stored:
            try:
                path = Path(stored)
                if (_local_absolute(path) and _direct_file(path)
                        and path.name.casefold() == _ADDITIONAL_EDITORS[engine].casefold() and _editor_binary(path)):
                    return path
            except (OSError, RuntimeError, ValueError):
                pass
            # A different installation can upgrade a project on first open.
            # Ask the owner to replace a missing explicit selection.
            return None
        return _discover_additional_editor(engine)

    def editor_environment(self, engine):
        if not isinstance(engine, str) or engine not in ENGINES:
            raise GameDevBridgeError("invalid_input", "Select an engine.")
        self._storage()
        editor = self._installed_editor(engine)
        found = _editor_binary(editor)
        return {"ok": True, "found": found, "editor_path": str(editor) if found else None}

    def select_additional_editor(self, engine):
        if not _windows_desktop() or not isinstance(engine, str) or engine not in _ADDITIONAL_EDITORS:
            raise GameDevBridgeError("unavailable", "This editor check is for Windows installations.")
        self._storage()
        selection = self._select_file(engine)
        if selection is None:
            return {"ok": True, "cancelled": True}
        path = Path(selection)
        if (path.name.casefold() != _ADDITIONAL_EDITORS[engine].casefold()
                or not _local_absolute(path) or not _direct_file(path) or not _editor_binary(path)):
            raise GameDevBridgeError("editor_path_invalid", "Choose the installed editor executable.")
        self._save_settings(**{f"{engine}_path": str(path)})
        return {"ok": True, "cancelled": False}

    def choose_location(self):
        parent = self._select_file("directory")
        if parent is None:
            return {"ok": True, "cancelled": True}
        path = Path(parent)
        if (not _local_absolute(path) or not _direct_directory(path, exists=True)
                or path == self.root.parent or self.root.parent in path.parents):
            raise GameDevBridgeError("workspace_location", "Select an existing local folder outside the game profile.")
        with self._state_lock:
            key = uuid4().hex
            self._location_choice = key, path
        return {"ok": True, "key": key, "path": str(path)}

    def _workspace_folder(self, game_id):
        _name(game_id, "game_id")
        self._storage()
        folder = self._series(game_id)
        if not _direct_directory(folder, exists=True):
            raise GameDevBridgeError("missing_revision", "The game workspace is no longer available.")
        return folder

    def _read_workspace(self, game_id):
        path = self._workspace_folder(game_id) / "loomis-game.json"
        if not os.path.lexists(path):
            return None
        if not _direct_file(path):
            raise GameDevBridgeError("io_error", "The game workspace could not be opened safely.")
        data = json.loads(_read_file(path, 65536, "Game workspace"))
        if (not isinstance(data, dict) or data.get("game_id") != game_id
                or not isinstance(data.get("engine"), str) or data["engine"] not in ENGINES
                or data.get("dimension") not in (None, "2D", "3D")
                or not isinstance(data.get("title"), str) or not 1 <= len(data["title"]) <= 100
                or not isinstance(data.get("created_at"), str)
                or not isinstance(data.get("brief"), str) or len(data["brief"]) > 4000):
            raise GameDevBridgeError("io_error", "The game workspace could not be read.")
        self._workspace_team(data.get("model_ids"))
        return data

    def _write_workspace(self, folder, data, filename="loomis-game.json"):
        with NamedTemporaryFile(prefix=".workspace-", dir=folder, delete=False) as stream:
            temp = Path(stream.name)
            try:
                stream.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
                stream.close()
                temp.replace(folder / filename)
            finally:
                temp.unlink(missing_ok=True)

    @staticmethod
    def _workspace_team(ids):
        if not isinstance(ids, list):
            raise GameDevBridgeError("invalid_input", "Select up to three distinct text models.")
        if ids:
            _reviewer_ids({"preset_id": ids[0], "reviewer_ids": ids[1:]})
        return ids

    def create_workspace(self, title, engine, ids, location=None, dimension=None):
        if dimension not in (None, "2D", "3D"):
            raise GameDevBridgeError("invalid_input", "Choose 2D or 3D.")
        if (not isinstance(title, str) or not 1 <= len(title.strip()) <= 100
                or re.search(r"[\x00-\x1f]", title) or not isinstance(engine, str) or engine not in ENGINES):
            raise GameDevBridgeError("workspace_name", "Enter a game name and choose its engine.")
        ids = self._workspace_team(ids)
        with self._state_lock:
            self._storage()
            if location is not None and (not self._location_choice or self._location_choice[0] != location):
                raise GameDevBridgeError("workspace_location", "Select the game location again.")
            if not self.editor_environment(engine)["found"]:
                raise GameDevBridgeError("editor_required", "Locate the selected engine before creating the game.")
            self._storage(create=True)
            data = {"game_id": "game-" + uuid4().hex[:12], "title": title.strip(), "engine": engine,
                    "created_at": datetime.now(timezone.utc).isoformat(), "brief": "", "model_ids": ids}
            if dimension:
                data["dimension"] = dimension
            parent = self.workspace_root if location is None else self._location_choice[1]
            if not _local_absolute(parent) or not _direct_directory(parent, exists=location is not None):
                raise GameDevBridgeError("workspace_location", "Select an existing local folder.")
            if location is None:
                parent.mkdir(mode=0o700, exist_ok=True)
            component = _workspace_component(data["title"], engine)
            folder = parent / component
            proof = uuid4().hex
            try:
                folder.mkdir(mode=0o700)
            except FileExistsError:
                raise GameDevBridgeError("workspace_exists", "This game folder already exists. Choose another name or location.") from None
            try:
                self._write_workspace(folder, data)
                (folder / ".loomis-owner").write_text(proof, encoding="ascii")
                with TemporaryDirectory(prefix=".game-workspace-", dir=self.root) as out:
                    stage = Path(out)
                    (stage / "loomis-location.json").write_text(
                        json.dumps({"folder": str(folder), "component": component, "proof": proof,
                                    "summary": _workspace_summary(data)},
                                   ensure_ascii=False), encoding="utf-8")
                    stage.rename(self.build_root / data["game_id"])
            except (OSError, ValueError):
                if _direct_directory(folder, exists=True):
                    for name in (".loomis-owner", "loomis-game.json"):
                        (folder / name).unlink(missing_ok=True)
                    folder.rmdir()
                raise
            if location is not None:
                self._location_choice = None
        return {"ok": True, "workspace": data, "folder_path": str(folder), "materials": []}

    def workspace_action(self, game_id, action, title=None, delete_files=False, delete_token=None, check_session=None):
        check_session = check_session or (lambda: None)
        if type(delete_files) is not bool or (action != "delete" and (delete_files or delete_token is not None)):
            raise GameDevBridgeError("invalid_input", "Check the selected game removal mode.")
        if action == "delete_info":
            with self._state_lock:
                check_session()
                return self._game_delete_info(game_id)
        if action == "reveal":
            if not _windows_desktop():
                raise GameDevBridgeError("unavailable", "This button requires Windows File Explorer.")
            with self._state_lock:
                self._workspace_or_legacy(game_id)
                open_in_explorer(self._workspace_folder(game_id))
            return {"ok": True}
        if action not in ("rename", "delete"):
            raise GameDevBridgeError("invalid_input", "Unknown game action.")
        if not self._generation_lock.acquire(blocking=False):
            raise GameDevBridgeError("busy", "Wait for the current build.")
        try:
            with self._state_lock:
                if os.path.lexists(self._pending_dir):
                    raise GameDevBridgeError("pending", "Resolve the current build before editing the library.")
                if action == "delete" and os.path.lexists(self.build_root / _name(game_id, "game_id") / _HELD_RESULT):
                    raise GameDevBridgeError("result_held", "Publish the saved result before deleting this game.")
                if action == "rename":
                    if (not isinstance(title, str) or not 1 <= len(title.strip()) <= 100
                            or re.search(r"[\x00-\x1f]", title)):
                        raise GameDevBridgeError("workspace_name", "Enter a game name.")
                    data = self._workspace_or_legacy(game_id)
                    data["title"] = title.strip()
                    self._write_workspace(self._workspace_folder(game_id), data)
                    locator = self.build_root / game_id / "loomis-location.json"
                    if _direct_file(locator):
                        record = json.loads(_read_file(locator, 8192, "Game location"))
                        if isinstance(record.get("summary"), dict):
                            record["summary"]["title"] = data["title"]
                            with NamedTemporaryFile(prefix=".location-", dir=locator.parent, delete=False) as stream:
                                temp = Path(stream.name)
                                try:
                                    stream.write(json.dumps(record, ensure_ascii=False).encode("utf-8"))
                                    stream.close()
                                    temp.replace(locator)
                                finally:
                                    temp.unlink(missing_ok=True)
                    return {"ok": True, "title": data["title"]}
                check_session()
                _name(game_id, "game_id")
                self._storage()
                index = self.build_root / game_id
                if not _direct_directory(index, exists=True) or os.path.lexists(index / _REMOVED_GAME):
                    raise GameDevBridgeError("missing_revision", "The game no longer exists.")
                if delete_files:
                    return self._delete_game_files(game_id, index, delete_token, check_session)
                if os.path.lexists(index / "loomis-location.json"):
                    # Named workspaces live separately; only hide the account index.
                    index.rename(self.root / (".removed-" + game_id + "-" + uuid4().hex))
                else:
                    # Legacy workspaces store actual builds in this directory.
                    # Unchecked must leave their editor files at the same path too.
                    self._workspace_or_legacy(game_id)
                    self._write_workspace(index, {"game_id": game_id}, _REMOVED_GAME)
                self._delete_choice = None
                return {"ok": True}
        finally:
            self._generation_lock.release()

    @staticmethod
    def _delete_folder_identity(folder):
        current = folder.lstat()
        if (not stat.S_ISDIR(current.st_mode) or folder.resolve() != folder
                or getattr(current, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or os.path.ismount(folder)):
            raise GameDevBridgeError("delete_unsafe", "This game folder cannot be removed safely.")
        return current.st_dev, current.st_ino

    @staticmethod
    def _check_delete_tree(folder, device):
        # Reject junctions, symbolic links, volume mounts and special files before
        # any deletion. On Windows rmtree also does not traverse directory junctions.
        folders = [folder]
        count = 0
        while folders:
            current = Path(folders.pop())
            if (os.path.lexists(current / ".loomis" / "project.json")
                    or current != folder and os.path.lexists(current / ".loomis-owner")):
                raise GameDevBridgeError("delete_unsafe", "This folder overlaps another Loomis workspace.")
            with os.scandir(current) as children:
                for entry in children:
                    count += 1
                    if count > _MAX_DELETE_ENTRIES:
                        raise GameDevBridgeError("delete_unsafe", "There are too many files to remove safely.")
                    # Windows DirEntry.stat() reports st_dev as zero. Use the
                    # same volume metadata as the root, without following links.
                    item = os.lstat(entry.path)
                    if (item.st_dev != device
                            or getattr(item, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                            or not (stat.S_ISDIR(item.st_mode) or stat.S_ISREG(item.st_mode))
                            or (stat.S_ISDIR(item.st_mode) and os.path.ismount(entry.path))):
                        raise GameDevBridgeError("delete_unsafe", "Remove linked or special files from the game folder first.")
                    if stat.S_ISDIR(item.st_mode):
                        folders.append(entry.path)

    def _game_delete_info(self, game_id):
        self._delete_choice = None
        _name(game_id, "game_id")
        self._storage()
        index = self.build_root / game_id
        if not _direct_directory(index, exists=True) or os.path.lexists(index / _REMOVED_GAME):
            raise GameDevBridgeError("missing_revision", "The game no longer exists.")
        try:
            self._workspace_or_legacy(game_id)
            folder = self._workspace_folder(game_id)
            identity = self._delete_folder_identity(folder)
        except GameDevBridgeError as error:
            if error.code not in {"workspace_location", "delete_unsafe"}:
                raise
            return {"ok": True, "folder_path": None, "can_delete_files": False}
        token = uuid4().hex
        self._delete_choice = token, game_id, folder, identity, monotonic() + 1800
        return {"ok": True, "folder_path": str(folder), "can_delete_files": True, "delete_token": token}

    def _delete_game_files(self, game_id, index, token, check_session):
        choice, self._delete_choice = self._delete_choice, None
        if (not choice or not isinstance(token, str) or token != choice[0]
                or game_id != choice[1] or monotonic() >= choice[4]):
            raise GameDevBridgeError("delete_changed", "Check the game folder again before deleting its files.")
        _, _, folder, identity, _ = choice
        if self._workspace_folder(game_id) != folder or self._delete_folder_identity(folder) != identity:
            raise GameDevBridgeError("delete_changed", "The game folder changed. No files were removed.")
        for parent in folder.parents:
            if (os.path.lexists(parent / ".loomis" / "project.json")
                    or os.path.lexists(parent / ".loomis-owner")):
                raise GameDevBridgeError("delete_unsafe", "This folder overlaps another Loomis workspace.")
        try:
            self._check_delete_tree(folder, identity[0])
            check_session()
            quarantine = Path(mkdtemp(prefix=".loomis-removal-", dir=folder.parent))
        except OSError:
            raise GameDevBridgeError("delete_failed", "The game folder could not be removed. Close the editor and try again.") from None
        staged_game = quarantine / "game"
        staged_index = self.root / (".removed-" + game_id + "-" + uuid4().hex) if index != folder else None
        wiping = False
        moved_index = False
        moved_game = False
        try:
            if self._workspace_folder(game_id) != folder or self._delete_folder_identity(folder) != identity:
                raise GameDevBridgeError("delete_changed", "The game folder changed. No files were removed.")
            folder.rename(staged_game)
            moved_game = True
            if self._delete_folder_identity(staged_game) != identity:
                raise GameDevBridgeError("delete_changed", "The game folder changed. No files were removed.")
            self._check_delete_tree(staged_game, identity[0])
            if staged_index is not None:
                index.rename(staged_index)
                moved_index = True
            check_session()
            wiping = True
            shutil.rmtree(staged_game)
        except (OSError, GameDevBridgeError) as error:
            restored = True
            # Restore catalogue and any remaining files without replacing a path
            # that another program recreated while we held the workspace lock.
            for moved, source, destination in ((moved_game, staged_game, folder), (moved_index, staged_index, index)):
                if not moved:
                    continue
                try:
                    if source is not None and os.path.lexists(source) and not os.path.lexists(destination):
                        source.rename(destination)
                    else:
                        restored = False
                except OSError:
                    restored = False
            if wiping or not restored:
                raise GameDevBridgeError("delete_partial", "Deletion did not finish. Some game files may have been removed.") from None
            if isinstance(error, GameDevBridgeError):
                raise
            raise GameDevBridgeError("delete_failed", "The game folder could not be removed. Close the editor and try again.") from None
        finally:
            try:
                quarantine.rmdir()
            except OSError:
                # rmdir cannot erase a nonempty quarantine after a failed restore.
                pass
        result = {"ok": True, "files_deleted": True}
        if staged_index is not None:
            # The index was only kept for rollback. Remove known metadata,
            # without recursively deleting any unexpected file in the index.
            try:
                if not _direct_directory(staged_index, exists=True):
                    raise OSError("Unsafe removed game index")
                for name in ("loomis-location.json", _ACTIVE_SAVE):
                    path = staged_index / name
                    if _direct_file(path):
                        path.unlink()
                staged_index.rmdir()
            except OSError:
                result["cleanup_warning"] = True
        return result

    def _workspace_or_legacy(self, game_id):
        data = self._read_workspace(game_id)
        if data is not None:
            return data
        latest = self._recent(game_id)
        if not latest:
            raise GameDevBridgeError("missing_revision", "The game workspace is no longer available.")
        item = self._active_save(game_id, latest[0])
        team = item.get("team") or {}
        return {**_workspace_summary(item), "brief": "",
                "model_ids": [team["preset_id"], *team["reviewer_ids"]] if team else []}

    def _material_tree(self, root):
        if not _direct_directory(root):
            raise GameDevBridgeError("io_error", "The materials folder could not be opened safely.")
        if not root.is_dir():
            return []
        rows = []
        def visit(folder, depth):
            for entry in islice(folder.iterdir(), _MAX_MATERIAL_ITEMS + 1):
                if len(rows) >= _MAX_MATERIAL_ITEMS or depth > 4:
                    raise GameDevBridgeError("material_limit", "There are too many files or nested folders.")
                _material_component(entry.name)
                relative = list(entry.relative_to(root).parts)
                if _direct_directory(entry, exists=True):
                    rows.append({"path": relative, "directory": True})
                    visit(entry, depth + 1)
                elif _direct_file(entry):
                    rows.append({"path": relative, "directory": False, "size": entry.stat().st_size})
                else:
                    raise GameDevBridgeError("io_error", "Linked files are not allowed in game materials.")
        visit(root, 1)
        return sorted(rows, key=lambda row: tuple(part.casefold() for part in row["path"]))

    def _notes(self, game_id):
        path = self._workspace_folder(game_id) / "loomis-notes.json"
        if not os.path.lexists(path):
            return []
        if not _direct_file(path):
            raise GameDevBridgeError("io_error", "The game notes could not be opened safely.")
        rows = json.loads(_read_file(path, 512 * 1024, "Game notes"))
        if (not isinstance(rows, list) or len(rows) > 40 or any(
                not isinstance(row, dict) or not isinstance(row.get("id"), str)
                or not _TOKEN.fullmatch(row["id"]) or not isinstance(row.get("text"), str)
                or not 1 <= len(row["text"]) <= 2000 for row in rows)):
            raise GameDevBridgeError("io_error", "The game notes could not be read.")
        return rows

    def note(self, game_id, action, note_id=None, text=None):
        if action not in ("add", "edit", "remove") or ((action != "add" or note_id is not None) and (
                not isinstance(note_id, str) or not _TOKEN.fullmatch(note_id))):
            raise GameDevBridgeError("invalid_input", "Select a game note.")
        if action != "remove" and (not isinstance(text, str) or not 1 <= len(text.strip()) <= 2000):
            raise GameDevBridgeError("invalid_input", "Enter a note of up to 2000 characters.")
        with self._state_lock:
            data = self._workspace_or_legacy(game_id)
            folder = self._workspace_folder(game_id)
            rows = self._notes(game_id)
            if action == "add":
                existing = next((row for row in rows if row["id"] == note_id), None)
                if existing:
                    if existing["text"] != text.strip():
                        raise GameDevBridgeError("invalid_input", "This note was already saved with other text.")
                    return {"ok": True, "notes": rows}
                if len(rows) >= 40:
                    raise GameDevBridgeError("note_limit", "A game supports up to 40 notes.")
                rows.append({"id": note_id or uuid4().hex, "text": text.strip()})
            else:
                index = next((i for i, row in enumerate(rows) if row["id"] == note_id), None)
                if index is None:
                    raise GameDevBridgeError("invalid_input", "This note no longer exists.")
                # A crash can leave an acknowledged draft on disk. Retire only
                # that exact copy while the committed note still proves it was
                # saved. If the second write fails, the original is still intact.
                drafts = data.get("drafts")
                draft = drafts.get("note") if isinstance(drafts, dict) else None
                if (self._valid_draft("note", draft) and draft["key"] == note_id
                        and draft["text"].strip() == rows[index]["text"]):
                    del drafts["note"]
                    if not drafts:
                        del data["drafts"]
                    self._write_workspace(folder, data)
                if action == "remove":
                    rows.pop(index)
                else:
                    rows[index]["text"] = text.strip()
            self._write_workspace(folder, rows, "loomis-notes.json")
        return {"ok": True, "notes": rows}

    def workspace(self, game_id):
        with self._state_lock:
            data = self._workspace_or_legacy(game_id)
            folder = self._workspace_folder(game_id)
            notes = self._notes(game_id)
            # Never include unsent drafts in the workspace summary, plan or build payloads.
            drafts = data.pop("drafts", {})
            if not isinstance(drafts, dict):
                drafts = {}
            drafts = {k: v for k, v in drafts.items() if self._valid_draft(k, v)}
            if draft := drafts.get("note"):
                saved = next((row for row in notes if row["id"] == draft["key"]), None)
                # A crash can happen between the atomic notes write and clearing the composer.
                if saved and saved["text"] == draft["text"].strip():
                    del drafts["note"]
                elif draft["id"] and not saved:
                    drafts["note"] = {**draft, "id": None, "key": uuid4().hex}
            return {"ok": True, "workspace": data, "folder_path": str(folder), "notes": notes,
                    **({"drafts": drafts} if drafts else {}),
                    "materials": self._material_tree(folder / "materials")}

    @staticmethod
    def _valid_draft(kind, draft):
        if not isinstance(draft, dict) or not isinstance(draft.get("text"), str):
            return False
        if kind == "note":
            return (set(draft) == {"id", "key", "text"} and len(draft["text"]) <= 2000
                    and isinstance(draft["key"], str) and bool(_TOKEN.fullmatch(draft["key"]))
                    and (draft["id"] is None or draft["id"] == draft["key"]))
        if kind == "feedback":
            try:
                return (set(draft) == {"request_id", "text"} and len(draft["text"]) <= 1500
                        and isinstance(draft["request_id"], str)
                        and len(draft["request_id"]) in (32, 36) and bool(UUID(draft["request_id"])))
            except ValueError:
                return False
        return False

    def save_workspace(self, game_id, brief, ids, drafts=None):
        if brief is not None and (not isinstance(brief, str) or len(brief) > 4000):
            raise GameDevBridgeError("invalid_input", "Check the game brief.")
        if ids is not None:
            ids = self._workspace_team(ids)
        if drafts is not None and (not isinstance(drafts, dict) or set(drafts) - {"note", "feedback"}
                                   or any(v is not None and not self._valid_draft(k, v) for k, v in drafts.items())):
            raise GameDevBridgeError("invalid_input", "Check unsent game drafts.")
        if brief is None and ids is None and not drafts:
            raise GameDevBridgeError("invalid_input", "No game draft changes were supplied.")
        with self._state_lock:
            data = self._workspace_or_legacy(game_id)
            if drafts:
                saved = data.pop("drafts", {})
                current = {k: v for k, v in saved.items() if self._valid_draft(k, v)} if isinstance(saved, dict) else {}
                current.update(drafts)
                if any(current.values()):
                    data["drafts"] = {k: v for k, v in current.items() if v is not None}
            if brief is not None:
                data["brief"] = brief
            if ids is not None:
                data["model_ids"] = ids
            self._write_workspace(self._workspace_folder(game_id), data)
        return {"ok": True}

    def _import_materials(self, folder, root, target, sources, rows, check_session):
        parts = list(target.relative_to(root).parts)
        existing = {row["path"][-1].casefold() for row in rows if row["path"][:-1] == parts}
        names = [_material_component(source.name) for source in sources]
        folded = {name.casefold() for name in names}
        if len(folded) != len(names) or folded & existing:
            raise GameDevBridgeError("material_duplicate", "A file or folder with that name already exists.")
        if len(rows) + len(names) > _MAX_MATERIAL_ITEMS:
            raise GameDevBridgeError("material_limit", "There are too many materials.")
        remaining = _MAX_MATERIAL_TOTAL - sum(row.get("size", 0) for row in rows)
        # Copy and validate every selected file before publishing anything. The staging
        # directory is separate from the material listing and on the workspace volume.
        with TemporaryDirectory(prefix=".loomis-materials-", dir=folder) as staged:
            attempts = []
            for index, (source, name) in enumerate(zip(sources, names)):
                check_session()
                temp = Path(staged) / str(index)
                limit = min(_MAX_MATERIAL_FILE, remaining)
                wrote = 0
                with source.open("rb") as incoming, temp.open("xb") as out:
                    for chunk in iter(lambda: incoming.read(65536), b""):
                        wrote += len(chunk)
                        if wrote > limit:
                            raise GameDevBridgeError("material_limit", "The file exceeds the materials size limit.")
                        out.write(chunk)
                    out.flush()
                    os.fsync(out.fileno())
                remaining -= wrote
                attempts.append((temp, target / name))
            check_session()
            if target == root:
                root.mkdir(exist_ok=True, mode=0o700)
            if not _direct_directory(target, exists=True):
                raise GameDevBridgeError("material_name", "Open an existing materials folder.")
            published = []
            try:
                for temp, destination in attempts:
                    check_session()
                    staged_stat = temp.stat()
                    if sys.platform == "win32":
                        # Windows rename fails if the destination already exists.
                        temp.rename(destination)
                    else:
                        # POSIX rename can overwrite; a hard link gives exclusive publication.
                        os.link(temp, destination)
                    published.append((temp, destination, staged_stat))
                check_session()
            except (OSError, GameDevBridgeError) as error:
                partial = False
                for temp, destination, staged_stat in reversed(published):
                    try:
                        if sys.platform == "win32":
                            # Never remove an independently replaced file under the same name.
                            if not os.path.lexists(destination):
                                continue
                            if not _direct_file(destination) or not os.path.samestat(destination.stat(), staged_stat):
                                partial = True
                                continue
                            destination.rename(temp)
                        elif not destination.exists():
                            continue
                        elif _direct_file(destination) and os.path.samefile(temp, destination):
                            destination.unlink()
                        else:
                            partial = True
                    except OSError:
                        partial = True
                if partial:
                    raise GameDevBridgeError("material_partial", "Some files may have been attached. Refresh the materials list.") from None
                if isinstance(error, FileExistsError):
                    raise GameDevBridgeError("material_duplicate", "A file or folder with that name already exists.") from None
                raise
        return len(sources)

    @staticmethod
    def _preview_material(path):
        # Only a plain-text copy from the selected game's existing materials.
        error = GameDevBridgeError("material_text", "Choose a UTF-8 TXT or Markdown file up to 64 KiB.")
        if path.suffix.casefold() not in {".txt", ".md"} or not _direct_file(path):
            raise error
        before = path.stat()
        if before.st_nlink != 1 or before.st_size > 65536:
            raise error
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if not os.path.samestat(before, opened) or opened.st_nlink != 1:
                raise error
            data = stream.read(65537)
        if len(data) > 65536:
            raise error
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise error from None
        if not text.strip() or any(ord(c) < 32 and c not in "\n\r\t" or 127 <= ord(c) <= 159 for c in text):
            raise error
        return text

    def material(self, game_id, parent, action, name=None, check_session=None):
        if (not isinstance(parent, list) or len(parent) > (3 if action != "remove" else 4)
                or action not in ("folder", "import", "remove", "preview")):
            raise GameDevBridgeError("material_name", "Choose a materials folder.")
        parts = [_material_component(value) for value in parent]
        check_session = check_session or (lambda: None)
        sources = []
        if action == "import":
            with self._state_lock:
                check_session()
                self._workspace_or_legacy(game_id)
            selection = self._select_file("material")
            check_session()
            if not selection:
                return {**self.workspace(game_id), "imported": 0, "cancelled": True}
            selections = [selection] if isinstance(selection, (str, Path)) else selection
            if (not isinstance(selections, (list, tuple)) or len(selections) > _MAX_MATERIAL_ITEMS):
                raise GameDevBridgeError("material_limit", "There are too many materials.")
            sources = [_local_file(value) for value in selections]
        else:
            name = _material_component(name)
        with self._state_lock:
            check_session()
            data = self._workspace_or_legacy(game_id)
            folder = self._workspace_folder(game_id)
            root = folder / "materials"
            rows = self._material_tree(root)
            if action not in ("remove", "preview") and len(rows) >= _MAX_MATERIAL_ITEMS:
                raise GameDevBridgeError("material_limit", "There are too many materials.")
            target = root.joinpath(*parts)
            if parts and not _direct_directory(target, exists=True):
                raise GameDevBridgeError("material_name", "Open an existing materials folder.")
            if action == "preview":
                if not any(row["path"] == [*parts, name] and not row["directory"] for row in rows):
                    raise GameDevBridgeError("material_name", "Choose an existing material.")
                text = self._preview_material(target / name)
                check_session()
                return {"ok": True, "text": text}
            if action == "import":
                imported = self._import_materials(folder, root, target, sources, rows, check_session)
                return {"ok": True, "workspace": data, "materials": self._material_tree(root), "imported": imported}
            if not parts:
                root.mkdir(exist_ok=True, mode=0o700)
            destination = target / name
            same_name = next((row for row in rows if row["path"][:-1] == parts
                              and row["path"][-1].casefold() == name.casefold()), None)
            if action == "remove":
                if not same_name or same_name["path"][-1] != name:
                    raise GameDevBridgeError("material_name", "Choose a saved material or folder.")
                if same_name["directory"]:
                    if any(row["path"][:-1] == [*parts, name] for row in rows):
                        raise GameDevBridgeError("material_not_empty", "Remove the contents before removing this folder.")
                    destination.rmdir()
                else:
                    destination.unlink()
            elif same_name:
                raise GameDevBridgeError("material_duplicate", "A file or folder with that name already exists.")
            else:
                destination.mkdir(mode=0o700)
            return {"ok": True, "workspace": data, "materials": self._material_tree(root)}

    def reveal_materials(self, game_id):
        if not _windows_desktop():
            raise GameDevBridgeError("unavailable", "This button requires Windows File Explorer.")
        root = self._workspace_folder(game_id) / "materials"
        if not _direct_directory(root, exists=True):
            raise GameDevBridgeError("io_error", "No materials folder is available yet.")
        os.startfile(str(root))
        return {"ok": True}

    def select_godot(self):
        self._storage()
        selection = self._select_file("godot")
        if selection is None:
            current = self._configured_godot(self._settings())
            return {"ok": True, "godot_path": str(current) if current else None, "cancelled": True}
        editor = _godot_editor(selection)
        if not _editor_binary(editor):
            raise GameDevBridgeError("editor_path_invalid", "Choose the installed editor executable.")
        try:
            self._save_settings(godot_path=str(editor))
        except (OSError, GameDevBridgeError):
            raise GameDevBridgeError("editor_settings_failed", "Could not save the editor path in this profile.") from None
        return {"ok": True, "godot_path": str(editor), "cancelled": False}

    def select_studio(self):
        if not _windows_desktop():
            raise GameDevBridgeError("no_studio", "Open Roblox builds with Studio on Windows.")
        self._storage()
        selection = self._select_file("studio")
        if selection is None:
            current = self._configured_studio(self._settings())
            return {"ok": True, "studio_path": str(current) if current else None, "cancelled": True}
        editor = _studio_editor(selection)
        if not _editor_binary(editor):
            raise GameDevBridgeError("editor_path_invalid", "Choose the installed editor executable.")
        try:
            self._save_settings(studio_path=str(editor))
        except (OSError, GameDevBridgeError):
            raise GameDevBridgeError("editor_settings_failed", "Could not save the editor path in this profile.") from None
        return {"ok": True, "studio_path": str(editor), "cancelled": False}

    def select_asset(self, role):
        if not isinstance(role, str) or role not in ASSET_PATHS:
            raise GameDevBridgeError("invalid_input", "Choose a background PNG or a checkpoint WAV.")
        selection = self._select_file(role)
        if selection is None:
            return {"ok": True, "asset": None}
        path = _local_file(selection)
        if path.suffix.lower() != ASSET_PATHS[role][1]:
            raise GameDevBridgeError("invalid_input", "The chosen material has the wrong file type.")
        token = uuid4().hex
        with self._state_lock:
            while len(self._assets) >= _MAX_CHOICES:
                self._assets.pop(next(iter(self._assets)))
            self._assets[token] = (role, path)
        return {"ok": True, "asset": {"token": token, "name": path.name}}

    def _asset(self, role, token):
        if token is None:
            return None
        if not isinstance(token, str) or not _TOKEN.fullmatch(token):
            raise GameDevBridgeError("invalid_input", "Choose materials with the desktop file picker.")
        with self._state_lock:
            chosen = self._assets.get(token)
        if not chosen or chosen[0] != role:
            raise GameDevBridgeError("invalid_input", "Choose this material again with the desktop file picker.")
        return chosen[1]

    def _read_job(self, directory=None):
        directory = directory or self._pending_dir
        if not os.path.lexists(directory):
            return None
        record = directory / "request.json"
        if not _direct_directory(directory, exists=True) or not _direct_file(record):
            raise GameDevBridgeError("io_error", "The saved game request could not be opened safely.")
        data = json.loads(_read_file(record, MAX_PROJECT + 65536, "Saved game request"))
        if not isinstance(data, dict):
            raise GameDevBridgeError("io_error", "The saved game request could not be read.")
        UUID(data["request_id"])
        _name(data["game_id"], "game_id")
        if data.get("dimension") not in (None, "2D", "3D") or data.get("engine", "godot4") not in _ENGINE_FILE:
            raise GameDevBridgeError("io_error", "The saved engine could not be read.")
        if not isinstance(data["material_roles"], list) or set(data["material_roles"]) - ASSET_PATHS.keys():
            raise GameDevBridgeError("io_error", "The saved materials list could not be read.")
        _reviewer_ids(data)
        return data

    def _pending_view(self):
        try:
            job = self._read_job()
        except (FileNotFoundError, GameDevBridgeError):
            if not os.path.lexists(self._pending_dir):
                return None
            raise
        if not job:
            return None
        return {**{key: job[key] for key in ("request_id", "request", "preset_id", "game_id")},
                **({"reviewer_ids": job["reviewer_ids"]} if job.get("reviewer_ids") else {}),
                "engine": job.get("engine", "godot4")}

    def _start_job(self, options, *, request_id=None, dimension=None, issues=None):
        if (not isinstance(options, dict) or options.keys() - _GENERATE_FIELDS
                or type(options.get("preset_id")) is not int or options["preset_id"] <= 0):
            raise GameDevBridgeError("invalid_input", "Choose an online model and enter a game brief.")
        reviewer_ids = _reviewer_ids(options)
        request = _request_text(options.get("request"))
        game_id = options.get("game_id")
        engine = options.get("engine")
        if engine is not None and (not isinstance(engine, str) or engine not in _ENGINE_FILE):
            raise GameDevBridgeError("invalid_input", "Select the engine used for the game.")
        universal = options.get("universal", False)
        generated = options.get("source_project", False)
        if type(universal) is not bool or type(generated) is not bool or (universal and generated):
            raise GameDevBridgeError("invalid_input", "Check the game build request.")
        base_request_id = None
        prior = None
        source_kind = None
        assets = {}
        if options.get("prior_revision") is not None:
            record = self._revision(game_id, options["prior_revision"])
            if engine is not None and engine != record["engine"]:
                raise GameDevBridgeError("invalid_input", "A revision must use its original engine.")
            engine = record["engine"]
            source_dir = "Source" if engine == "unreal" else "source"
            source = self._series(game_id) / record["revision_id"] / source_dir / "game-spec.json"
            source_kind = record.get("kind", "parkour")
            if source_kind == SOURCE:
                if not generated:
                    raise GameDevBridgeError("invalid_input", "This revision requires source generation.")
                base_request_id = str(UUID(record["request_id"]))
            elif source_kind == COLLECTION:
                prior = read_collection(_read_file(source, MAX_SPEC_BYTES, "Collection room"))
                universal = not generated
            else:
                prior = load_spec(source)
                if not generated:
                    assets = load_assets(prior, source.parent)
        else:
            game_id = "game-" + uuid4().hex[:12] if game_id is None else _name(game_id, "game_id")
            if os.path.lexists(self.build_root / game_id):
                work = self._read_workspace(game_id)
                if work and not self._recent(game_id) and (engine is None or engine == work["engine"]):
                    engine = work["engine"]
                else:
                    raise GameDevBridgeError("invalid_input", "This game already exists. Choose a revision to continue it.")
        if engine in ENTRY or generated:
            if not self._read_workspace(game_id) or not options.get("approved_plan"):
                raise GameDevBridgeError("plan_required", "Approve a saved game plan first.")
            if any(options.get(role) for role in ASSET_PATHS):
                raise GameDevBridgeError("invalid_input", "This builder uses a self-contained layout.")
            universal = not generated
        for role in ASSET_PATHS:
            if selection := self._asset(role, options.get(role)):
                if source_kind == COLLECTION:
                    raise GameDevBridgeError("invalid_input", "This scene has no parkour material roles.")
                assets[role] = load_asset(role, selection)
        extended = options.get("extended_output", False)
        if type(extended) is not bool or extended and not generated:
            raise GameDevBridgeError("invalid_input", "Extended output needs a source project.")
        edits = {}
        if "review_edits" in options:
            if not generated or not base_request_id:
                raise GameDevBridgeError("invalid_input", "A source revision is required.")
            edits = self._selected_edits(game_id, record["revision_id"], options["review_edits"])
            if edits:
                snapshot = validate_project(json.loads(_read_file(source, MAX_PROJECT, "Source")), engine, game_id)
                updated = with_source_edits(snapshot, edits)
                try:
                    source_context(updated.editable(), request, required=edits.keys() & updated.files.keys())
                except GameSpecError:
                    raise GameDevBridgeError("source_limit", "Select fewer edits.") from None
        data = {"request_id": str(request_id or uuid4()), "request": request, "game_id": game_id, "preset_id": options["preset_id"],
                "material_roles": sorted(assets),
                "prior_design": prior.editable() if source_kind == COLLECTION else _editable(prior) if prior else None,
                **({"dimension": dimension} if dimension else {}),
                **({"source_project": True} if generated else {}),
                **({"extended_output": True} if extended else {}),
                **({"compiler_issues": issues} if issues else {}),
                **({"source_edits": edits} if edits else {}),
                **({"base_request_id": base_request_id} if base_request_id else {}),
                **({"universal": True} if universal else {}),
                **({"source_kind": source_kind} if (universal or generated) and prior else {}),
                **({"engine": engine} if engine and engine != "godot4" else {}),
                **({"reviewer_ids": reviewer_ids} if reviewer_ids else {}),
                **({"approved_plan": self._plan_reference(options["approved_plan"])} if "approved_plan" in options else {})}
        self._storage(create=True)
        with TemporaryDirectory(prefix=".game-request-", dir=self.root) as staged:
            stage = Path(staged)
            for role, contents in assets.items():
                with (stage / ASSET_PATHS[role][0]).open("wb") as stream:
                    stream.write(contents)
                    stream.flush()
                    os.fsync(stream.fileno())
            with (stage / "request.json").open("w", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            stage.rename(self._pending_dir)
        return data

    def _run_design(self, transport, data, *, initial=False, retry=False):
        try:
            return self._process_design(transport, data, initial=initial, retry=retry)
        except (OSError, RuntimeError, ValueError) as exc:
            if data.get("source_project") and _direct_file(self._pending_dir / "design.json"):
                try:
                    self._ready_source(self._pending_dir)
                except (OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError):
                    pass
                else:
                    raise GameDevBridgeError("result_saved", "Retry local publication or hold this result.") from exc
            raise

    def _process_design(self, transport, data, *, initial=False, retry=False, held=None):
        request_id = data["request_id"]
        saved_path = (held or self._pending_dir) / "design.json"
        if held is not None or os.path.lexists(saved_path):
            if not _direct_file(saved_path):
                raise GameDevBridgeError("io_error", "The saved design could not be opened safely.")
            limit = MAX_PROJECT + 65536 if data.get("source_project") else MAX_SPEC_BYTES * 2
            reply = json.loads(_read_file(saved_path, limit, "Saved design"))
        else:
            reply = None if initial else transport("GET", request_id)
            if reply is None:
                if not initial and not retry:
                    return {"ok": True, "state": "not_found", "request_id": request_id, "preset_id": data["preset_id"],
                            "guidance": self._guidance_view()}
                try:
                    reply = transport("POST", "", data)
                except GameDevBridgeError as error:
                    if error.code in {"plan_required", "source_missing", "invalid_input"}:
                        # A local rejection before a claim cannot incur a provider charge.
                        # Keep the submitted material even when this was an explicit retry.
                        self._retire_job(preserve=True)
                    raise
        state = reply.get("state")
        engine = data.get("engine", "godot4")
        if reply.get("engine", "godot4") != engine:
            raise GameDevBridgeError("connection", "The response belongs to a different engine.")
        if reply.get("request_id") != request_id or state not in {
            "running", "ready", "not_sent", "rejected", "invalid_design", "outcome_unknown", "unsupported",
            "channel_unavailable",
        }:
            raise GameDevBridgeError("connection", "Could not confirm the status of the game design.")
        result = {key: reply.get(key) for key in ("known_tokens", "usage_unknown", "state")}
        if reply.get("issues"):
            result["issues"] = reply["issues"]
        if data.get("source_project"):
            result["source_project"] = True
        if data.get("reviewer_ids"):
            size, completed = reply.get("team_size"), reply.get("team_completed")
            if type(size) is int and size == len(data["reviewer_ids"]) + 1 and type(completed) is int and 0 <= completed <= size:
                result.update(team_size=size, team_completed=completed)
        if state == "ready":
            raw = reply.get("design")
            generated = data.get("source_project", False)
            collection = False
            if generated:
                spec = validate_project(raw, engine, data["game_id"])
            else:
                collection = isinstance(raw, dict) and raw.get("kind") == COLLECTION
                encoded = json.dumps(raw, ensure_ascii=False).encode("utf-8")
                spec = read_collection(encoded) if collection else parse_spec(encoded)
                kind = COLLECTION if collection else "parkour"
                if (spec.game_id != data["game_id"] or data.get("source_kind", kind) != kind
                        or (collection and (not data.get("universal") or data["material_roles"]))
                        or (not collection and dict(spec.assets) != {
                            role: ASSET_PATHS[role][0] for role in data["material_roles"]
                        })):
                    raise GameDevBridgeError("invalid_input", "The model result does not match the saved request.")
            if not held and not os.path.lexists(saved_path):
                with NamedTemporaryFile(prefix=".design-", dir=self._pending_dir, delete=False) as stream:
                    temp = Path(stream.name)
                    try:
                        stream.write(json.dumps(reply, ensure_ascii=False).encode("utf-8"))
                        stream.flush()
                        os.fsync(stream.fileno())
                        stream.close()
                        temp.replace(saved_path)
                    finally:
                        temp.unlink(missing_ok=True)
            selected = {} if generated or collection else load_assets(spec, self._pending_dir)
            series = self._series(spec.game_id)
            params = {"request_id": UUID(request_id), "series_name": series.name}
            if data.get("dimension"):
                params["dimension"] = data["dimension"]
            if generated:
                editor = self._installed_editor(engine) if engine in ENTRY else None
                built = build_source(spec, series, editor=editor, request_id=params["request_id"],
                                     dimension=data.get("dimension"))
            elif engine in ENTRY:
                built = build_native(spec, selected, series.parent, engine=engine,
                                     editor=self._installed_editor(engine), **params)
            else:
                render = _build_roblox_spec if engine == "roblox-studio" else _build_validated_spec
                built = render(spec, selected, series.parent, **params)
            if data.get("reviewer_ids"):
                roster = {"preset_id": data["preset_id"], "reviewer_ids": data["reviewer_ids"]}
                with NamedTemporaryFile(prefix=".team-", dir=built, delete=False) as stream:
                    temp = Path(stream.name)
                    try:
                        stream.write(json.dumps(roster).encode("utf-8"))
                        stream.flush()
                        os.fsync(stream.fileno())
                        stream.close()
                        temp.replace(built / "loomis-team.json")
                    finally:
                        temp.unlink(missing_ok=True)
            result["revision"] = self._revision(spec.game_id, built.name)
            self._retire_job(directory=held)
            if data.get("compiler_issues") and self._recheck and request_id == self._recheck[0]:
                compiler = self._recheck[1]
                self._recheck = None
                try:
                    result["script_check"] = self._inspect_scripts(spec.game_id, built.name,
                                                                   offer=False, compiler=compiler)
                except (OSError, RuntimeError, ValueError):
                    result["script_check"] = {"status": "incomplete"}
        elif state == "unsupported" and not held:
            self._retire_job(preserve=True)
        return {"ok": True, **result, "request_id": request_id, "preset_id": data["preset_id"],
                "guidance": self._guidance_view()}

    def _held_directory(self, game_id):
        index = self.build_root / _name(game_id, "game_id")
        if not _direct_directory(index, exists=True):
            raise GameDevBridgeError("missing_revision", "The game index could not be opened.")
        return index / _HELD_RESULT

    def _ready_source(self, directory):
        job = self._read_job(directory)
        if not job or not job.get("source_project"):
            raise GameDevBridgeError("pending", "No saved source result.")
        path = directory / "design.json"
        if not _direct_file(path):
            raise GameDevBridgeError("pending", "Wait for the saved result.")
        reply = json.loads(_read_file(path, MAX_PROJECT + 65536, "Saved design"))
        if (not isinstance(reply, dict) or reply.get("request_id") != job["request_id"] or reply.get("state") != "ready"
                or reply.get("engine", "godot4") != job.get("engine", "godot4")):
            raise GameDevBridgeError("pending", "The saved result does not match the request.")
        validate_project(reply.get("design"), job.get("engine", "godot4"), job["game_id"])
        return job

    def hold_result(self, request_id):
        """Free the global queue only after the complete response is on local storage."""
        if not self._generation_lock.acquire(blocking=False):
            raise GameDevBridgeError("busy", "A build is in progress.")
        try:
            self._storage()
            with self._state_lock:
                job = self._ready_source(self._pending_dir)
                target = self._held_directory(job["game_id"])
                if request_id != job["request_id"] or os.path.lexists(target):
                    raise GameDevBridgeError("pending", "Check the saved result.")
                self._pending_dir.rename(target)
            return {"ok": True, "game_id": job["game_id"]}
        finally:
            self._generation_lock.release()

    def _recover_location(self, directory, job, check_session):
        """Rebuild the held snapshot in a fresh child of a natively selected directory."""
        index = directory.parent
        locator = index / "loomis-location.json"
        if not _direct_file(locator) or os.path.lexists(index / _REMOVED_GAME):
            raise GameDevBridgeError("workspace_location", "Check the saved game location.")
        original = _read_file(locator, 8192, "Game location")
        previous = json.loads(original)
        summary = self._location_summary(index)
        old = Path(previous["folder"])
        engine = job.get("engine", "godot4")
        if (not summary or summary["engine"] != engine or summary.get("dimension") != job.get("dimension")
                or not old.is_absolute() or old.drive.startswith("\\\\") or os.path.lexists(old)
                or not _TOKEN.fullmatch(previous.get("proof", ""))):
            raise GameDevBridgeError("workspace_location", "The original location must be unavailable.")
        parent = self._select_file("directory")
        if not parent:
            return False
        check_session()
        parent = Path(parent)
        if (not _local_absolute(parent) or not _direct_directory(parent, exists=True)
                or parent.is_relative_to(self.root.parent.parent)):
            raise GameDevBridgeError("workspace_location", "Select a local folder outside the profile.")
        component = _workspace_component(summary["title"], engine)
        folder = parent / component
        if folder == old or os.path.lexists(folder):
            raise GameDevBridgeError("workspace_exists", "Select a new location.")
        proof = uuid4().hex
        data = {**summary, "brief": _request_text(job["request"]),
                "model_ids": [job["preset_id"], *_reviewer_ids(job)]}
        destination = dict(folder=str(folder), component=component, proof=proof, summary=summary)
        if len(json.dumps(destination, ensure_ascii=False).encode()) > 8192:
            raise GameDevBridgeError("workspace_location", "Choose a shorter path.")
        with TemporaryDirectory(prefix=".loomis-recover-", dir=parent) as temp:
            stage = Path(temp)
            self._write_workspace(stage, data)
            (stage / ".loomis-owner").write_text(proof, encoding="ascii")
            raw = json.loads(_read_file(directory / "design.json", MAX_PROJECT + 65536, "Saved design"))
            spec = validate_project(raw["design"], engine, job["game_id"])
            editor = self._installed_editor(engine) if engine in ENTRY else None
            build_source(spec, stage, editor=editor, request_id=UUID(job["request_id"]),
                         dimension=job.get("dimension"))
            with self._state_lock:
                check_session()
                if (not _direct_directory(parent, exists=True) or os.path.lexists(folder) or os.path.lexists(old)
                        or not _direct_file(locator) or _read_file(locator, 8192, "Game location") != original):
                    raise GameDevBridgeError("workspace_location", "The game location changed.")
                # Keep the previous locator for manual rollback. Never remove an old project.
                self._write_workspace(index, previous, ".previous-location-" + proof + ".json")
                stage.rename(folder)
                self._write_workspace(index, destination, locator.name)
        return True

    def recover_result(self, game_id, check_session):
        return self.publish_result(game_id, recover=check_session)

    def publish_result(self, game_id, *, recover=None):
        """Retry only local file creation. A failed attempt leaves the saved response intact."""
        if not self._generation_lock.acquire(blocking=False):
            raise GameDevBridgeError("busy", "A build is in progress.")
        try:
            self._storage()
            directory = self._held_directory(game_id)
            job = self._ready_source(directory)
            if job["game_id"] != game_id or os.path.lexists(self._pending_dir):
                raise GameDevBridgeError("pending", "Check the pending request first.")
            if recover and not self._recover_location(directory, job, recover):
                return {"ok": True, "cancelled": True}
            return self._process_design(None, job, held=directory)
        finally:
            self._generation_lock.release()

    def _retire_job(self, *, preserve=False, directory=None):
        if preserve:
            retired = self.root / (".closed-design-" + UUID(self._read_job()["request_id"]).hex)
        else:
            retired = self.root / (".retired-design-" + uuid4().hex)
        with self._state_lock:
            (directory or self._pending_dir).rename(retired)
        if not preserve:
            try:
                shutil.rmtree(retired)
            except OSError:
                logger.warning("Could not remove retired GameDev files.")

    def generate(self, transport, options):
        if not self._generation_lock.acquire(blocking=False):
            raise GameDevBridgeError("busy", "Another GameDev revision is already building.")
        try:
            self._storage()
            if self._read_job() is not None:
                raise GameDevBridgeError("pending", "Check the saved request before starting another build.")
            dimension = None
            if isinstance(options, dict) and options.get("game_id") is not None:
                game_id = _name(options["game_id"], "game_id")
                if os.path.lexists(self.build_root / game_id) and (work := self._read_workspace(game_id)):
                    dimension = work.get("dimension")
                    self._plan_reference(options.get("approved_plan"))
                    ids = [options.get("preset_id"), *_reviewer_ids(options)]
                    if os.path.lexists(self._held_directory(game_id)):
                        raise GameDevBridgeError("result_held", "Publish the saved result first.")
                    if (_request_text(options.get("request")) != work["brief"].strip()
                            or ids != work["model_ids"] or (options.get("engine") or work["engine"]) != work["engine"]):
                        raise GameDevBridgeError("plan_stale", "The plan, saved brief or team changed.")
                    ref = options["approved_plan"]
                    with self._plan_lock:
                        required = self._plan_tools.get(ref["digest"])
                    if required is None:
                        # A restarted bridge or evicted entry must never imply an empty tool list.
                        result = self.plan_get(transport, game_id)
                        plan = result.get("plan") or {}
                        if (plan.get("state") != "approved" or plan.get("engine") != work["engine"]
                                or any(plan.get(k) != v for k, v in ref.items()) or "missing_components" not in result):
                            raise GameDevBridgeError("plan_required", "Recheck the current game plan.")
                        missing = result["missing_components"]
                    else:
                        missing = self._missing_components(work["engine"], required)
                    if missing:
                        raise GameDevBridgeError("components_missing", "Check required components before building.")
            job = self._start_job(options, dimension=dimension)
            return self._run_design(transport, job, initial=True)
        finally:
            self._generation_lock.release()

    def resume_design(self, transport, retry=False):
        if not self._generation_lock.acquire(blocking=False):
            raise GameDevBridgeError("busy", "Another GameDev revision is already building.")
        try:
            self._storage()
            job = self._read_job()
            return self._run_design(transport, job, retry=retry) if job else {
                "state": "no_job", "guidance": self._guidance_view(), **self.catalog(),
            }
        finally:
            self._generation_lock.release()

    def dismiss_design(self, transport):
        if not self._generation_lock.acquire(blocking=False):
            raise GameDevBridgeError("busy", "Another GameDev revision is already building.")
        try:
            self._storage()
            job = self._read_job()
            if job:
                reply = transport("GET", job["request_id"])
                if reply and reply.get("state") in {"running", "ready"}:
                    raise GameDevBridgeError("pending", "Check the saved request before starting another build.")
                self._retire_job(preserve=True)
            return {"ok": True, "guidance": self._guidance_view()}
        finally:
            self._generation_lock.release()

    def _read_guidance(self):
        if not os.path.lexists(self._guidance_path):
            return None
        if not _direct_file(self._guidance_path):
            raise GameDevBridgeError("io_error", "The saved guidance could not be opened safely.")
        data = json.loads(_read_file(self._guidance_path, 8192, "Game guidance"))
        if not isinstance(data, dict):
            raise GameDevBridgeError("io_error", "The saved guidance could not be read.")
        UUID(data["request_id"])
        _name(data["game_id"], "game_id")
        return data

    def _guidance_revision(self, game_id, request_id):
        # The full receipt ID must match, even though folder names use a shorter ID.
        try:
            candidate = self._revision(game_id, "rev-" + UUID(request_id).hex[:16])
        except GameDevBridgeError as error:
            if error.code == "missing_revision":
                return None
            raise
        return candidate if candidate["request_id"] == request_id else None

    def _guided_id(self, note):
        return str(uuid5(UUID(note["request_id"]), "loomis-followup:" + note["text"]))

    def _guidance_view(self):
        with self._state_lock:
            note = self._read_guidance()
            if note is None:
                return None
            base = self._guidance_revision(note["game_id"], note["request_id"])
            followup = self._guided_id(note)
            pending = self._read_job()
            if self._guidance_revision(note["game_id"], followup):
                status = "applied"
            elif pending and followup == pending["request_id"]:
                status = "submitted"
            elif self._guidance_retired(followup):
                status = "closed"
            elif base:
                status = "ready"
            elif pending and pending["request_id"] == note["request_id"]:
                status = "saved"
            else:
                status = "no_base"
            return {"request_id": note["request_id"], "text": note["text"], "state": status,
                    "title": base["title"] if base else None,
                    **({"team_size": len(note["reviewer_ids"]) + 1} if note.get("reviewer_ids") else {})}

    def save_guidance(self, request_id, text):
        text = _request_text(text)
        if len(text) > 1000:
            raise GameDevBridgeError("invalid_input", "Game guidance must be at most 1000 characters.")
        self._storage()
        with self._state_lock:
            job = self._read_job()
            if job is None or request_id != job["request_id"]:
                raise GameDevBridgeError("guidance_stale", "The request changed. The note was not attached.")
            old = self._read_guidance()
            if old and old["request_id"] != request_id and self._guided_id(old) != request_id:
                raise GameDevBridgeError("guidance_pending", "Close or apply the saved guidance first.")
            note = {key: job[key] for key in ("request_id", "game_id", "preset_id")}
            if job.get("reviewer_ids"):
                note["reviewer_ids"] = job["reviewer_ids"]
            if job.get("universal"):
                note["universal"] = True
            note["text"] = text
            with NamedTemporaryFile(prefix=".guidance-", dir=self.root, delete=False) as stream:
                temp = Path(stream.name)
                try:
                    stream.write(json.dumps(note, ensure_ascii=False).encode("utf-8"))
                    stream.flush()
                    os.fsync(stream.fileno())
                    stream.close()
                    temp.replace(self._guidance_path)
                finally:
                    temp.unlink(missing_ok=True)
        return {"ok": True, "guidance": self._guidance_view()}

    def apply_guidance(self, transport, request_id):
        if not self._generation_lock.acquire(blocking=False):
            raise GameDevBridgeError("busy", "Another GameDev revision is already building.")
        try:
            self._storage()
            with self._state_lock:
                note = self._read_guidance()
                if not note or request_id != note["request_id"]:
                    raise GameDevBridgeError("guidance_stale", "The saved note changed.")
                if self._read_job():
                    raise GameDevBridgeError("pending", "Check the saved request before starting another build.")
                if self._read_workspace(note["game_id"]):
                    raise GameDevBridgeError("plan_required", "Move the guidance into the brief and approve a revised plan.")
                base = self._guidance_revision(note["game_id"], note["request_id"])
                if base is None:
                    raise GameDevBridgeError("guidance_stale", "The source version has not finished.")
                followup = self._guided_id(note)
                if self._guidance_revision(note["game_id"], followup):
                    raise GameDevBridgeError("guidance_stale", "This note already has a saved build.")
                if self._guidance_retired(followup):
                    raise GameDevBridgeError("guidance_stale", "This follow-up was closed. Start a new revision explicitly.")
                data = self._start_job({
                    "request": note["text"], "game_id": note["game_id"], "preset_id": note["preset_id"],
                    "prior_revision": base["revision_id"], "engine": base["engine"],
                    **({"universal": True} if note.get("universal") else {}),
                    **({"reviewer_ids": note["reviewer_ids"]} if note.get("reviewer_ids") else {}),
                }, request_id=UUID(followup))
            return self._run_design(transport, data, initial=True)
        finally:
            self._generation_lock.release()

    def _guidance_retired(self, request_id):
        path = self.root / (".closed-design-" + UUID(request_id).hex)
        return os.path.lexists(path)

    def clear_guidance(self, request_id):
        self._storage()
        with self._state_lock:
            note = self._read_guidance()
            if note is None or note["request_id"] != request_id:
                raise GameDevBridgeError("guidance_stale", "The saved note changed.")
            if not _direct_file(self._guidance_path):
                raise GameDevBridgeError("io_error", "The saved note could not be opened safely.")
            history = self.root / (".closed-guidance-" + uuid4().hex)
            self._guidance_path.rename(history)
        return {"ok": True}

    def export_roblox(self, game_id, revision_id):
        if not self._generation_lock.acquire(blocking=False):
            raise GameDevBridgeError("busy", "Another GameDev operation is already running.")
        try:
            revision = self._revision(game_id, revision_id)
            if revision["engine"] != "godot4" or revision.get("kind") in (COLLECTION, SOURCE):
                raise GameDevBridgeError("invalid_input", "Only Godot parkour courses can be exported to Roblox Studio.")
            source = Path(revision["project_path"]).parent / "source" / "game-spec.json"
            if not _direct_directory(self.export_root):
                raise GameDevBridgeError("io_error", "GameDev exports cannot be linked to another folder.")
            self.export_root.mkdir(mode=0o700, exist_ok=True)
            if not _direct_directory(self.export_root, exists=True):
                raise GameDevBridgeError("io_error", "GameDev export storage could not be opened safely.")
            built = build_roblox_parkour(source, self.export_root)
            return {"ok": True, "place_path": str(built / "parkour.rbxlx")}
        finally:
            self._generation_lock.release()

    def open(self, game_id, revision_id):
        revision = self._revision(game_id, revision_id)
        if revision["engine"] in ENTRY:
            engine = revision["engine"]
            editor = self._installed_editor(engine)
            if not _editor_binary(editor):
                raise GameDevBridgeError("editor_required", "Select the installed editor.")
            path = revision["project_path"]
            if engine == "unity":
                _start_editor(editor, "-projectPath", path)
            else:
                _start_editor(editor, path)
            return {"ok": True}
        if revision["engine"] != "godot4":
            raise GameDevBridgeError("invalid_input", "Open the saved place from Roblox Studio.")
        godot = self._configured_godot(self._settings())
        if godot is None:
            raise GameDevBridgeError("no_godot", "Select the installed Godot 4 editor first.")
        folder = Path(revision["project_path"]).parent
        _start_editor(godot, "--editor", "--path", str(folder))
        return {"ok": True}

    def open_studio(self, game_id, revision_id):
        revision = self._revision(game_id, revision_id)
        if revision["engine"] != "roblox-studio":
            raise GameDevBridgeError("invalid_input", "Select a saved Roblox Studio version.")
        studio = self._configured_studio(self._settings())
        if studio is None:
            raise GameDevBridgeError("no_studio", "Select the installed Roblox Studio editor first.")
        _start_editor(studio, "--task", "EditFile", "--localPlaceFile", revision["project_path"])
        return {"ok": True}

    def reveal(self, game_id, revision_id):
        revision = self._revision(game_id, revision_id)
        if not _windows_desktop():
            raise GameDevBridgeError("unavailable", "Open the saved project folder from the displayed path.")
        folder = Path(revision["project_path"])
        os.startfile(str(folder if revision["engine"] == "unity" else folder.parent))
        return {"ok": True}


def bridge_reply(operation, *args):
    """Report only typed, user-actionable errors across the untrusted WebView bridge."""
    try:
        return operation(*args)
    except GameDevBridgeError as exc:
        return {"ok": False, "code": exc.code, "error": str(exc)}
    except GameSpecError as exc:
        return {"ok": False, "code": "invalid_input", "error": str(exc)}
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        return {"ok": False, "code": "io_error", "error": "GameDev could not read, build or open those local files."}

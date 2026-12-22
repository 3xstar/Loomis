"""One-time, opt-in import for the packaged stable desktop, before opening its database."""
import json
import os
import shutil
import sqlite3
import stat
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

IMPORTED = ".beta-import-v1"
DECLINED = ".keep-stable-v1"
ALTERNATE = "Loomis-From-Beta"
SKIP = {".desktop-server.lock", ".migration-lock", ".data-migrated", IMPORTED, DECLINED,
        "loomis.db", "loomis.db-journal", "loomis.db-wal", "loomis.db-shm"}


class UpgradeError(RuntimeError):
    pass


def _check(path, directory=False):
    info = path.lstat()
    if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
            or (not directory and info.st_nlink != 1)):
        raise UpgradeError("Profile contains a link, redirection or special file.")
    return info


@contextmanager
def _lock(path):
    if os.path.lexists(path):
        _check(path)
    with path.open("a+b") as handle:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _remap(value, source, target):
    if not value:
        return value
    path = Path(value)
    if ".." in path.parts:
        raise UpgradeError("Ambiguous workspace path.")
    if path.is_relative_to(source):
        return str(target / path.relative_to(source))
    return value


def _database(source, stage, target, *, legacy=False):
    db = source / "loomis.db"
    _check(db)
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = db.with_name(db.name + suffix)
        if os.path.lexists(sidecar):
            _check(sidecar)
    deadline = monotonic() + 120

    def progress(status, remaining, total):
        if monotonic() > deadline:
            raise UpgradeError("Database backup timed out.")

    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=2)) as old, \
            closing(sqlite3.connect(stage / db.name)) as new:
        old.backup(new, pages=512, progress=progress)
        new.execute("PRAGMA trusted_schema=OFF")
        if new.execute("SELECT 1 FROM sqlite_master WHERE type='trigger'").fetchone():
            raise UpgradeError("Unexpected database triggers.")
        tables = {row[0] for row in new.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"users", "projects"} <= tables:
            raise UpgradeError("Unrecognised beta database.")
        with new:
            for table, field in (("users", "default_projects_dir"), ("users", "mobile_download_dir"),
                                 ("projects", "workspace_path"), ("project_setups", "workspace"),
                                 ("host_tool_paths", "path")):
                if field not in {row[1] for row in new.execute(f"PRAGMA table_info({table})")}:
                    continue
                for row, value in new.execute(f"SELECT rowid, {field} FROM {table}").fetchall():
                    if legacy and value and Path(value).parts[:1] == ("workspaces",):
                        value = str(source / value)
                    updated = _remap(value, source, target)
                    if updated != value:
                        new.execute(f"UPDATE {table} SET {field}=? WHERE rowid=?", (updated, row))
        if new.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise UpgradeError("Invalid database copy.")
        new.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def _tool_settings(dst, relative, source, target):
    preferences = relative == Path("desktop_preferences.json")
    editor = (len(relative.parts) == 4 and relative.parts[:2] == ("game-dev", "accounts")
              and relative.name == "settings.json")
    if not preferences and not editor:
        return
    if dst.stat().st_size > 1024 * 1024:
        raise UpgradeError("Settings file too large.")
    try:
        item = json.loads(dst.read_bytes())
    except (ValueError, UnicodeError):
        # Legacy versions may have opaque preferences. Keep the original bytes.
        return
    if not isinstance(item, dict):
        return
    paths = item.get("customToolPaths") if preferences else item
    if not isinstance(paths, dict):
        return
    changed = False
    for key, value in paths.items():
        if not isinstance(value, str) or (editor and key not in {
                "godot_path", "unity_path", "unreal_path", "studio_path"}):
            continue
        updated = _remap(value, source, target)
        if value != updated:
            paths[key] = updated
            changed = True
    if changed:
        encoded = json.dumps(item, ensure_ascii=False).encode()
        if editor and len(encoded) > 8192:
            raise UpgradeError("Updated game settings too large.")
        dst.write_bytes(encoded)


def _copy(source, stage, target, *, legacy=False):
    for folder, dirs, files in os.walk(source, onerror=_raise):
        root = Path(folder)
        relative = root.relative_to(source)
        if legacy and root == source:
            dirs[:] = [name for name in dirs if name in {"workspaces", "temp_uploads", "logs", "game-dev"}]
            files = [name for name in files if name in {".secret_key", ".github-token-key"}]
        for name in dirs:
            _check(root / name, True)
            (stage / relative / name).mkdir()
        for name in files:
            if root == source and name.casefold() in SKIP:
                continue
            src = root / name
            dst = stage / relative / name
            before = _check(src)
            shutil.copyfile(src, dst)
            after = _check(src)
            if (not os.path.samestat(before, after) or before.st_size != dst.stat().st_size
                    or before.st_mtime_ns != after.st_mtime_ns):
                raise UpgradeError("Source changed during import.")
            if (name == "loomis-location.json" and len(relative.parts) == 5
                    and relative.parts[:2] == ("game-dev", "accounts") and relative.parts[3] == "games"):
                if before.st_size > 8192:
                    raise UpgradeError("Invalid game locator.")
                item = json.loads(dst.read_bytes())
                if not isinstance(item, dict) or not isinstance(item.get("folder"), str):
                    raise UpgradeError("Invalid game locator.")
                item["folder"] = _remap(item["folder"], source, target)
                data = json.dumps(item, ensure_ascii=False).encode()
                if len(data) > 8192:
                    raise UpgradeError("Game locator too long.")
                dst.write_bytes(data)
            _tool_settings(dst, relative / name, source, target)
            shutil.copystat(src, dst)
    if legacy:
        _database(source, stage, target, legacy=True)
    else:
        _database(source, stage, target)


def import_legacy_profile(installation, legacy, target):
    """Leave legacy files intact and publish a complete snapshot in one rename."""
    with _lock(target.parent / ".loomis-legacy-import.lock"):
        if os.path.lexists(target):
            _check(target, True)
            if (target / ".data-migrated").exists() or (target / "loomis.db").exists():
                return
        with TemporaryDirectory(dir=target.parent, prefix=".loomis-legacy-") as tmp:
            stage = Path(tmp) / "profile"
            stage.mkdir()
            if installation != target and (installation / "loomis.db").is_file():
                _copy(installation, stage, target, legacy=True)
            for name in ("desktop_session.json", "desktop_preferences.json", "relay_cache.json"):
                source = legacy / name
                if source.is_file():
                    _check(source)
                    shutil.copyfile(source, stage / name)
            (stage / ".data-migrated").touch()
            if target.exists():
                # A declined Beta import or pre-existing settings must survive.
                # Never merge a legacy database into a populated directory.
                if (stage / "loomis.db").exists():
                    if any(item.name != DECLINED for item in target.iterdir()):
                        raise UpgradeError("Legacy import destination is occupied.")
                    if _marked(target, DECLINED):
                        (stage / DECLINED).touch()
                    # Do not place an existing profile under automatic temporary cleanup.
                    previous = target.parent / (Path(tmp).name + "-previous")
                    target.rename(previous)
                    try:
                        if any(item.name != DECLINED for item in previous.iterdir()):
                            raise UpgradeError("Legacy import destination changed.")
                        stage.rename(target)
                    except BaseException:
                        previous.rename(target)
                        raise
                    return
                else:
                    for item in stage.iterdir():
                        if item.name != ".data-migrated" and not os.path.lexists(target / item.name):
                            item.rename(target / item.name)
                    (target / ".data-migrated").touch()
                    return
            stage.rename(target)


def _raise(error):
    raise error


def _marked(folder, name):
    marker = folder / name
    if not os.path.lexists(marker):
        return False
    _check(marker)
    if name == IMPORTED:
        _check(folder / "loomis.db")
    return True


def stable_root(parent, ask):
    """Only use known sibling directories. A completed directory rename is the commit point."""
    stable, beta, alternate = parent / "Loomis", parent / "Loomis-Beta", parent / ALTERNATE
    parent.mkdir(parents=True, exist_ok=True)
    with _lock(parent / ".loomis-1.2-import.lock"):
        for folder in (stable, alternate):
            if os.path.lexists(folder):
                _check(folder, True)
        if _marked(alternate, IMPORTED):
            return alternate
        if _marked(stable, IMPORTED) or _marked(stable, DECLINED):
            return stable
        if not os.path.lexists(beta):
            return stable
        _check(beta, True)
        if not os.path.lexists(beta / "loomis.db"):
            if os.path.lexists(beta / "game-dev"):
                raise UpgradeError("Beta database missing.")
            return stable
        target = alternate if stable.exists() else stable
        decision = ask(stable.exists(), target)
        if decision is None:
            raise SystemExit(0)
        if decision is False:
            stable.mkdir(exist_ok=True)
            (stable / DECLINED).touch(exist_ok=False)
            return stable
        if decision is not True or os.path.lexists(target):
            raise UpgradeError("Import destination is occupied.")
        with _lock(beta / ".desktop-server.lock"), TemporaryDirectory(
                dir=parent, prefix=".loomis-import-") as tmp:
            stage = Path(tmp) / "profile"
            stage.mkdir()
            _copy(beta, stage, target)
            (stage / ".data-migrated").touch()
            (stage / IMPORTED).touch()
            if os.path.lexists(target):
                raise UpgradeError("Import destination changed.")
            stage.rename(target)
        return target


def choose_windows_profile(parent, child):
    import ctypes

    def ask(occupied, target):
        if child:
            raise UpgradeError("Open the desktop to select your profile.")
        message = ("Найдена библиотека Loomis Beta. Закройте Beta и редакторы перед копированием.\n\n"
                   f"Да — скопировать профиль в {target}.\n"
                   + ("Нет — открыть существующий стабильный профиль." if occupied else
                      "Нет — продолжить без импорта Beta.")
                   + "\nОтмена — выйти и выбрать позже.\n\n"
                   "Исходный профиль останется на месте. Внешние рабочие папки останутся общими. "
                   "Выбор сохранится.")
        return {6: True, 7: False}.get(ctypes.windll.user32.MessageBoxW(None, message, "Loomis", 0x123))

    try:
        return stable_root(parent, ask)
    except (OSError, sqlite3.Error, UpgradeError, ValueError, TypeError) as exc:
        if not child:
            ctypes.windll.user32.MessageBoxW(None,
                "Не удалось открыть или перенести профиль. Закройте другие копии Loomis, проверьте "
                "доступ к папкам, свободное место и резервную копию. Библиотеки не объединялись.\n"
                + type(exc).__name__, "Loomis", 0x10)
        raise SystemExit(74) from None

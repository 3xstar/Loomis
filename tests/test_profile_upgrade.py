import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from backend import profile_upgrade as up


@pytest.fixture
def beta(tmp_path):
    root = tmp_path / "Loomis-Beta"
    folder = root / "game-dev/accounts/account-7/workspaces/Космос"
    index = root / "game-dev/accounts/account-7/games/my-game"
    index.mkdir(parents=True)
    folder.mkdir(parents=True)
    (folder / ".loomis-owner").write_text("a" * 32)
    (folder / "loomis-game.json").write_text("{}")
    (index / "loomis-location.json").write_text(json.dumps({"folder": str(folder), "proof": "a" * 32}))
    (root / "workspaces/a").mkdir(parents=True)
    (root / "workspaces/a/Game.cs").write_bytes(b"untouched")
    for name in (".secret_key", "desktop_session.json", ".github-token-key", "desktop_preferences.json"):
        (root / name).write_bytes(b"test")
    with closing(sqlite3.connect(root / "loomis.db")) as db, db:
        db.executescript("create table users(default_projects_dir text);"
                         "create table projects(workspace_path text);"
                         "create table project_setups(workspace text);")
        db.execute("insert into users values (?)", (str(root / "workspaces"),))
        db.execute("insert into project_setups values (?)", (str(root / "workspaces/b"),))
        for path in [root / "workspaces/a", tmp_path / "Loomis-Beta-old/external"]:
            db.execute("insert into projects values (?)", (str(path),))
    return root


@pytest.mark.parametrize("occupied", [False, True])
def test_import_keeps_both_originals_and_rebinds_local_paths(beta, occupied):
    parent = beta.parent
    stable = parent / "Loomis"
    if occupied:
        stable.mkdir()
        (stable / "loomis.db").write_bytes(b"original")
    expected = parent / up.ALTERNATE if occupied else stable
    original = {p: p.read_bytes() for p in beta.rglob("*") if p.is_file()}
    target = up.stable_root(parent, lambda exists, dest: exists == occupied and dest == expected)
    assert target == expected
    assert up.stable_root(parent, lambda *_: pytest.fail("unwanted second import")) == target
    assert all(p.read_bytes() == data for p, data in original.items())
    if occupied:
        assert (stable / "loomis.db").read_bytes() == b"original"
    for name in (".secret_key", "desktop_session.json", ".github-token-key", "desktop_preferences.json"):
        assert (target / name).read_bytes() == b"test"
    assert (target / "workspaces/a/Game.cs").read_bytes() == b"untouched"
    with closing(sqlite3.connect(target / "loomis.db")) as db:
        assert db.execute("select * from users").fetchone()[0] == str(target / "workspaces")
        assert db.execute("select * from project_setups").fetchone()[0] == str(target / "workspaces/b")
        assert db.execute("select * from projects order by rowid").fetchall() == [
            (str(target / "workspaces/a"),), (str(parent / "Loomis-Beta-old/external"),)]
    loc = json.loads(next(target.rglob("loomis-location.json")).read_bytes())
    folder = Path(loc["folder"])
    assert folder.is_relative_to(target) and (folder / ".loomis-owner").read_text() == loc["proof"]


def test_cancel_decline_and_reconsider(beta):
    parent = beta.parent
    with pytest.raises(SystemExit):
        up.stable_root(parent, lambda *_: None)
    assert not (parent / "Loomis").exists()
    stable = up.stable_root(parent, lambda *_: False)
    assert not (stable / "loomis.db").exists()
    assert up.stable_root(parent, lambda *_: pytest.fail("declined")) == stable
    (stable / up.DECLINED).unlink()
    assert up.stable_root(parent, lambda *_: True) == parent / up.ALTERNATE


def test_busy_and_failed_import_are_retryable(beta, monkeypatch):
    parent = beta.parent
    with up._lock(beta / ".desktop-server.lock"), pytest.raises(OSError):
        up.stable_root(parent, lambda *_: True)
    def full(*_):
        raise OSError("disk full")
    with monkeypatch.context() as patch:
        patch.setattr(up, "_database", full)
        with pytest.raises(OSError, match="disk full"):
            up.stable_root(parent, lambda *_: True)
    assert not (parent / "Loomis").exists() and not list(parent.glob(".loomis-import-*"))
    assert up.stable_root(parent, lambda *_: True) == parent / "Loomis"


def test_invalid_database_no_blank_fallback(beta):
    (beta / "loomis.db").write_bytes(b"invalid")
    with pytest.raises(sqlite3.DatabaseError):
        up.stable_root(beta.parent, lambda *_: True)
    assert not (beta.parent / "Loomis").exists()


def test_link_and_unrelated_destination_rejected(beta):
    link = beta / "link"
    link.hardlink_to(beta / ".secret_key")
    with pytest.raises(up.UpgradeError):
        up.stable_root(beta.parent, lambda *_: True)
    link.unlink()
    for path in ("Loomis", up.ALTERNATE):
        (beta.parent / path).mkdir()
    with pytest.raises(up.UpgradeError):
        up.stable_root(beta.parent, lambda *_: True)
    assert not list((beta.parent / up.ALTERNATE).iterdir())


def test_wal_and_external_game(beta):
    idx = next(beta.rglob("loomis-location.json"))
    external = str(beta.parent / "outside")
    idx.write_text(json.dumps({"folder": external}))
    with closing(sqlite3.connect(beta / "loomis.db")) as source:
        source.execute("pragma journal_mode=wal")
        source.execute("insert into users values ('added')")
        source.commit()
        target = up.stable_root(beta.parent, lambda *_: True)
    assert json.loads(next(target.rglob("loomis-location.json")).read_bytes())["folder"] == external
    with closing(sqlite3.connect(target / "loomis.db")) as db:
        assert db.execute("select count(*) from users").fetchone()[0] == 2


def test_legacy_import_preserves_original_and_skips_installation_binaries(beta):
    legacy = beta.parent / "legacy"
    legacy.mkdir()
    session = legacy / "desktop_session.json"
    session.write_bytes(b"synthetic-session")
    (beta / "Loomis.exe").write_bytes(b"executable")
    with closing(sqlite3.connect(beta / "loomis.db")) as db, db:
        db.execute("insert into projects values ('workspaces/a')")
    originals = {p: p.read_bytes() for p in beta.rglob("*") if p.is_file()}
    target = beta.parent / "Loomis"
    up.import_legacy_profile(beta, legacy, target)
    assert (target / "workspaces/a/Game.cs").read_bytes() == b"untouched"
    assert not (target / "Loomis.exe").exists()
    assert (target / "desktop_session.json").read_bytes() == session.read_bytes()
    assert all(p.read_bytes() == data for p, data in originals.items())
    with closing(sqlite3.connect(target / "loomis.db")) as db:
        assert db.execute("select count(*) from projects where workspace_path=?",
                          (str(target / "workspaces/a"),)).fetchone() == (2,)
    (target / "workspaces/a/Game.cs").write_bytes(b"user edit")
    up.import_legacy_profile(beta, legacy, target)
    assert (target / "workspaces/a/Game.cs").read_bytes() == b"user edit"


def test_legacy_import_will_not_mix_unrelated_workspaces(beta):
    target = beta.parent / "Loomis"
    target.mkdir()
    (target / "notes").write_bytes(b"personal")
    with pytest.raises(up.UpgradeError):
        up.import_legacy_profile(beta, beta.parent / "legacy", target)
    assert (target / "notes").read_bytes() == b"personal"
    assert not (target / "loomis.db").exists()


def test_stable_entrypoint_and_child_use_same_database(beta, monkeypatch):
    import ctypes
    import runpy
    import sys
    from types import SimpleNamespace
    from unittest.mock import Mock
    from backend import release, settings

    ask = Mock(return_value=6)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=SimpleNamespace(MessageBoxW=ask)), raising=False)
    monkeypatch.setattr(release, "PRERELEASE", "")
    monkeypatch.setattr(release, "PROFILE_FOLDER", "Loomis")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(beta.parent), raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(beta.parent))
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///wrong.db")
    (beta.parent / "Loomis").mkdir()
    expected = beta.parent / up.ALTERNATE
    for args in ([], ["--loomis-backend"]):
        monkeypatch.setattr(sys, "argv", ["Loomis.exe", *args])
        env = runpy.run_path(settings.__file__)
        assert env["DATA_ROOT"] == env["USER_DATA_ROOT"] == env["PROFILE_ROOT"] == expected
        assert env["settings"].database_url.endswith((expected / "loomis.db").as_posix())
    ask.assert_called_once()


def test_import_real_loomis_schema_with_unsubmitted_drafts(tmp_path, isolated_database):
    import asyncio
    from hashlib import sha256
    from uuid import uuid4
    from backend.database.db import async_session_factory, engine
    from backend.database.models import Project, ProjectComposerFile, ProjectSpecDraft, User, utc_now

    root = tmp_path / "Loomis-Beta"
    root.mkdir()
    contents = b"draft file"
    async def seed():
        async with async_session_factory() as session:
            session.add(User(id=92, default_projects_dir=str(root / "workspaces")))
            await session.flush()
            session.add(Project(id=41, owner_id=92, name="Orbit", workspace_path=str(root / "workspaces/orbit")))
            await session.flush()
            session.add(ProjectSpecDraft(project_id=41, version=9, content={"text":"demo", "note":"TODO", "edit":None}))
            session.add(ProjectComposerFile(project_id=41, request_id=str(uuid4()), name="orbit.txt",
                        size=len(contents), sha256=sha256(contents).hexdigest(), data=contents, expires_at=utc_now()))
            await session.commit()
        await engine.dispose()
    asyncio.run(seed())
    with closing(sqlite3.connect(engine.url.database)) as old, closing(sqlite3.connect(root / "loomis.db")) as new:
        old.backup(new)
    target = up.stable_root(tmp_path, lambda *_: True)
    with closing(sqlite3.connect(target / "loomis.db")) as db:
        assert db.execute("pragma integrity_check").fetchall() == [("ok",)]
        assert db.execute("pragma foreign_key_check").fetchall() == []
        assert db.execute("select data from project_composer_files").fetchone()[0] == contents
        assert json.loads(db.execute("select content from project_spec_drafts").fetchone()[0])["note"] == "TODO"
        assert db.execute("select workspace_path from projects").fetchone()[0] == str(target / "workspaces/orbit")

def test_internal_editor_and_git_paths_are_rebound_without_changing_external_tools(beta):
    git = str(beta / "tools/Git/bin/git.exe")
    editor = str(beta / "tools/godot.exe")
    external = str(beta.parent / "external/unity.exe")
    prefs = {"customToolPaths": {"git": git, "unity": external}, "theme": "dark"}
    (beta / "desktop_preferences.json").write_text(json.dumps(prefs))
    settings = beta / "game-dev/accounts/account-7/settings.json"
    settings.write_text(json.dumps({"godot_path": editor, "unity_path": external}))
    with closing(sqlite3.connect(beta / "loomis.db")) as db, db:
        db.execute("create table host_tool_paths(tool text primary key, path text)")
        db.execute("insert into host_tool_paths values ('git', ?)", (git,))
    target = up.stable_root(beta.parent, lambda *_: True)
    moved = str(target / "tools/Git/bin/git.exe")
    with closing(sqlite3.connect(target / "loomis.db")) as db:
        assert db.execute("select path from host_tool_paths").fetchone() == (moved,)
    assert json.loads((target / "desktop_preferences.json").read_bytes()) == {
        "customToolPaths": {"git": moved, "unity": external}, "theme": "dark"}
    assert json.loads((target / settings.relative_to(beta)).read_bytes()) == {
        "godot_path": str(target / "tools/godot.exe"), "unity_path": external}
    assert json.loads((beta / "desktop_preferences.json").read_bytes()) == prefs


def test_aborted_process_leaves_only_unpublished_stage_and_retry_works(beta):
    import subprocess
    import sys
    script = """
from backend import profile_upgrade as up
from pathlib import Path
import sys, os
def interrupt(*args):
    os._exit(39)
up._database = interrupt
up.stable_root(Path(sys.argv[1]), lambda *_: True)
"""
    assert subprocess.run([sys.executable, "-c", script, str(beta.parent)], timeout=20).returncode == 39
    [abandoned] = beta.parent.glob(".loomis-import-*")
    assert not (beta.parent / "Loomis").exists()
    assert (abandoned / "profile/workspaces/a/Game.cs").read_bytes() == b"untouched"
    assert not (abandoned / "profile" / up.IMPORTED).exists()
    target = up.stable_root(beta.parent, lambda *_: True)
    assert target == beta.parent / "Loomis" and abandoned.exists()
    target.rename(beta.parent / "archive")
    assert up.stable_root(beta.parent, lambda *_: False) == target
    assert not (target / "loomis.db").exists()
    assert (beta / "workspaces/a/Game.cs").read_bytes() == b"untouched"

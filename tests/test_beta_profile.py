"""Simulate path selection only. An actual Windows build still needs a clean-profile run."""
from pathlib import Path
import runpy
import sys

import pytest

from backend import release
from backend import settings as app_settings


def test_stable_installer_version_and_paths():
    root = Path(__file__).resolve().parents[1]
    iss = (root / "scripts/Loomis.iss").read_text(encoding="utf-8-sig")
    assert f'#define LoomisVersion "{release.VERSION}"' in iss
    assert f'#define LoomisChannel "{release.PRERELEASE}"' in iss
    assert "9C743281-8BB2-401D-B255-80ECB5303DF4" in iss
    assert "E7198D3A-0C98-47F3-9766-B78568F83EA1" not in iss
    assert "1.2.0" == release.RELEASE
    assert release.PROFILE_FOLDER == "Loomis"
    assert release.WINDOW_TITLE == "Loomis"
    assert r"DefaultDirName={localappdata}\Programs\Loomis" in iss.splitlines()
    assert "OutputBaseFilename=Loomis-Setup-v{#LoomisVersion}" in iss.splitlines()
    assert r"ExpandConstant('{localappdata}\Programs\Loomis Beta')" in iss


def test_packaged_windows_beta_ignores_existing_profiles(tmp_path, monkeypatch):
    monkeypatch.setattr(release, "PRERELEASE", "beta.2")
    monkeypatch.setattr(release, "PROFILE_FOLDER", "Loomis-Beta")
    legacy = tmp_path / ".loomis"
    stable = tmp_path / "Loomis"
    root = tmp_path / "extracted"
    original = {}
    for folder in (legacy, stable, root):
        folder.mkdir()
        for name in ("loomis.db", "desktop_session.json", "desktop_preferences.json", ".secret_key"):
            path = folder / name
            original[path] = (folder.name + name).encode()
            path.write_bytes(original[path])
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("LOOMIS_DATA_DIR", str(stable))
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///" + (stable / "loomis.db").as_posix())
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(root), raising=False)
    monkeypatch.setattr(sys, "executable", str(root / "Loomis.exe"))
    monkeypatch.setattr(sys, "platform", "win32")
    state = runpy.run_path(app_settings.__file__)
    beta = tmp_path / "Loomis-Beta"
    assert state["DATA_ROOT"] == state["PROFILE_ROOT"] == beta
    assert state["settings"].database_url == "sqlite+aiosqlite:///" + (beta / "loomis.db").as_posix()
    assert not list(beta.iterdir())
    assert all(path.read_bytes() == data for path, data in original.items())


def test_windows_report_cannot_pass_with_skipped_sdk(tmp_path):
    from scripts.verify_windows_beta import REQUIRED, check_results

    report = tmp_path / "checks.xml"
    cases = "".join(f'<testcase name="{name}"/>' for name in REQUIRED)
    report.write_text(f"<testsuite>{cases}</testsuite>")
    check_results(report, False)
    with pytest.raises(RuntimeError, match="localdb"):
        check_results(report, True)
    report.write_text("<testsuite>" + cases.replace("/>", "><skipped/></testcase>", 1) + "</testsuite>")
    with pytest.raises(RuntimeError, match="incomplete"):
        check_results(report, False)


def test_redirected_beta_directory_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(release, "PRERELEASE", "beta.2")
    monkeypatch.setattr(release, "PROFILE_FOLDER", "Loomis-Beta")
    stable = tmp_path / "Loomis"
    stable.mkdir()
    try:
        (tmp_path / "Loomis-Beta").symlink_to(stable, target_is_directory=True)
    except OSError:
        pytest.skip("This OS does not grant directory symlinks")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(RuntimeError, match="redirected"):
        runpy.run_path(app_settings.__file__)
    assert not list(stable.iterdir())


def test_windows_runtime_help_never_unblocks_files(tmp_path):
    from desktop.app import runtime_load_help
    dll = tmp_path / "pythonnet/runtime/Python.Runtime.dll"
    assert "нет Python.Runtime.dll" in runtime_load_help(tmp_path)
    dll.parent.mkdir(parents=True)
    dll.write_bytes(b"sample")
    assert "Разблокировать" not in runtime_load_help(tmp_path)
    mark = Path(str(dll) + ":Zone.Identifier")
    mark.write_bytes(b"[ZoneTransfer]\r\nZoneId=3\r\n")
    assert "SHA-256" in runtime_load_help(tmp_path)
    assert mark.read_bytes().endswith(b"ZoneId=3\r\n") and dll.read_bytes() == b"sample"


def test_specific_windows_runtime_failure_only(monkeypatch):
    import ctypes
    from unittest.mock import Mock
    from desktop.app import start_desktop
    api, windows = Mock(), Mock()
    monkeypatch.setattr(ctypes, "windll", windows, raising=False)
    api.start.side_effect = RuntimeError("Failed to resolve Python.Runtime.Loader.Initialize from file")
    with pytest.raises(SystemExit) as exc:
        start_desktop(api, True)
    assert exc.value.code == 1
    windows.user32.MessageBoxW.assert_called_once()
    with pytest.raises(RuntimeError):
        start_desktop(api, False)
    api.start.side_effect = RuntimeError("an unrelated failure")
    with pytest.raises(RuntimeError):
        start_desktop(api, True)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows profile lock")
def test_desktop_server_exclusively_owns_profile_until_shutdown(tmp_path):
    from backend.main import desktop_profile_lock

    with desktop_profile_lock(tmp_path), desktop_profile_lock(tmp_path / "other"):
        with pytest.raises(SystemExit) as error:
            with desktop_profile_lock(tmp_path):
                pytest.fail("duplicate server")
        assert error.value.code == 73
    with desktop_profile_lock(tmp_path):
        pass

"""Simulate path selection only. An actual Windows build still needs a clean-profile run."""
from pathlib import Path
import runpy
import sys

import pytest

from backend import release
from backend import settings as app_settings


def test_beta_installer_version_and_paths():
    root = Path(__file__).resolve().parents[1]
    iss = (root / "scripts/Loomis.iss").read_text(encoding="utf-8-sig")
    assert f'#define LoomisVersion "{release.VERSION}"' in iss
    assert f'#define LoomisChannel "{release.PRERELEASE}"' in iss
    assert "9C743281-8BB2-401D-B255-80ECB5303DF4" not in iss
    assert "1.2.0-beta.1" == release.RELEASE
    assert release.PROFILE_FOLDER == "Loomis-Beta"
    assert "Beta 1" in release.WINDOW_TITLE
    assert r"DefaultDirName={localappdata}\Programs\Loomis Beta" in iss


def test_packaged_windows_beta_ignores_existing_profiles(tmp_path, monkeypatch):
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

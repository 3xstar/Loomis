"""Regression coverage for Q1. Use real tsc where available; no network or model calls."""
import asyncio
import json
import shutil

import pytest

from worker import quality_gate as gate


def setup_project(root, *, valid, nested="frontend"):
    child = root / nested
    child.mkdir(parents=True)
    for project in (root, child):
        config = {"compilerOptions": {"strict": True}, "files": ["app.ts"]}
        (project / "tsconfig.json").write_text(json.dumps(config), encoding="utf-8")
        (project / "app.ts").write_text("const n: number = 1;", encoding="utf-8")
    if not valid:
        (child / "app.ts").write_text('const n: number = "bad";', encoding="utf-8")
    package = {"scripts": {"typecheck": "tsc --noEmit"}}
    (root / "package.json").write_text(json.dumps(package), encoding="utf-8")
    return child


def check(root, cmd, **kwargs):
    records = []
    _, error = asyncio.run(gate.verify_workspace(cmd, root, 90, results=records, **kwargs))
    return gate.matrix_status(records), records, error or ""


@pytest.mark.parametrize("cmd", ["tsc --noEmit", "npm run typecheck"])
@pytest.mark.parametrize("valid", [False, True])
def test_configured_check_is_not_inherited_by_other_projects(tmp_path, monkeypatch, valid, cmd):
    if not shutil.which("tsc") or (cmd.startswith("npm") and not shutil.which("npm")):
        pytest.skip("This integration check needs TypeScript on PATH (and npm for the alias)")
    monkeypatch.setenv("npm_config_offline", "true")
    monkeypatch.setenv("npm_config_cache", str(tmp_path / ".loomis" / "npm"))
    setup_project(tmp_path, valid=valid)
    status, records, error = check(tmp_path, cmd)
    assert status == ("passed" if valid else "failed"), (records, error)
    assert any(r["cwd"] == "frontend" and r["status"] == status for r in records)
    if not valid:
        assert "TS2322" in error and "frontend" in error
    else:
        assert not error


@pytest.mark.parametrize("nested", ["frontend", "packages/new app", "backend/services/foo"])
@pytest.mark.parametrize("cmd", ["tsc --noEmit", "npm run typecheck"])
def test_missing_or_unproven_file_is_never_passed(tmp_path, nested, cmd):
    child = setup_project(tmp_path, valid=True, nested=nested)
    (child / "unchecked.ts").write_text('const bad: number = "bad";', encoding="utf-8")
    # Emulate successful checks restricted to files: ["app.ts"] in both projects.
    async def runner(cwd, command):
        return "Exit code 0\n" + str(cwd / "app.ts") + "\n"

    status, records, error = check(tmp_path, cmd, configured_runner=runner)
    assert status == "not_run", (records, error)
    assert "unchecked.ts" in error and nested in error
    assert any(r["cwd"] == nested and r["status"] == "not_run" for r in records)


def test_missing_compiler_for_nested_project_is_explained(tmp_path):
    setup_project(tmp_path, valid=True)
    async def runner(cwd, command):
        if cwd != tmp_path:
            raise FileNotFoundError("tsc unavailable")
        return "Exit code 0\n" + str(cwd / "app.ts") + "\n"

    status, records, error = check(tmp_path, "tsc --noEmit", configured_runner=runner)
    assert status == "not_run", (records, error)
    assert "frontend" in error and "tsc unavailable" in error


def test_foreign_project_argument_does_not_cover_other_projects(tmp_path):
    setup_project(tmp_path, valid=True)
    async def runner(cwd, command):
        return "Exit code 0\n"

    status, records, error = check(tmp_path, "tsc --noEmit -p frontend", configured_runner=runner)
    assert status == "not_run", (records, error)
    assert "app.ts" in error

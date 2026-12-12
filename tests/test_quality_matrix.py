import asyncio
import json
import shutil
from unittest.mock import AsyncMock

import pytest

from worker import quality_gate as gate
from worker.adapters.api_adapter import check_scope, check_tree_id


def verify(workspace, command=None, **options):
    records = []
    _, error = asyncio.run(gate.verify_workspace(command, workspace, 30, results=records, **options))
    return records, error


def build_project(workspace):
    (workspace / "package.json").write_text(json.dumps({"scripts": {"build": "node build.cjs"}}))
    (workspace / "build.cjs").write_text("process.exit(1)")


def test_new_files_and_mixed_stack(tmp_path, monkeypatch):
    shell = AsyncMock(return_value=(0, "", ""))
    monkeypatch.setattr(gate, "run_shell", shell)
    assert verify(tmp_path) == ([], None)
    (tmp_path / "app.py").write_text("x = 1")
    (tmp_path / "app.js").write_text("let x = 1")
    records, error = verify(tmp_path)
    assert not error
    assert {r["scope"] for r in records} == {"python_syntax", "javascript_syntax"}
    assert len({r["tree_id"] for r in records}) == 1

    build_project(tmp_path)
    (tmp_path / "test_app.py").write_text("def test_app(): pass")
    records, error = verify(tmp_path, "npm test")
    assert not error
    assert [r["command"] for r in records] == ["npm test", "npm run build", gate.PYTEST]
    assert all(r["status"] == "passed" for r in records)
    assert shell.await_count == 5


def test_changed_source_and_dependencies_are_rechecked(tmp_path, monkeypatch):
    build_project(tmp_path)
    shell = AsyncMock(return_value=(0, "", ""))
    monkeypatch.setattr(gate, "run_shell", shell)
    first, _ = verify(tmp_path, "npm run build")
    assert len(first) == 1
    (tmp_path / "build.cjs").write_text("process.exit(2)")
    second, _ = verify(tmp_path)
    assert first[0]["tree_id"] != second[0]["tree_id"]
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "dep.js").write_text("invalid")
    shell.return_value = (1, "", "dependency failure")
    records, error = verify(tmp_path)
    assert "dependency failure" in error and records[0]["status"] == "failed"
    assert shell.await_count == 3


@pytest.mark.skipif(not shutil.which("npm") or not shutil.which("node"), reason="requires npm and node")
def test_broken_build_despite_valid_javascript(tmp_path, monkeypatch):
    build_project(tmp_path)
    monkeypatch.setenv("npm_config_offline", "true")
    monkeypatch.setenv("npm_config_cache", str(tmp_path / ".loomis" / "npm-cache"))
    records, error = verify(tmp_path)
    assert "Exit code 1" in error
    assert [(r["scope"], r["status"]) for r in records] == [("build", "failed")]


def test_unavailable_does_not_hide_pytest_failure(tmp_path, monkeypatch):
    build_project(tmp_path)
    (tmp_path / "app_test.py").touch()
    shell = AsyncMock(side_effect=[FileNotFoundError("npm"), (1, "", "assert False")])
    monkeypatch.setattr(gate, "run_shell", shell)
    records, error = verify(tmp_path)
    assert [r["status"] for r in records] == ["unavailable", "failed"]
    assert "npm" in error and "assert False" in error
    assert gate.command_status(1, "No module named pytest") == "unavailable"


def test_changes_during_build_invalidate_prior_results(tmp_path, monkeypatch):
    build_project(tmp_path)

    async def run(command, workspace, timeout):
        (workspace / "test_generated.py").write_text("def test_generated(): pass")
        return 0, "", ""

    shell = AsyncMock(side_effect=run)
    monkeypatch.setattr(gate, "run_shell", shell)
    records, error = verify(tmp_path)
    assert not error and shell.await_count == 3
    assert [r["scope"] for r in records] == ["build", "pytest"]
    assert {r["tree_id"] for r in records} == {asyncio.run(check_tree_id(tmp_path))}


def test_file_check_is_scoped_and_budget_exhaustion_is_not_success(tmp_path):
    assert check_scope(["node", "--check", "one.js"], None) == "file_syntax"
    (tmp_path / "one.js").touch()
    records = []
    _, error = asyncio.run(gate.verify_workspace(None, tmp_path, 0, results=records))
    assert error and records[0]["status"] == "not_run"

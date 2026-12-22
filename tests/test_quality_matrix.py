import asyncio
import json
import os
import shutil
from unittest.mock import AsyncMock, Mock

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


def test_independent_pytest_cannot_mask_broken_source(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "app.py").write_text("def broken(:")
    (tmp_path / "test_math.py").write_text("def test_math(): assert 2 + 2 == 4")
    records, error = verify(tmp_path)
    assert {r["scope"]: r["status"] for r in records} == {
        "pytest": "passed", "python_syntax": "failed",
    }
    assert "app.py" in error and gate.matrix_status(records) == "failed"


@pytest.mark.skipif(not shutil.which("npm") or not shutil.which("node"), reason="requires npm and node")
@pytest.mark.parametrize("directory", [".", "frontend"])
def test_required_npm_failure(tmp_path, monkeypatch, directory):
    monkeypatch.setenv("npm_config_offline", "true")
    monkeypatch.setenv("npm_config_cache", str(tmp_path / ".loomis" / "npm-cache"))
    app = tmp_path / directory
    app.mkdir(exist_ok=True)
    build_project(app)
    expected = {"npm run build": "failed"}
    if directory == ".":
        scripts = {"build": "node ok.js", "test": "node build.cjs"}
        (app / "ok.js").write_text("process.exit(0)")
        (app / "package.json").write_text(json.dumps({"scripts": scripts}))
        expected = {"npm run build": "passed", "npm test": "failed"}
    records, error = verify(tmp_path)
    assert {r["command"]: r["status"] for r in records} == expected
    assert error and gate.matrix_status(records) == "failed"


@pytest.mark.skipif(os.name != "nt" or not shutil.which("npm") or not shutil.which("node"),
                    reason="requires Windows npm and node")
def test_nested_npm_with_long_host_path(tmp_path, monkeypatch):
    # npm prepends node_modules/.bin for each ancestor before launching cmd.exe.
    monkeypatch.setenv("npm_config_offline", "true")
    monkeypatch.setenv("npm_config_cache", str(tmp_path / ".loomis" / "npm-cache"))
    app = tmp_path / "frontend"
    app.mkdir()
    build_project(app)
    path = os.environ["PATH"]
    for i in range(200):
        if len(path) >= 7950:
            break
        path += os.pathsep + str(tmp_path / f"missing-{i}")
    monkeypatch.setenv("PATH", path)
    records, error = verify(tmp_path)
    assert error and [row["status"] for row in records] == ["failed"]
    assert os.environ["PATH"] == path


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
    assert [r["command"] for r in records] == ["npm test", "npm run build", "node --check", "Python syntax", gate.PYTEST]
    assert all(r["status"] == "passed" for r in records)
    assert shell.await_count == 7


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


@pytest.mark.parametrize("separate", [False, True])
def test_mixed_apps_require_each_app_stack_check(tmp_path, monkeypatch, separate):
    backend = tmp_path / "backend" if separate else tmp_path
    frontend = tmp_path / "frontend" if separate else tmp_path
    backend.mkdir(exist_ok=True)
    frontend.mkdir(exist_ok=True)
    (backend / "app.py").write_text("value = 1")
    (frontend / "app.ts").write_text("const bad: string = 7;")
    shell = AsyncMock(return_value=(0, "", ""))
    monkeypatch.setattr(gate, "run_shell", shell)
    records, error = verify(tmp_path)
    assert gate.matrix_status(records) == "not_run"
    assert "TypeScript" in error and "app.ts" in error
    assert [(r["cwd"], r["scope"], r["status"]) for r in records] == [
        ("backend" if separate else ".", "python_syntax", "passed"),
        ("frontend" if separate else ".", "missing_check", "not_run"),
    ]
    shell.assert_awaited_once()
    assert shell.await_args.args[1] == backend

    runner = AsyncMock(return_value="Exit code 0\n")
    records, error = verify(tmp_path, "tsc --noEmit", configured_runner=runner)
    runner.assert_awaited_once_with(tmp_path, "tsc --noEmit")
    assert error is None and gate.matrix_status(records) == "passed"


@pytest.mark.skipif(not shutil.which("npm") or not shutil.which("node"), reason="requires npm and node")
@pytest.mark.parametrize("build", ["exit 0", "node --version", "node build.js"])
def test_placeholder_build_does_not_hide_javascript_syntax_error(tmp_path, monkeypatch, build):
    if build == "node build.js":
        (tmp_path / "build.js").write_text("console.log('Assets ready')")
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"build": build}}))
    (tmp_path / "app.js").write_text("const broken = ;")
    monkeypatch.setenv("npm_config_offline", "true")
    monkeypatch.setenv("npm_config_cache", str(tmp_path / ".loomis" / "npm-cache"))
    records, error = verify(tmp_path)
    assert error and "SyntaxError" in error
    assert [(r["scope"], r["status"]) for r in records] == [
        ("build", "passed"), ("javascript_syntax", "failed")
    ]


def test_transpilation_does_not_type_check_typescript(tmp_path, monkeypatch):
    (tmp_path / "package.json").write_text(json.dumps({
        "scripts": {"build": "esbuild app.ts --outfile=generated.js"},
    }))
    (tmp_path / "app.ts").write_text("const bad: string = 7;")
    monkeypatch.setattr(gate, "run_shell", AsyncMock(return_value=(0, "", "")))
    records, error = verify(tmp_path)
    assert gate.matrix_status(records) == "not_run"
    assert "app.ts" in error


def test_unavailable_does_not_hide_pytest_failure(tmp_path, monkeypatch):
    build_project(tmp_path)
    (tmp_path / "app_test.py").touch()
    shell = AsyncMock(side_effect=[FileNotFoundError("npm"), (0, "", ""), (1, "", "assert False")])
    monkeypatch.setattr(gate, "run_shell", shell)
    records, error = verify(tmp_path)
    assert [r["status"] for r in records] == ["unavailable", "passed", "failed"]
    assert gate.matrix_status(records) == "failed"
    assert "npm" in error and "assert False" in error
    assert gate.command_status(1, "No module named pytest") == "unavailable"


def test_changes_during_build_invalidate_prior_results(tmp_path, monkeypatch):
    build_project(tmp_path)

    async def run(command, workspace, timeout, **options):
        (workspace / "test_generated.py").write_text("def test_generated(): pass")
        return 0, "", ""

    shell = AsyncMock(side_effect=run)
    monkeypatch.setattr(gate, "run_shell", shell)
    records, error = verify(tmp_path)
    assert not error and shell.await_count == 4
    assert [r["scope"] for r in records] == ["build", "python_syntax", "pytest"]
    assert {r["tree_id"] for r in records} == {asyncio.run(check_tree_id(tmp_path))}


def test_file_check_is_scoped_and_budget_exhaustion_is_not_success(tmp_path):
    assert check_scope(["node", "--check", "one.js"], None) == "file_syntax"
    (tmp_path / "one.js").touch()
    records = []
    _, error = asyncio.run(gate.verify_workspace(None, tmp_path, 0, results=records))
    assert error and records[0]["status"] == "not_run"


@pytest.mark.parametrize("change_source", [False, True])
def test_declared_output_and_real_source(tmp_path, monkeypatch, change_source):
    (tmp_path / "package.json").write_text(json.dumps({
        "scripts": {"build": "tsc --noEmit && esbuild app.ts --outfile=generated.js"},
    }))
    source = tmp_path / "app.ts"
    source.write_text("const n = 1")
    before, _ = gate.workspace_snapshot(tmp_path)

    async def build(command, workspace, timeout):
        (workspace / "generated.js").write_text(f"// timestamp {shell.await_count}")
        if change_source:
            source.write_text("const n = 2")
        return 0, "", ""

    shell = AsyncMock(side_effect=build)
    monkeypatch.setattr(gate, "run_shell", shell)
    records, error = verify(tmp_path)
    assert not error and shell.await_count == 1 + change_source
    assert records[0]["tree_id"] == gate.workspace_snapshot(tmp_path)[0]
    assert (records[0]["tree_id"] != before) == change_source
    assert records[0]["attempt"] == shell.await_count


def test_unstable_source_keeps_invalidated_evidence(tmp_path, monkeypatch):
    build_project(tmp_path)

    async def build(command, workspace, timeout):
        if command == "npm run build":
            (workspace / "app.js").write_text(f"const n = {shell.await_count}")
        return 0, "", ""

    shell = AsyncMock(side_effect=build)
    monkeypatch.setattr(gate, "run_shell", shell)
    records, error = verify(tmp_path)
    assert error and shell.await_count == 3
    assert [r["scope"] for r in records] == ["build", "javascript_syntax"]
    assert gate.matrix_status(records) == "not_run"
    assert records[0]["attempt"] == 2 and records[0]["previous_status"] == "passed"
    assert records[0]["tree_id"] != gate.workspace_snapshot(tmp_path)[0]


def test_long_build_shares_step_budget(tmp_path, monkeypatch):
    build_project(tmp_path)
    (tmp_path / "app.py").touch()
    monkeypatch.setenv("LOOMIS_QUALITY_TIMEOUT_SECONDS", "100")
    clock = Mock()
    clock.monotonic.return_value = 10
    monkeypatch.setattr(gate, "time", clock)

    async def run(command, workspace, timeout):
        if command == "npm run build":
            assert timeout == 100
            clock.monotonic.return_value += 85
        else:
            assert timeout == 35
        return 0, "", ""

    monkeypatch.setattr(gate, "run_shell", run)
    records = []
    _, error = asyncio.run(gate.verify_workspace(None, tmp_path, 120, results=records))
    assert not error and gate.matrix_status(records) == "passed"


def test_workspace_order_and_configured_command(tmp_path, monkeypatch):
    for name in [".", "frontend", "backend", "packages/lib", "packages/examples",
                 "vendor/frontend", "examples/backend", "node_modules/foo", "dist", "unrelated"]:
        app = tmp_path / name
        app.mkdir(parents=True, exist_ok=True)
        build_project(app)
    (tmp_path / "package.json").write_text(json.dumps({
        "workspaces": {"packages": ["packages/*", "frontend"]},
        "scripts": {"build": "node build.cjs", "test": 'echo "Error: no test specified" && exit 1'},
    }))
    (tmp_path / "backend" / "test_math.py").touch()
    _, names = gate.workspace_snapshot(tmp_path)
    command = "npm run build"
    assert gate.quality_matrix(tmp_path, command, names) == gate.quality_matrix(tmp_path, command, names[::-1])
    shell = AsyncMock(return_value=(0, "", ""))
    monkeypatch.setattr(gate, "run_shell", shell)
    configured = AsyncMock(return_value="Exit code 0\n")
    records, error = verify(tmp_path, command, configured_runner=configured)
    assert not error
    configured.assert_awaited_once_with(tmp_path, command)
    assert [(r["cwd"], r["scope"]) for r in records] == [
        (".", "configured"), (".", "javascript_syntax"), ("backend", "build"), ("backend", "python_syntax"),
        ("backend", "pytest"), ("frontend", "build"), ("packages/lib", "build"),
    ]
    assert [call.args[1] for call in shell.await_args_list] == [tmp_path / r["cwd"] for r in records[1:]]


@pytest.mark.parametrize("task", [
    "jest --watch", "vitest --ui", "npm install", "unknown-tool", "react-scripts test",
])
def test_no_unattended_scripts(tmp_path, monkeypatch, task):
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": task}}))
    shell = AsyncMock()
    monkeypatch.setattr(gate, "run_shell", shell)
    records, error = verify(tmp_path)
    assert error and gate.matrix_status(records) == "unavailable"
    shell.assert_not_awaited()


@pytest.mark.parametrize("command", ["npm install", "npm run dev", "npm test -- --watch", "npm t"])
def test_configured_command_cannot_enable_watch_or_install(tmp_path, command):
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {"test": "jest --watch"}}))
    runner = AsyncMock(return_value="Exit code 0\n")
    records, error = verify(tmp_path, command, configured_runner=runner)
    assert error and gate.matrix_status(records) == "unavailable"
    runner.assert_not_awaited()


def test_npm_approval_and_configured_permissions(tmp_path, monkeypatch):
    shell = AsyncMock(return_value=(0, "", ""))
    monkeypatch.setattr(gate, "run_shell", shell)
    package = tmp_path / "package.json"
    package.write_text(json.dumps({"scripts": {"test": "custom-check"}}))
    with pytest.raises(PermissionError):
        verify(tmp_path, "npm test && another", restrict_command=True)
    shell.assert_not_awaited()
    approve = AsyncMock(return_value=True)
    records, error = verify(tmp_path, "npm test", restrict_command=True, approval=approve)
    assert not error and [r["scope"] for r in records] == ["configured"]
    approve.assert_awaited_once_with("npm test")
    shell.assert_awaited_once()
    package.write_text(json.dumps({"scripts": {"test": "exit 0"}}))
    assert verify(tmp_path) == ([], None)
    records, error = verify(tmp_path, "npm test")
    assert error and gate.matrix_status(records) != "passed"
    shell.assert_awaited_once()


def test_missing_pytest_and_ignored_sources(tmp_path, monkeypatch):
    (tmp_path / "test_math.py").touch()
    for name in ["venv", "examples", "build"]:
        (tmp_path / name).mkdir()
        (tmp_path / name / "test_bad.py").write_text("def broken(:")
    original = gate.run_shell

    async def run(command, workspace, timeout, **options):
        if command == gate.PYTEST:
            return 1, "", "No module named pytest"
        return await original(command, workspace, timeout, **options)

    monkeypatch.setattr(gate, "run_shell", run)
    records, error = verify(tmp_path)
    assert "No module named pytest" in error
    assert [r["status"] for r in records] == ["passed", "unavailable"]
    assert gate.matrix_status(records) == "unavailable"


def test_pytest_collects_only_own_tests(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "test_root.py").write_text("def test_root(): pass")
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend/test_api.py").write_text(
        "from pathlib import Path\ndef test_api(): assert Path.cwd().name == 'backend'"
    )
    (tmp_path / "examples").mkdir()
    (tmp_path / "examples/test_demo.py").write_text("raise AssertionError('example collected')")
    records, error = verify(tmp_path)
    assert not error
    assert [r["cwd"] for r in records if r["scope"] == "pytest"] == [".", "backend"]

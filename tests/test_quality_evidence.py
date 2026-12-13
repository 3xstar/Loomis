"""Coverage must be demonstrated by a compiler, not inferred from a green build."""
import asyncio
import json
import os
from pathlib import Path
import shutil

import pytest

from worker import quality_gate as gate


@pytest.fixture
def project(tmp_path, monkeypatch):
    for tool in ("node", "npm", "tsc"):
        if not shutil.which(tool):
            pytest.skip(f"Requires {tool} on PATH")
    monkeypatch.setenv("npm_config_offline", "true")
    monkeypatch.setenv("npm_config_cache", str(tmp_path / ".loomis" / "npm"))
    (tmp_path / "tsconfig.json").write_text(json.dumps({"files": ["app.ts"]}))
    (tmp_path / "app.ts").write_text("const ok: number = 1;")
    return tmp_path


def build(root, script):
    (root / "package.json").write_text(json.dumps({
        "scripts": {"build": script, "typecheck": "tsc --noEmit"},
    }))


def check(root, command=None, **options):
    records = []
    _, error = asyncio.run(gate.verify_workspace(command, root, 120, results=records, **options))
    return gate.matrix_status(records), records, error or ""


@pytest.mark.parametrize("valid", [False, True])
def test_excluded_jsx_is_not_checked_by_tsc(project, valid):
    build(project, "tsc --noEmit")
    (project / "app.jsx").write_text("const x=<h1>hi</h1>;" if valid else "const x=<h1>hi;")
    status, records, error = check(project)
    assert status == "not_run" and "app.jsx" in error, (records, error)
    assert records[0]["status"] == "passed"


@pytest.mark.parametrize("command", ["tsc --noEmit --pretty false", "tsc --pretty false -p . --noEmit"])
@pytest.mark.parametrize("configured", [False, True])
def test_other_ts_unchecked_regardless_of_harmless_options(project, command, configured):
    if not configured:
        build(project, command)
    (project / "other.ts").write_text("const bad: number = true;")
    status, records, error = check(project, command if configured else None)
    assert status == "not_run" and "other.ts" in error, (records, error)
    assert records[0]["status"] == "passed"


@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.parametrize("inherited", [False, True])
def test_no_check_requires_a_real_separate_typecheck(project, configured, inherited):
    opts = {"compilerOptions": {"noCheck": True}}
    if inherited:
        (project / "base.json").write_text(json.dumps(opts))
        opts = {"extends": "./base.json"}
    config = project / "tsconfig.json"
    config.write_text(json.dumps({"files": ["app.ts"], **opts}))
    before = config.read_bytes()
    (project / "app.ts").write_text('const n: number = "bad";')
    if not configured:
        build(project, "tsc --noEmit")
    status, records, error = check(project, "tsc --noEmit" if configured else None)
    assert records[0]["status"] == "passed", (records, error)
    assert status == "failed" and "TS2322" in error, (records, error)
    assert config.read_bytes() == before


def test_node_build_completed_but_jsx_coverage_unknown(project):
    if not shutil.which("esbuild"):
        pytest.skip("Needs esbuild")
    (project / "app.ts").unlink()
    (project / "tsconfig.json").unlink()
    build(project, "node build.js")
    (project / "app.jsx").write_text("const x=<h1>ok</h1>;")
    (project / "build.js").write_text(
        "require('child_process').execSync('esbuild app.jsx --outfile=dist/out.js')"
    )
    status, records, error = check(project)
    assert (project / "dist/out.js").is_file()
    assert records[0]["status"] == "passed"
    assert status == "not_run" and "npm run build" in error and "app.jsx" in error


def test_alias_stays_blocked(project):
    build(project, "npm run typecheck")
    (project / "app.js").write_text("const price = ;")
    status, records, error = check(project)
    assert status == "unavailable", (records, error)
    assert records[0]["status"] == "unavailable"


@pytest.mark.parametrize("valid", [False, True])
def test_included_jsx_respects_effective_config(project, valid):
    build(project, "tsc --noEmit --pretty false")
    (project / "tsconfig.json").write_text(json.dumps({
        "files": ["app.ts", "app.jsx"], "compilerOptions": {"allowJs": True, "jsx": "preserve"},
    }))
    (project / "app.jsx").write_text("const x=<h1>hi</h1>;" if valid else "const x=<h1>hi;")
    status, records, error = check(project)
    assert status == ("passed" if valid else "failed"), (records, error)


def test_nested_project_uses_its_own_typecheck(project):
    child = project / "packages" / "child"
    child.mkdir(parents=True)
    (child / "tsconfig.json").write_text(json.dumps({"compilerOptions": {"noCheck": True},
                                                   "files": ["child.ts"]}))
    (child / "child.ts").write_text("const n:number=false;")
    status, records, error = check(project, "tsc --noEmit -p . --pretty false")
    assert status == "failed" and "TS2322" in error and "packages/child" in error, (records, error)


def test_partial_or_truncated_list_does_not_pass(project):
    async def runner(cwd, command):
        if command == "tsc --noEmit":
            return "Exit code 0\n"
        return "Exit code 0\n[... output truncated ...]\n" + str(cwd / "other.ts")
    status, records, error = check(project, "tsc --noEmit", configured_runner=runner)
    assert status == "not_run" and "app.ts" in error


def test_local_only_typescript_for_npm_project(project, monkeypatch):
    if os.name == "nt":
        pytest.skip("POSIX fixture uses a local symlink to the installed compiler")
    build(project, "tsc --noEmit --pretty false")
    local = project / "node_modules" / ".bin"
    local.mkdir(parents=True)
    original = shutil.which("tsc")
    (local / "tsc").symlink_to(original)

    # Hosted runners can install node, npm and the global tsc in the same bin.
    # Hide the global compiler without removing the Node runtime or npm.
    runtime = project / ".loomis" / "node-runtime"
    runtime.mkdir(parents=True)
    for tool in ("node", "npm"):
        (runtime / tool).symlink_to(shutil.which(tool))
    remaining = [path for path in os.environ["PATH"].split(os.pathsep)
                 if not (Path(path) / "tsc").is_file()]
    monkeypatch.setenv("PATH", os.pathsep.join([str(runtime), *remaining]))
    assert not shutil.which("tsc")
    status, records, error = check(project)
    assert any(r["scope"] == "build" and r["status"] == "passed" for r in records), (records, error)
    assert status == "passed" and any(
        r["scope"] == "ts_project" and r["status"] == "passed" for r in records
    ), (records, error)


def test_unavailable_explicit_compiler_does_not_pass(project, monkeypatch):
    monkeypatch.setenv("PATH", str(project / "empty-path"))
    status, records, error = check(project, "tsc --noEmit")
    assert status == "unavailable" and "tsc" in error, (records, error)


@pytest.mark.parametrize("included", [False, True])
def test_pre_56_tsc_fallback_still_requires_membership(project, included):
    calls = []

    async def runner(cwd, command):
        calls.append(command)
        if "--noCheck" in command:
            return "Exit code 1\nerror TS5023: Unknown compiler option 'noCheck'."
        return "Exit code 0\n" + (str(cwd / "app.ts") if included else "")

    status, records, error = check(project, "tsc --noEmit", configured_runner=runner)
    assert status == ("passed" if included else "not_run"), (records, error)
    assert len(calls) == 3 and "--listFiles" in calls[-1] and "--noCheck" not in calls[-1]


def test_npm_compiler_uses_configured_runner(project, monkeypatch):
    (project / "package.json").write_text(json.dumps({"scripts": {"typecheck": "tsc --noEmit"}}))
    local = project / "node_modules" / ".bin"
    local.mkdir(parents=True)
    (local / ("tsc.cmd" if os.name == "nt" else "tsc")).touch()
    commands = []
    async def runner(cwd, command):
        commands.append(command)
        return "Exit code 0\n" + str(cwd / "app.ts")
    status, records, error = check(project, "npm run typecheck", configured_runner=runner)
    assert status == "passed" and len(commands) == 2, (records, error)
    assert "node_modules" in commands[1] and "--listFiles" in commands[1]


def test_matching_explicit_inventory_command_cannot_mask_exclusions(project):
    (project / "another.ts").write_text("const bad:number = false;")
    cmd = "tsc --noEmit --noCheck false --pretty false --listFiles -p tsconfig.json"
    status, records, error = check(project, cmd)
    assert status == "not_run" and "another.ts" in error, (records, error)

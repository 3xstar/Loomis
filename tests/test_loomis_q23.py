"""Q2/Q3 integration tests; need the named local tools on PATH. No network."""
import asyncio
import json
import shutil

import pytest

from worker import quality_gate as gate


def verify(tmp_path, monkeypatch, files, tools):
    if any(not shutil.which(tool) for tool in tools):
        pytest.skip("Required tools: " + ", ".join(tools))
    monkeypatch.setenv("npm_config_offline", "true")
    monkeypatch.setenv("npm_config_cache", str(tmp_path / ".loomis" / "npm"))
    for name, body in files.items():
        (tmp_path / name).write_text(body, encoding="utf-8")
    records = []
    _, error = asyncio.run(gate.verify_workspace(None, tmp_path, 90, results=records))
    return gate.matrix_status(records), records, error or ""


@pytest.mark.parametrize("valid", [False, True])
def test_typecheck_does_not_cover_js(tmp_path, monkeypatch, valid):
    files = {"app.ts": "const n = 1;",
             "tsconfig.json": json.dumps({"files": ["app.ts"]}),
             "package.json": json.dumps({"scripts": {"build": "tsc --noEmit"}}),
             "app.js": "const price = 3;" if valid else "const price = ;"}
    status, records, error = verify(tmp_path, monkeypatch, files, ["node", "npm", "tsc"])
    assert status == ("passed" if valid else "failed"), (records, error)
    assert any(r["scope"] == "javascript_syntax" and r["status"] == status for r in records)
    if not valid:
        assert "SyntaxError" in error


@pytest.mark.parametrize("build", [None, "node build.js"])
def test_assets_and_python_do_not_cover_jsx(tmp_path, monkeypatch, build):
    files = {"service.py": "x=1", "app.jsx": "const x=<h1>bad;"}
    if build:
        files["package.json"] = json.dumps({"scripts": {"build": build}})
        files["build.js"] = "console.log('Assets ready')"
    status, records, error = verify(tmp_path, monkeypatch, files, ["node", "npm"] if build else [])
    assert status == "not_run", (records, error)
    assert "app.jsx" in error


@pytest.mark.parametrize("valid", [False, True])
def test_real_jsx_compilation_keeps_its_status(tmp_path, monkeypatch, valid):
    files = {"service.py": "x=1",
             "app.jsx": "const x=<h1>ok</h1>;" if valid else "const x=<h1>bad;",
             "package.json": json.dumps({"scripts": {"build": "esbuild app.jsx --outfile=dist/out.js"}})}
    status, records, error = verify(tmp_path, monkeypatch, files, ["node", "npm", "esbuild"])
    assert status == ("passed" if valid else "failed"), (records, error)

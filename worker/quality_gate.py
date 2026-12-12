import asyncio
import hashlib
import json
import os
import re
import shlex
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from worker.adapters.cli_adapter import command_output_tail, run_shell
from worker.processes import ToolBlocked
from worker.sandbox import authorize_command


ARTIFACTS = {".git", ".loomis", "node_modules", ".venv", "__pycache__", "dist", "build", ".pytest_cache"}
QUALITY_TIMEOUT = 60
PYTHON_SYNTAX = """
import os
from pathlib import Path

for directory, dirs, files in os.walk("."):
    dirs[:] = sorted(name for name in dirs if name.casefold() not in {excluded})
    for name in sorted(files):
        path = Path(directory, name)
        if path.suffix == ".py" and not path.is_symlink():
            compile(path.read_bytes(), str(path), "exec")
"""
NODE_SYNTAX = r"""
const { readdirSync } = require('node:fs');
const { join } = require('node:path');
const { spawnSync } = require('node:child_process');
const excluded = new Set(EXCLUDED);

function check(directory) {
    for (const entry of readdirSync(directory, { withFileTypes: true })) {
        const path = join(directory, entry.name);
        if (entry.isDirectory() && !excluded.has(entry.name.toLowerCase())) {
            check(path);
        } else if (entry.isFile() && /\.(?:js|cjs|mjs)$/.test(entry.name)) {
            const result = spawnSync(process.execPath, ['--check', path], { stdio: 'inherit' });
            if (result.error) throw result.error;
            if (result.status !== 0) process.exit(result.status || 1);
        }
    }
}
check('.');
"""


PYTEST = "python -B -m pytest -q -p no:cacheprovider"


def _raise_scan_error(error):
    raise error


def workspace_snapshot(workspace: Path) -> tuple[str, list[str]]:
    """Identify source and configuration, including untracked files outside Git."""
    digest = hashlib.sha256()
    names = []
    for root, dirs, files in os.walk(workspace, onerror=_raise_scan_error):
        dirs[:] = sorted(name for name in dirs if name.casefold() not in ARTIFACTS)
        for name in sorted(files):
            path = Path(root, name)
            if path.is_symlink() or not path.is_file():
                continue
            names.append(name)
            digest.update(os.fsencode(path.relative_to(workspace).as_posix()) + b"\0")
            content = hashlib.sha256()
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    content.update(block)
            digest.update(content.digest())
    return digest.hexdigest(), names


def quality_matrix(workspace: Path, configured: str | None, names: list[str]):
    configured = (configured or "").strip()
    commands = [(configured, "configured")] if configured else []
    package = workspace / "package.json"
    build = False
    if package.is_file():
        try:
            manifest = json.loads(package.read_text(encoding="utf-8-sig"))
            scripts = manifest.get("scripts") if isinstance(manifest, dict) else None
            build = isinstance(scripts, dict) and bool(scripts.get("build"))
        except ValueError:
            # Let npm report malformed manifests instead of silently skipping the build.
            build = True
    if build:
        if configured != "npm run build":
            commands.append(("npm run build", "build"))
    elif any(name.endswith((".js", ".mjs", ".cjs")) for name in names):
        commands.append(("node --check", "javascript_syntax"))
    if any(name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py")) for name in names):
        if configured != PYTEST:
            commands.append((PYTEST, "pytest"))
    elif any(name.endswith(".py") for name in names):
        commands.append(("Python syntax", "python_syntax"))
    return commands


def matrix_status(results):
    statuses = {item["status"] for item in results}
    if "unavailable" in statuses:
        return "unavailable"
    if "failed" in statuses:
        return "failed"
    return "passed" if statuses == {"passed"} else "not_run"


def command_status(code: int, output: str) -> str:
    if code == 0:
        return "passed"
    if code in (127, 9009) or re.search(
        r"No module named ['\"]?pytest\b|is not recognized as an internal|не является внутренней",
        output, re.I,
    ):
        return "unavailable"
    return "failed"


async def _run_check(command, scope, workspace, timeout, configured_runner):
    if scope == "configured" and configured_runner:
        output = await asyncio.wait_for(configured_runner(workspace, command), timeout)
        status, _, detail = output.partition("\n")
        if not re.fullmatch(r"Exit code -?\d+", status):
            return 1, output, ""
        return int(status.removeprefix("Exit code ")), detail, ""
    if scope in {"python_syntax", "javascript_syntax"}:
        python = scope == "python_syntax"
        script = (PYTHON_SYNTAX.format(excluded=repr(sorted(ARTIFACTS))) if python else
                  NODE_SYNTAX.replace("EXCLUDED", json.dumps(sorted(ARTIFACTS))))
        with TemporaryDirectory() as directory:
            path = Path(directory) / ("check.py" if python else "check.cjs")
            path.write_text(script, encoding="utf-8")
            quoted = f'"{path}"' if os.name == "nt" else shlex.quote(str(path))
            return await run_shell(("python " if python else "node ") + quoted, workspace, timeout)
    return await run_shell(command, workspace, timeout)


async def verify_workspace(command: str | None, workspace: Path, timeout: float, *,
                           results=None, configured_runner=None, restrict_command=False, approval=None):
    """Run on the final sources. Arbitrary builds/tests have no reliable dependency key."""
    deadline = time.monotonic() + timeout
    if results is None:
        results = []
    if restrict_command and command and command.strip():
        await authorize_command(command.strip(), workspace, approval)
    for _ in range(2):
        results.clear()
        tree, names = await asyncio.to_thread(workspace_snapshot, workspace)
        matrix = quality_matrix(workspace, command, names)
        if not matrix:
            return None, None
        labels = "\n".join(label for label, _ in matrix)
        errors = []
        for label, scope in matrix:
            remaining = min(QUALITY_TIMEOUT, deadline - time.monotonic())
            record = dict(command=label, scope=scope, tree_id=tree, status="not_run")
            results.append(record)
            if remaining <= 0:
                errors.append(f"{label}: исчерпан бюджет времени.")
                continue
            try:
                code, out, err = await _run_check(label, scope, workspace, remaining, configured_runner)
                output = command_output_tail(f"stdout:\n{out}\nstderr:\n{err}")
                record["status"] = command_status(code, output)
                if code:
                    errors.append(f"{label}: Exit code {code}\n{output}".rstrip())
            except TimeoutError:
                record["status"] = "failed"
                errors.append(f"{label}: проверка проекта превысила дедлайн.")
            except (OSError, ToolBlocked) as exc:
                record["status"] = "unavailable"
                errors.append(f"{label}: {exc}")
        if tree == (await asyncio.to_thread(workspace_snapshot, workspace))[0]:
            return labels, "\n".join(errors) or None
        # A generator changed inputs. Discard all prior evidence and rediscover once.
    results.clear()
    return labels, "Дерево проекта меняется во время проверки."

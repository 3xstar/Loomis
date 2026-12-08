import asyncio
import json
import os
import shlex
from pathlib import Path
from tempfile import TemporaryDirectory

from worker.adapters.cli_adapter import command_output_tail, run_shell
from worker.sandbox import Approval, authorize_command


ARTIFACTS = {".git", ".loomis", "node_modules", ".venv", "__pycache__", "dist", "build", ".pytest_cache"}
QUALITY_TIMEOUT = 60
PYTHON_SYNTAX = """
import os
import shlex
from pathlib import Path
from tempfile import TemporaryDirectory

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


def detect_quality_command(workspace: Path, *, pytest_only: bool = False) -> str | None:
    package = workspace / "package.json"
    if not pytest_only and package.is_file():
        try:
            manifest = json.loads(package.read_text(encoding="utf-8-sig"))
            scripts = manifest.get("scripts") if isinstance(manifest, dict) else None
            if isinstance(scripts, dict) and scripts.get("build"):
                return "npm run build"
        except (OSError, ValueError):
            pass
    has_python = has_node = False
    for _, dirs, files in os.walk(workspace):
        dirs[:] = [name for name in dirs if name.casefold() not in ARTIFACTS]
        if any(name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py")) for name in files):
            return "python -B -m pytest -q -p no:cacheprovider"
        has_python |= any(name.endswith(".py") for name in files)
        has_node |= any(name.endswith((".js", ".mjs", ".cjs")) for name in files)
    if pytest_only:
        return None
    if has_python:
        return "python -"
    return "node -" if has_node else None


async def verify_workspace(command: str | None, workspace: Path, timeout: float, *, detected: str | None = None):
    """Return the selected command and diagnostic for the workspace shared by both agent adapters."""
    configured = bool(command and command.strip())
    if configured:
        command = command.strip()
    else:
        command = detected if detected is not None else await asyncio.to_thread(detect_quality_command, workspace)
    if not command:
        return None, None
    label, script = command, ""
    if not configured and command == "python -":
        label = "Python syntax"
        script = PYTHON_SYNTAX.format(excluded=repr(sorted(ARTIFACTS)))
    elif not configured and command == "node -":
        label = "node --check"
        script = NODE_SYNTAX.replace("EXCLUDED", json.dumps(sorted(ARTIFACTS)))
    try:
        if script:
            with TemporaryDirectory() as directory:
                path = Path(directory) / ("check.py" if command == "python -" else "check.cjs")
                path.write_text(script, encoding="utf-8")
                quoted = f'"{path}"' if os.name == "nt" else shlex.quote(str(path))
                code, out, err = await run_shell(command[:-1] + quoted, workspace, min(timeout, QUALITY_TIMEOUT))
        else:
            code, out, err = await run_shell(command, workspace, min(timeout, QUALITY_TIMEOUT))
    except TimeoutError:
        return label, "Проверка проекта превысила дедлайн."
    except OSError as exc:
        return label, str(exc)
    if code:
        output = command_output_tail(f"stdout:\n{out}\nstderr:\n{err}")
        return label, f"Exit code {code}\n{output}".rstrip()
    return label, None


async def check_quality(command: str | None, workspace: Path, timeout: float, approval: Approval | None = None):
    if not command:
        return None
    try:
        await authorize_command(command, workspace, approval)
        code, out, err = await run_shell(command, workspace, timeout)
    except TimeoutError:
        return "Проверка проекта превысила дедлайн."
    if code:
        return command_output_tail((out + "\n" + err).strip()) or f"Проверка завершилась с кодом {code}."
    return None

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
IGNORED_DIRS = ARTIFACTS | {
    "venv", ".tox", ".nox", "site-packages", "vendor", "coverage", "out", ".next", ".nuxt",
    "example", "examples", "sample", "samples", "demo", "demos", "fixtures", "__fixtures__",
}
SOURCE_SUFFIXES = {
    ".ts", ".tsx", ".mts", ".cts", ".jsx", ".vue", ".svelte", ".rs", ".go", ".java", ".kt",
    ".cs", ".c", ".cpp", ".cc", ".h", ".swift", ".rb", ".php", ".dart", ".scala", ".lua",
    ".sh", ".ps1", ".sql", ".py", ".js", ".mjs", ".cjs",
}
PYTHON_SYNTAX = """
from pathlib import Path

for name in FILES:
    path = Path(name)
    compile(path.read_bytes(), name, "exec")
"""
NODE_SYNTAX = r"""
const { spawnSync } = require('node:child_process');
for (const path of FILES) {
    const result = spawnSync(process.execPath, ['--check', './' + path], { stdio: 'inherit' });
    if (result.error) throw result.error;
    if (result.status !== 0) process.exit(result.status || 1);
}
"""


PYTEST = "python -B -m pytest -q -p no:cacheprovider"


def _raise_scan_error(error):
    raise error


def _build_outputs(directory):
    """Only literal output files of known builders, relative to this package."""
    scripts = (_manifest(directory) or {}).get("scripts")
    build = scripts.get("build") if isinstance(scripts, dict) else None
    if not isinstance(build, str):
        return
    flags = {"esbuild": {"--outfile"}, "tsc": {"--outFile"}, "rollup": {"--file", "-o"}}
    for step in build.split("&&"):
        if re.search(r"[;&|$<>%`\\\r\n]", step):
            continue
        try:
            args = shlex.split(step)
        except ValueError:
            continue
        if not args or args[0] not in flags:
            continue
        for index, arg in enumerate(args):
            flag, sep, value = arg.partition("=")
            if flag not in flags[args[0]]:
                continue
            if not sep and index + 1 < len(args):
                value = args[index + 1]
            path = Path(value)
            if not path.anchor and ".." not in path.parts and path.suffix in {".js", ".mjs", ".cjs", ".css"}:
                yield directory / path


def workspace_snapshot(workspace: Path) -> tuple[str, list[str]]:
    """Identify source and configuration, including untracked files outside Git."""
    digest = hashlib.sha256()
    names = []
    outputs = set()
    manifest = _manifest(workspace) or {}
    for root, dirs, files in os.walk(workspace, onerror=_raise_scan_error):
        dirs[:] = sorted(name for name in dirs if name.casefold() not in ARTIFACTS)
        relative_root = Path(root).relative_to(workspace)
        if ("package.json" in files and not any(p.casefold() in IGNORED_DIRS for p in relative_root.parts)
                and relative_root in _applications(manifest, [relative_root / "package.json"])):
            outputs.update(_build_outputs(Path(root)))
        for name in sorted(files):
            path = Path(root, name)
            if path in outputs or path.is_symlink() or not path.is_file():
                continue
            relative = path.relative_to(workspace).as_posix()
            names.append(relative)
            digest.update(os.fsencode(relative) + b"\0")
            content = hashlib.sha256()
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    content.update(block)
            digest.update(content.digest())
    return digest.hexdigest(), names


def _manifest(directory):
    package = directory / "package.json"
    if not package.is_file() or package.is_symlink():
        return {}
    try:
        data = json.loads(package.read_text(encoding="utf-8-sig"))
    except ValueError:
        # Let npm report malformed manifests.
        return None
    return data if isinstance(data, dict) else {}


def _applications(manifest, paths):
    root = Path(".")
    patterns = manifest.get("workspaces", [])
    if isinstance(patterns, dict):
        patterns = patterns.get("packages", [])
    if not isinstance(patterns, list):
        patterns = []
    patterns = [p.strip().removeprefix("./").rstrip("/") for p in patterns if isinstance(p, str)]
    apps = {root}
    for path in paths:
        directory = path.parent
        if directory == root:
            continue
        if path.parts[0] in {"frontend", "backend"}:
            apps.add(Path(path.parts[0]))
        if path.name not in {"package.json", "pyproject.toml", "pytest.ini", "setup.py"}:
            continue
        declared = any(directory.match(pattern) and len(directory.parts) == len(Path(pattern).parts)
                       for pattern in patterns if pattern and pattern != ".")
        if declared or directory.name in {"frontend", "backend", "client", "server"} or (
            len(directory.parts) == 2 and directory.parts[0] in {"apps", "services"}
        ):
            apps.add(directory)
    return apps


def _placeholder(script):
    return re.fullmatch(
        r"""\s*(?:echo\s+["']?(?:Error: )?no tests? specified["']?(?:\s*&&\s*exit [01])?|exit 0|true)\s*""",
        script, re.I,
    )


def _unattended_unsafe(step):
    step = " ".join(step.replace('"', "").replace("'", "").split())
    return step in {"node", "vitest", "vite", "react-scripts test"} or re.search(
        r"(?i)(?:^|\s)(?:--?(?:watch[\w-]*|interactive|ui|w)|watch|dev|serve|start|"
        r"install|i|ci|add|npx|prompt)(?:\s|=|$)", step,
    )


def _npm_policy(directory, command):
    # A preceding build can rewrite the test script or its lifecycle hooks.
    if _unattended_unsafe(command):
        return "blocked"
    match = re.match(r"npm\s+(?:(?:run|run-script)\s+(\S+)|(test|t|tst)(?=\s|$))", command)
    if not match:
        return "run"
    name = match.group(1) or "test"
    scripts = (_manifest(directory) or {}).get("scripts")
    if not isinstance(scripts, dict):
        return "run"
    if name == "test" and _placeholder(str(scripts.get(name))):
        return "blocked"
    policy = "run"
    for key in ("pre" + name, name, "post" + name):
        task = scripts.get(key, "")
        if not task:
            continue
        if not isinstance(task, str):
            return "blocked"
        for step in task.split("&&"):
            if _unattended_unsafe(step):
                return "blocked"
            if re.search(r"[;&|`$<>%\r\n]", step) or not re.match(
                r"^\s*(?:node|tsc|vite build|next build|webpack|rollup|esbuild|react-scripts (?:build|test)|"
                r"jest|mocha|vitest run|ava|tap|exit \d+|true|false)(?:\s|$)", step
            ):
                policy = "approval"
    return policy


def quality_matrix(workspace: Path, configured: str | None, names: list[str]):
    paths = [path for path in map(Path, sorted(names))
             if not any(part.casefold() in IGNORED_DIRS for part in path.parts[:-1])]
    root = _manifest(workspace)
    apps = _applications(root or {}, paths)
    sources = {directory: [] for directory in apps}
    for path in paths:
        owner = next(parent for parent in path.parents if parent in apps)
        sources[owner].append(path.relative_to(owner).as_posix())

    commands = {}
    configured = (configured or "").strip()
    if configured:
        commands[Path("."), configured] = ("configured", [])
    for directory in sorted(apps):
        manifest = root if directory == Path(".") else _manifest(workspace / directory)
        scripts = manifest.get("scripts") if manifest is not None else {}
        scripts = scripts if isinstance(scripts, dict) else {}
        for name, command, scope in (("build", "npm run build", "build"), ("test", "npm test", "npm_test")):
            script = scripts.get(name)
            if not script and not (manifest is None and name == "build"):
                continue
            if name == "test" and _placeholder(str(script)):
                continue
            if name == "test" and configured == "npm run test" and directory == Path("."):
                continue
            commands.setdefault((directory, command), (scope, []))
        files = sources[directory]
        js = [f for f in files if f.endswith((".js", ".mjs", ".cjs"))]
        if js and manifest is not None and not scripts.get("build"):
            commands[directory, "node --check"] = ("javascript_syntax", js)
        python = [f for f in files if f.endswith(".py")]
        if python:
            commands[directory, "Python syntax"] = ("python_syntax", python)
        if any(Path(f).name.startswith("test_") or f.endswith("_test.py") for f in python):
            nested = sorted(p.relative_to(directory).as_posix() for p in apps if directory in p.parents)
            commands.setdefault((directory, PYTEST), ("pytest", nested))
    return [(directory, command, *check) for (directory, command), check in commands.items()]


def matrix_status(results):
    statuses = {item["status"] for item in results}
    if "failed" in statuses:
        return "failed"
    if "unavailable" in statuses:
        return "unavailable"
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


async def _run_check(command, scope, workspace, timeout, configured_runner, files):
    if scope == "configured" and configured_runner:
        output = await asyncio.wait_for(configured_runner(workspace, command), timeout)
        status, _, detail = output.partition("\n")
        if not re.fullmatch(r"Exit code -?\d+", status):
            return 1, output, ""
        return int(status.removeprefix("Exit code ")), detail, ""
    if scope in {"python_syntax", "javascript_syntax"}:
        python = scope == "python_syntax"
        script = (PYTHON_SYNTAX if python else NODE_SYNTAX).replace("FILES", json.dumps(files, ensure_ascii=False))
        with TemporaryDirectory() as directory:
            path = Path(directory) / ("check.py" if python else "check.cjs")
            path.write_text(script, encoding="utf-8")
            quoted = f'"{path}"' if os.name == "nt" else shlex.quote(str(path))
            return await run_shell(("python " if python else "node ") + quoted, workspace, timeout)
    if scope == "pytest":
        # Keep paths out of the shell and preserve the project's pytest options.
        ignored = set(files)
        for base, dirs, _ in os.walk(workspace, onerror=_raise_scan_error):
            for name in dirs.copy():
                path = Path(base, name)
                relative = path.relative_to(workspace).as_posix()
                if name in {".git", ".loomis", ".pytest_cache", "__pycache__"}:
                    # Already excluded by pytest's default discovery.
                    dirs.remove(name)
                    continue
                if name.casefold() in IGNORED_DIRS or relative in ignored or path.is_symlink():
                    ignored.add(relative)
                    dirs.remove(name)
        if ignored:
            options = shlex.join(f"--ignore={child}" for child in sorted(ignored))
            env = os.environ.copy()
            env["PYTEST_ADDOPTS"] = env.get("PYTEST_ADDOPTS", "") + " " + options
            return await run_shell(command, workspace, timeout, environment=env)
    return await run_shell(command, workspace, timeout)


async def verify_workspace(command: str | None, workspace: Path, timeout: float, *,
                           results=None, configured_runner=None, restrict_command=False, approval=None):
    """Run on the final sources. Arbitrary builds/tests have no reliable dependency key."""
    deadline = time.monotonic() + timeout
    if results is None:
        results = []
    if restrict_command and command and command.strip():
        await authorize_command(command.strip(), workspace, approval)
    try:
        limit = float(os.environ.get("LOOMIS_QUALITY_TIMEOUT_SECONDS", timeout))
    except ValueError:
        limit = timeout
    if not limit > 0:
        limit = timeout
    for attempt in (1, 2):
        tree, names = await asyncio.to_thread(workspace_snapshot, workspace)
        matrix = quality_matrix(workspace, command, names)
        if not matrix and attempt == 2:
            break
        results.clear()
        if not matrix:
            source = next((p for p in map(Path, names) if p.suffix.lower() in SOURCE_SUFFIXES
                           and not any(d.casefold() in IGNORED_DIRS for d in p.parts[:-1])), None)
            if source:
                return None, (f"Для {source} нет подходящей проверки. "
                              "Задайте команду проверки проекта и возобновите этап.")
            return None, None
        labels = []
        errors = []
        for directory, task, scope, files in matrix:
            label = task if directory == Path(".") else f"[{directory.as_posix()}] {task}"
            labels.append(label)
            record = dict(command=task, cwd=directory.as_posix(), scope=scope, tree_id=tree,
                          attempt=attempt, status="not_run")
            results.append(record)
            if time.monotonic() >= deadline:
                errors.append(f"{label}: исчерпан бюджет времени.")
                continue
            try:
                policy = _npm_policy(workspace / directory, task)
                if policy == "blocked" or (policy == "approval" and not (approval and await approval(label))):
                    record["status"] = "unavailable"
                    errors.append(f"{label}: автоматический запуск сценария запрещён или не согласован.")
                    continue
                remaining = min(deadline - time.monotonic(), limit)
                if remaining <= 0:
                    errors.append(f"{label}: исчерпан бюджет времени.")
                    continue
                code, out, err = await _run_check(task, scope, workspace / directory, remaining, configured_runner, files)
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
            return "\n".join(labels), "\n".join(errors) or None
        # A generator changed inputs. Discard all prior evidence and rediscover once.
    for record in results:
        record["previous_status"] = record["status"]
        record["status"] = "not_run"
    return "\n".join(labels), "Дерево проекта меняется во время проверки."

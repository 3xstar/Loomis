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
from worker import diagnostic_files, dotnet_check, sql_check
from worker.scratch import scratch_directory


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


def workspace_snapshot(workspace: Path, *, diagnostics=()) -> tuple[str, list[str]]:
    """Identify source and configuration, including untracked files outside Git."""
    digest = hashlib.sha256()
    names = []
    outputs = set()
    manifest = _manifest(workspace) or {}
    for root, dirs, files in os.walk(workspace, onerror=_raise_scan_error):
        dirs[:] = sorted(name for name in dirs if name.casefold() not in ARTIFACTS)
        # Running WPF during manual SQL review recreates the same outputs
        # excluded from the MSBuild copy. Other bin/obj folders remain inputs.
        if any(Path(name).suffix.casefold() == ".csproj" and not Path(root, name).is_symlink()
               for name in files):
            dirs[:] = [name for name in dirs if name.casefold() not in {"bin", "obj"}]
        relative_root = Path(root).relative_to(workspace)
        if diagnostics:
            relative = {name: (relative_root / name).as_posix() for name in files}
            excluded = diagnostic_files.untracked(workspace, relative.values(), diagnostics)
            if excluded:
                files = [name for name in files if relative[name] not in excluded]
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


def _placeholder_build(script):
    return all(_placeholder(step) or re.fullmatch(r"\s*echo(?:\s+[^;&|]*)?\s*", step, re.I)
               for step in script.split("&&"))


def _runs_tsc(script):
    return isinstance(script, str) and any(re.match(r"\s*tsc(?:\s|$)", step) for step in script.split("&&"))


def _typecheck_target(command, scripts):
    """Find a compiler target, not a proof of coverage. Never replay user arguments."""
    if not isinstance(command, str) or _unattended_unsafe(command):
        return None
    alias = re.fullmatch(r"npm\s+run(?:-script)?\s+([\w:-]+)(?:\s+--\s+(.+))?", command.strip())
    if alias:
        command = scripts.get(alias[1])
        if not isinstance(command, str):
            return None
        command += " " + (alias[2] or "")
    for step in command.split("&&"):
        if not re.match(r"\s*tsc(?:\s|$)", step) or _unattended_unsafe(step):
            continue
        try:
            args = shlex.split(step, posix=True)
        except ValueError:
            continue
        if any(arg in {"--watch", "--version", "-v", "--help", "--init"} for arg in args):
            continue
        target = Path(".")
        for i, arg in enumerate(args):
            opt, _, value = arg.partition("=")
            if opt in {"-p", "--project"}:
                if not value and i + 1 == len(args):
                    return None
                target = Path((value or args[i + 1]).replace("\\", "/"))
                if target.anchor or ".." in target.parts:
                    return None
        if target.suffix.lower() != ".json":
            target /= "tsconfig.json"
        # Only an unambiguous config basename may enter the fixed command below.
        if re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*\.json", target.name):
            return target
    return None


def _configured_covers(command, stack, root_scripts, *, project=None):
    if (stack == "TypeScript" and project is not None) or stack == ".jsx":
        # Explicit projects require file-level evidence, not the command's name.
        return False
    npm = re.fullmatch(r"npm\s+run(?:-script)?\s+([\w:-]+)(?:\s+.*)?", command)
    if npm:
        return stack == "TypeScript" and _runs_tsc(root_scripts.get(npm[1]))
    if not command or re.match(r"(?:python[\d.]*|py|pytest|node|npm)\b", command):
        return False
    if re.match(r"tsc\b", command):
        return stack == "TypeScript"
    # A custom command is explicitly supplied as the project-wide check.
    return True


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


def quality_matrix(workspace: Path, configured: str | None, names: list[str], *, autonomous_desktop=False):
    candidates = [Path(name) for name in sorted(names)]
    # Only lift the example-directory exclusion for an actual src/Demo project.
    demo = any(p.suffix.lower() == ".csproj" and p.parent.as_posix().casefold() == "src/demo"
               for p in candidates)

    def included(path):
        parents = path.parts[:-1]
        if demo and path.as_posix().casefold().startswith("src/demo/"):
            parents = parents[2:]
        return not any(part.casefold() in IGNORED_DIRS for part in parents)

    paths = [path for path in candidates if included(path)]
    cs_projects = dotnet_check.project_files(paths)
    cs_roots = {project.parent for project in cs_projects}
    sql_review = []
    root = _manifest(workspace)
    apps = _applications(root or {}, paths)
    sources = {directory: [] for directory in apps}
    for path in paths:
        owner = next(parent for parent in path.parents if parent in apps)
        sources[owner].append(path.relative_to(owner).as_posix())

    commands = {}
    configured = (configured or "").strip()
    root_scripts = (root or {}).get("scripts")
    root_scripts = root_scripts if isinstance(root_scripts, dict) else {}
    names_set = set(paths)
    configs = {p.parent: p for p in paths if p.name == "tsconfig.json"}
    targets = set()
    root_checks = (_typecheck_target(configured, root_scripts),
                   _typecheck_target(root_scripts.get("build"), {}))
    for target in root_checks:
        if target in names_set:
            configs[target.parent] = target
            targets.add(target.parent)
    if configured:
        commands[Path("."), configured] = ("configured", [])
    if not configured or autonomous_desktop:
        for project in cs_projects:
            target = project.as_posix()
            suffix = " --configuration Release" if autonomous_desktop else ""
            commands[Path("."), f'dotnet build "./{target}" --nologo{suffix}'] = ("dotnet_build", [target])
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
        js = [f for f in files if Path(f).suffix.lower() in {".js", ".mjs", ".cjs"}]
        build_script = str(scripts.get("build") or "")
        placeholder_build = _placeholder_build(build_script)
        # A Node script may only print a version or prepare assets. It does
        # not attest to syntax in the rest of the application. Plain script
        # entry points already get parsed by Node when npm runs them.
        node_build = re.match(r"^\s*node(?:\s|$)", build_script)
        if node_build:
            parsed = set()
            for phase in ("build", "test"):
                entry = re.fullmatch(r"\s*node\s+(?:\./)?([\w./-]+)\s*", str(scripts.get(phase, "")))
                if entry:
                    parsed.add(entry[1])
            js = [path for path in js if path not in parsed]
        if js and (not build_script or placeholder_build or node_build or _runs_tsc(build_script)):
            commands[directory, "node --check"] = ("javascript_syntax", js)
        python = [f for f in files if Path(f).suffix.lower() == ".py"]
        if python:
            commands[directory, "Python syntax"] = ("python_syntax", python)
        if any(Path(f).name.startswith("test_") or f.endswith("_test.py") for f in python):
            nested = sorted(p.relative_to(directory).as_posix() for p in apps if directory in p.parents)
            commands.setdefault((directory, PYTEST), ("pytest", nested))
        missing = {}
        local = _typecheck_target(build_script, {})
        if local is not None and directory / local in names_set:
            target = directory / local
            configs[target.parent] = target
            targets.add(target.parent)
        for f in files:
            suffix = Path(f).suffix.lower()
            if suffix not in SOURCE_SUFFIXES or suffix in {".js", ".mjs", ".cjs", ".py"}:
                continue
            if cs_projects and suffix == ".sql" and (autonomous_desktop or not configured or re.match(r"dotnet\s", configured, re.I)):
                sql_review.append((directory / f).as_posix())
                continue
            if suffix == ".cs" and (autonomous_desktop or not configured) and any(p in cs_roots for p in (directory / f).parents):
                continue
            project = None
            if suffix in {".ts", ".tsx", ".mts", ".cts", ".jsx"}:
                stack = ".jsx" if suffix == ".jsx" else "TypeScript"
                source = directory / f
                project = next((p for p in source.parents if p in configs), None)
                if stack == ".jsx" and any(
                    re.match(r"^\s*esbuild\s+(?:\./)?" + re.escape(f) + r"(?:\s|$)", step)
                    for script in (build_script, configured if directory == Path(".") else "")
                    for step in script.split("&&")
                ):
                    continue
                if project is not None and any(p in targets for p in source.parents):
                    # Ask the compiler to check types even when noCheck is inherited.
                    # Run once per project; a green build or an inventory alone is insufficient.
                    config = configs[project].name
                    task = f"tsc --noEmit --noCheck false --pretty false --listFiles -p {config}"
                    if (project, task) in commands and commands[project, task][0] == "configured":
                        # Use the configured invocation itself as the evidence source.
                        commands[project, task] = ("ts_project", [])
                    _, members = commands.setdefault((project, task), ("ts_project", []))
                    members.append(source.relative_to(project).as_posix())
                    continue
                if stack == "TypeScript" and project is None:
                    if targets:
                        missing.setdefault(stack, []).append(f)
                        continue
                    if _runs_tsc(build_script):
                        continue
            else:
                stack = suffix
                if (suffix in {".vue", ".svelte"} and build_script.strip()
                        and not placeholder_build and not node_build):
                    continue
            if not _configured_covers(configured, stack, root_scripts, project=project):
                missing.setdefault(stack, []).append(f)
        for stack, unchecked in missing.items():
            commands[directory, stack] = ("missing_check", unchecked)
    if sql_review:
        commands[Path("."), "SQL"] = ("sql_review", sorted(sql_review))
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
        r"No module named ['\"]?pytest\b|is not recognized as an internal|не является внутренней"
        r"|(?:^|\n)(?:[^\n]+: )?[\w./-]+: (?:command )?not found(?:\s|$)",
        output, re.I,
    ):
        return "unavailable"
    return "failed"


def missing_check_tool(command, output):
    """A failed build script or refused command is not proof of a missing CLI."""
    if re.search(r"No module named ['\"]?pytest\b", output, re.I):
        return "pytest"
    match = re.match(r"^(node|npm|python|tsc|dotnet|go|cmake|cargo|javac|java|gcc|docker|sqlcmd)\b", command, re.I)
    if match:
        name = match[1].lower()
        if re.search(r"(?:^|[\s:])['\"]?" + name + r"(?:\.exe|\.cmd)?['\"]?(?:\s+is not recognized"
                     r"|\s+не является внутренней|: (?:command )?not found)", output, re.I):
            return name
    return None


def _npm_bin(workspace, directory, results):
    """Reuse only an npm package whose tsc entry point actually ran successfully."""
    for row in reversed(results):
        base = Path(row["cwd"])
        if row["status"] != "passed" or not row["command"].startswith("npm "):
            continue
        if base != directory and base not in directory.parents:
            continue
        scripts = (_manifest(workspace / base) or {}).get("scripts", {})
        if not isinstance(scripts, dict) or not _typecheck_target(row["command"], scripts):
            continue
        local = (workspace / base / "node_modules" / ".bin").absolute()
        if (local / ("tsc.cmd" if os.name == "nt" else "tsc")).is_file():
            return local
    return None


async def _run_check(command, scope, workspace, timeout, configured_runner, files, npm_bin=None):
    if scope in {"configured", "ts_project"} and configured_runner:
        if npm_bin is not None and npm_bin.parent.parent == workspace.absolute():
            # Route through the configured runner even when npm has a local compiler.
            binary = r".\node_modules\.bin\tsc.cmd" if os.name == "nt" else "./node_modules/.bin/tsc"
            command = binary + command.removeprefix("tsc")
        output = await asyncio.wait_for(configured_runner(workspace, command), timeout)
        status, _, detail = output.partition("\n")
        if not re.fullmatch(r"Exit code -?\d+", status):
            return 1, output, ""
        return int(status.removeprefix("Exit code ")), detail, ""
    if scope == "ts_project" and npm_bin is not None:
        env = dict(os.environ, PATH=str(npm_bin) + os.pathsep + os.environ.get("PATH", ""))
        return await run_shell(command, workspace, timeout, environment=env)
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
                           results=None, configured_runner=None, restrict_command=False, approval=None,
                           project_review=None, autonomous_desktop=False, diagnostics=()):
    kwargs = dict(results=results, configured_runner=configured_runner, restrict_command=restrict_command,
                  diagnostics=diagnostics,
                  approval=approval, project_review=project_review)
    if autonomous_desktop:
        async with scratch_directory("loomis-release-") as staging:
            # Use the full TEMP path before checking the build tree for links.
            folder = Path(staging)
            release_root = folder.parent.resolve(strict=True) / folder.name
            return await _verify(command, workspace, timeout, staging=release_root, **kwargs)
    return await _verify(command, workspace, timeout, staging=None, **kwargs)


async def _verify(command, workspace, timeout, *, staging, results, configured_runner, diagnostics,
                  restrict_command, approval, project_review):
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
        tree, names = await asyncio.to_thread(workspace_snapshot, workspace, diagnostics=diagnostics)
        matrix = quality_matrix(workspace, command, names, autonomous_desktop=staging is not None)
        release = staging / str(attempt) if staging is not None else None
        if not matrix and attempt == 2:
            break
        results.clear()
        if not matrix:
            return None, None
        labels = []
        errors = []
        for directory, task, scope, files in matrix:
            label = task if directory == Path(".") else f"[{directory.as_posix()}] {task}"
            labels.append(label)
            record = dict(command=task, cwd=directory.as_posix(), scope=scope, tree_id=tree,
                          attempt=attempt, status="not_run")
            results.append(record)
            if scope in {"dotnet_build", "sql_review"}:
                record["files"] = files
                if errors:
                    labels[-1] = f"{label}: отложено до устранения ошибок"
                    continue
                if scope == "sql_review" and release is not None:
                    try:
                        evidence = await sql_check.verify(workspace, files, min(deadline - time.monotonic(), limit))
                    except ValueError as exc:
                        record["status"] = "failed"
                        errors.append(f"SQL: {exc}")
                    except (OSError, TimeoutError) as exc:
                        record["status"] = "unavailable"
                        errors.append(f"SQL: {exc or 'истекло время проверки LocalDB.'}")
                    else:
                        record.update(status="passed", **evidence)
                        labels[-1] = (f"SQL Server LocalDB · файлов {len(files)}, таблиц {record['tables']}, "
                                      f"строк {record['rows']}. Временная база удалена.")
                    continue
                if scope == "dotnet_build":
                    try:
                        binary = await dotnet_check.sdk()
                    except (OSError, ToolBlocked) as exc:
                        record.update(status="unavailable", missing_tool="dotnet")
                        errors.append(f"{label}: {exc}")
                        continue
                    prompt = ("Разрешить сборку копии проекта? MSBuild может выполнять код и загружать пакеты. "
                              "Продолжайте только для доверенного проекта.\n" + task)
                else:
                    prompt = ("Проверьте скрипты на отдельной тестовой базе. Автопроверка не запускает SQL. "
                              "Подтвердите только после успешной проверки.\n" + "\n".join(files))
                waiting = time.monotonic()
                approved = release is not None or (project_review and await project_review(scope, prompt))
                deadline += time.monotonic() - waiting
                if not approved:
                    reason = ("Сборка не разрешена" if scope == "dotnet_build" else "Ручная проверка SQL не подтверждена")
                    if scope == "dotnet_build":
                        errors.append(f"{label}: {reason}. Для проверки потребуется явное разрешение на сборку .NET.")
                    else:
                        errors.append(f"{label}: {reason}. Возобновите этап, когда будете готовы.")
                    continue
                # A decision is valid for this source snapshot only.
                if tree != (await asyncio.to_thread(workspace_snapshot, workspace, diagnostics=diagnostics))[0]:
                    return "\n".join(labels), "Файлы изменились во время подтверждения. Повторите проверку."
                if scope == "sql_review":
                    record.update(status="passed", evidence="user_confirmed")
                    labels[-1] = "SQL: проверку подтвердил пользователь. Автопроверка не запускала SQL."
                    continue
            if scope == "missing_check":
                record["files"] = files
                builds = [r["command"] for r in results if r["cwd"] == directory.as_posix()
                          and r["status"] == "passed" and r["scope"] in {"configured", "build"}]
                context = f"Команда {builds[-1]} прошла, но " if builds else ""
                errors.append(f"{label}: {context}нет подтверждения проверки: {', '.join(files)}. "
                              "Задайте команду проверки проекта и возобновите этап.")
                continue
            if time.monotonic() >= deadline:
                errors.append(f"{label}: исчерпан бюджет времени.")
                continue
            try:
                policy = "run" if scope == "dotnet_build" else _npm_policy(workspace / directory, task)
                if policy == "blocked" or (policy == "approval" and not (approval and await approval(label))):
                    record["status"] = "unavailable"
                    errors.append(f"{label}: автоматический запуск сценария запрещён или не согласован.")
                    continue
                remaining = min(deadline - time.monotonic(), limit)
                if remaining <= 0:
                    errors.append(f"{label}: исчерпан бюджет времени.")
                    continue
                npm_bin = _npm_bin(workspace, directory, results) if scope == "ts_project" else None
                end = min(deadline, time.monotonic() + remaining)
                if scope == "dotnet_build":
                    target = release / Path(files[0]).with_suffix("") if release is not None else None
                    code, out, err = await dotnet_check.build(
                        workspace, names, files[0], binary, remaining, **({"release": target} if target else {}))
                    if not code and target:
                        if not target.is_dir() or not any(target.glob("*.dll")):
                            record["status"] = "failed"
                            errors.append(f"{label}: сборка не создала DLL в каталоге Release.")
                            continue
                        record.update(evidence="dotnet_release")
                else:
                    code, out, err = await _run_check(task, scope, workspace / directory, remaining,
                                                      configured_runner, files, npm_bin)
                if scope == "ts_project":
                    # Older tsc cannot disable checking; that option was introduced in 5.6.
                    if code and re.search(r"TS5023:[^\n]*['\"](?:--)?noCheck['\"]", out + err, re.I):
                        remaining = end - time.monotonic()
                        if remaining <= 0:
                            errors.append(f"{label}: исчерпан бюджет времени.")
                            continue
                        fallback = task.replace(" --noCheck false", "", 1)
                        record["fallback_command"] = fallback
                        labels.append(f"{directory.as_posix()}: {fallback}")
                        code, out, err = await _run_check(fallback, scope, workspace / directory, remaining,
                                                          configured_runner, files, npm_bin)
                    if not code:
                        listed = {Path(line) for line in out.splitlines()}
                        missing = [f for f in files if (workspace / directory / f).absolute() not in listed
                                   and Path(f) not in listed]
                        if missing:
                            record["files"] = missing
                            errors.append(f"{label}: tsc не подтвердил проверку: {', '.join(missing)}.")
                        else:
                            record["status"] = "passed"
                        continue
                    # Keep diagnostics, not the compiler's large inventory of library paths.
                    out = "\n".join(line for line in out.splitlines()
                                    if "error TS" in line or not Path(line).is_absolute())[:3000]
                output = command_output_tail(f"stdout:\n{out}\nstderr:\n{err}")
                if code and scope == "dotnet_build" and (hint := dotnet_check.environment_error(out + "\n" + err)):
                    record["status"] = "unavailable"
                    errors.append(f"{label}: {hint}")
                    continue
                record["status"] = command_status(code, output)
                if record["status"] == "unavailable" and (tool := missing_check_tool(task, output)):
                    record["missing_tool"] = tool
                if scope == "ts_project" and record["status"] == "unavailable":
                    record["status"] = "not_run"
                if code:
                    errors.append(f"{label}: Exit code {code}\n{output}".rstrip())
            except TimeoutError:
                record["status"] = "failed"
                errors.append(f"{label}: проверка проекта превысила дедлайн.")
            except (OSError, ToolBlocked) as exc:
                record["status"] = "not_run" if scope == "ts_project" else "unavailable"
                errors.append(f"{label}: {exc}")
        if tree == (await asyncio.to_thread(workspace_snapshot, workspace, diagnostics=diagnostics))[0]:
            builds = [r for r in results if r.get("evidence") == "dotnet_release"]
            if release and builds and not errors and matrix_status(results) == "passed":
                try:
                    output = await asyncio.to_thread(dotnet_check.save_release, workspace, release)
                except OSError as exc:
                    builds[-1]["status"] = "unavailable"
                    errors.append(f"Не удалось сохранить Release: {exc}")
                else:
                    for build in builds:
                        build["release_dir"] = output
                    labels.append(f"Сборка Release · {output}")
            return "\n".join(labels), "\n".join(errors) or None
        # A generator changed inputs. Discard all prior evidence and rediscover once.
    for record in results:
        record["previous_status"] = record["status"]
        record["status"] = "not_run"
    return "\n".join(labels), "Дерево проекта меняется во время проверки."

import asyncio
import json
import os
import re
import subprocess
from pathlib import Path
from uuid import uuid4

from worker.command_policy import command_name
from worker.processes import run_process


DOCKER_NAMES = {"docker", "docker-compose"}
COMPOSE_FILES = ("compose.yaml", "compose.yml", "docker-compose.yml", "docker-compose.yaml")
COMPOSE_VALUE_OPTIONS = {
    "-f", "--file", "-p", "--project-name", "--project-directory", "--profile",
    "--env-file", "--parallel", "--progress", "--ansi",
}
TEMP_LABEL = "org.loomis.temporary-run"


def workspace_compose_file(directory):
    return next((directory / name for name in COMPOSE_FILES if (directory / name).is_file()), None)


def remove_workspace_containers(docker, directory, compose_file):
    def run(*args):
        result = subprocess.run(
            [str(docker), *args], cwd=directory, timeout=30, check=False,
            stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if result.returncode:
            raise OSError("Команда Docker завершилась с ошибкой.")
        return result.stdout

    if compose_file.resolve() != compose_file:
        raise ValueError("Файл Docker Compose находится вне папки проекта или является ссылкой.")
    config = json.loads(run("compose", "-f", compose_file.name, "config", "--format", "json"))
    project = config.get("name") if isinstance(config, dict) else None
    if not isinstance(project, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", project):
        raise ValueError("Не удалось определить имя окружения Docker Compose.")
    label = "com.docker.compose.project"
    ids = run("ps", "-aq", "--no-trunc", "--filter", f"label={label}").split()
    if not ids:
        return
    if any(not re.fullmatch(r"[a-f0-9]{64}", item) for item in ids):
        raise ValueError("Docker вернул некорректные идентификаторы контейнеров.")
    owned, inspected = [], set()
    for line in run("inspect", "--type", "container", "--format", "{{.Id}} {{json .Config.Labels}}", *ids).splitlines():
        container, _, payload = line.partition(" ")
        labels = json.loads(payload)
        if not isinstance(labels, dict):
            raise ValueError("Docker вернул некорректные метки контейнера.")
        inspected.add(container)
        workdir = labels.get(f"{label}.working_dir")
        files = labels.get(f"{label}.config_files")
        same_dir = (
            isinstance(workdir, str) and Path(workdir).is_absolute() and Path(workdir).resolve() == directory
        )
        if labels.get(label) != project and not same_dir:
            continue
        if not same_dir or not isinstance(files, str) or any(
            not Path(file).is_absolute() or Path(file).resolve() != compose_file
            for file in files.split(",")
        ):
            raise ValueError("Не удалось подтвердить принадлежность окружения Docker Compose проекту.")
        owned.append(container)
    if inspected != set(ids):
        raise ValueError("Список контейнеров Docker изменился во время проверки.")
    if owned:
        run("stop", *owned)
        run("rm", *owned)


def compose_invocation(args, directory, environment):
    options, files = [], []
    custom = bool(environment.get("COMPOSE_FILE") or environment.get("COMPOSE_PROJECT_NAME"))
    dotenv = directory / ".env"
    if dotenv.is_file():
        with dotenv.open(encoding="utf-8-sig", errors="replace") as stream:
            custom |= any(re.match(r"^\s*(?:export\s+)?COMPOSE_FILE\s*=", line) for line in stream)
    while args and args[0].startswith("-"):
        arg, *args = args
        key, equal, value = arg.partition("=")
        if key in COMPOSE_VALUE_OPTIONS:
            if not equal:
                if not args:
                    raise ValueError(f"Docker Compose option requires a value: {key}")
                value, *args = args
            if key in {"-f", "--file"}:
                if value == "-":
                    raise ValueError("Use a Compose file path so the worker can clean up after the command.")
                files.append((directory / value).resolve())
            elif key in {"-p", "--project-name", "--project-directory", "--env-file"}:
                custom = True
            options.extend((key, value))
        elif arg in {"--help", "-h", "--version", "--dry-run", "--compatibility"}:
            options.append(arg)
            custom |= arg == "--dry-run"
        else:
            raise ValueError(f"Unsupported Docker Compose option: {arg}")
    primary = workspace_compose_file(directory)
    default_files = (not files or (primary is not None and files == [primary.resolve()]))
    return options, args, not custom and primary is not None and default_files


async def run_docker_command(binary, args, *, directory, timeout, environment=None, merge=False, idle_tool=None,
                             output_head=0, stdin_file=None, stdout_file=None):
    prefix = [binary]
    direct = command_name(str(binary)) == "docker"
    if direct and args[:1] == ["container"]:
        prefix += ["container"]
        args = args[1:]
    compose = not direct or args[:1] == ["compose"]
    if compose and direct:
        prefix += ["compose"]
        args = args[1:]
    kwargs = dict(directory=directory, environment=environment, merge=merge, idle_tool=idle_tool,
                  output_head=output_head, stdin_file=stdin_file, stdout_file=stdout_file)
    cleanup = None
    token = uuid4().hex
    if compose:
        options, args, standard = compose_invocation(list(args), directory, environment or os.environ)
        prefix += options
        if args and args[0] in {"up", "create", "watch", "run"}:
            if not standard:
                prefix += ["--project-name", f"loomis-test-{token}"]
                cleanup = (*prefix, "down", "--remove-orphans")
            if args[0] == "run":
                if standard:
                    docker = binary if direct else "docker"
                    cleanup = (docker, "ps", "-aq", "--filter", f"label={TEMP_LABEL}={token}")
                args = ["run", "--rm", "--label", f"{TEMP_LABEL}={token}", *args[1:]]
    elif args[:1] == ["run"]:
        cleanup = (binary, "ps", "-aq", "--filter", f"label={TEMP_LABEL}={token}")
        args = ["run", "--rm", "--label", f"{TEMP_LABEL}={token}", *args[1:]]
    elif args[:1] in (["create"], ["start"]) or (args and args[0].startswith("-")
                                                and args[0] not in {"--help", "-h", "--version", "-v"}):
        raise PermissionError("Use docker run --rm or the project\'s Docker Compose for checks.")

    if cleanup and any(
        (arg.startswith("--rm=") and arg.lower() not in {"--rm=true", "--rm=1", "--rm=t"})
        or (arg.startswith(f"{TEMP_LABEL}=") and arg != f"{TEMP_LABEL}={token}")
        for arg in args[1:]
    ):
        raise PermissionError("Docker checks require automatic removal and a worker-owned cleanup label.")

    try:
        return await run_process((*prefix, *args), timeout=timeout, **kwargs)
    finally:
        if cleanup:
            task = asyncio.create_task(cleanup_docker(cleanup, directory, environment))
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                raise


async def cleanup_docker(command, directory: Path, environment):
    kwargs = dict(directory=directory, environment=environment, timeout=25)
    code, out, err = await run_process(command, **kwargs)
    if code:
        raise OSError(f"Docker cleanup failed: {err or out}")
    if command[1] == "ps":
        ids = [line for line in out.splitlines() if re.fullmatch(r"[a-f0-9]{12,64}", line)]
        for container_id in ids:
            code, out, err = await run_process((command[0], "rm", "-f", container_id), **kwargs)
            if code and "No such container" not in (err or out):
                raise OSError(f"Docker cleanup failed: {err or out}")

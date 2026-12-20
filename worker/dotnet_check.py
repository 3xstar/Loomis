"""Desktop final checks for C# projects. No database connection or SQL execution."""
import asyncio
import re
from pathlib import Path
from shutil import copyfile, copytree
from uuid import uuid4

from worker.processes import noninteractive_env, preflight_check_tool, run_process
from worker.scratch import scratch_directory
from worker.tools import resolve_tool_binary


def project_files(names):
    projects = sorted(path for path in map(Path, names) if path.suffix.lower() == ".csproj")
    roots = {project.parent for project in projects}

    def generated(path):
        return any(parent.name.casefold() in {"bin", "obj"} and parent.parent in roots
                   for parent in path.parents)

    return [project for project in projects if not generated(project)]


def _copy_sources(root, destination, names, projects):
    # MSBuild and NuGet may overwrite outputs. Keep those writes out of the
    # actual workspace, including pre-existing bin/obj and untracked files.
    roots = {project.parent for project in projects}
    for name in names:
        path = Path(name)
        if any(parent.name.casefold() in {"bin", "obj"} and parent.parent in roots for parent in path.parents):
            continue
        source = root / path
        if not source.is_file() or source.resolve() != source:
            raise OSError(f"Файл изменился или ведёт за пределы проекта: {name}")
        target = destination / path
        target.parent.mkdir(parents=True, exist_ok=True)
        copyfile(source, target)


async def build(workspace, names, project, binary, timeout, *, release=None):
    async with scratch_directory("loomis-build-") as directory:
        root = Path(directory)
        await asyncio.to_thread(_copy_sources, workspace.resolve(), root, names, project_files(names))
        args = (binary, "build", "./" + project, "--nologo")
        if release is not None:
            args += ("--configuration", "Release", "--output", str(release))
        return await run_process(
            args,
            directory=root, timeout=timeout, output_head=6000,
            environment=noninteractive_env() | {"DOTNET_CLI_TELEMETRY_OPTOUT": "1",
                                                "DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE": "1"},
        )


def save_release(root, staging):
    root = root.resolve()
    dest = root / ".loomis" / "builds" / uuid4().hex[:12]
    if dest.resolve() != dest:
        raise OSError("Путь .loomis/builds ведёт за пределы проекта.")
    for item in staging.rglob("*"):
        if item.resolve() != item:
            raise OSError("Ссылка в результатах сборки .NET.")
    copytree(staging, dest)
    return dest.relative_to(root).as_posix()


async def sdk():
    from backend.services.tool_paths import saved_tool_paths

    binary = await asyncio.to_thread(resolve_tool_binary, "dotnet", await saved_tool_paths(), update_path=False)
    if not binary:
        raise FileNotFoundError("Не найден .NET SDK. Установите SDK или укажите путь к dotnet.")
    await preflight_check_tool("dotnet", binary=binary, strict=True)
    return binary

def environment_error(output):
    """Stop code-repair attempts when an SDK or package source needs attention."""
    if re.search(r"\bNETSDK1045\b", output, re.I):
        return ("Установленный .NET SDK не поддерживает версию проекта (NETSDK1045). "
                "Проверьте dotnet --list-sdks и global.json. Выберите подходящий SDK и продолжите.")
    if re.search(r"\bNU1301\b", output, re.I):
        return ("NuGet не смог прочитать источник пакетов (NU1301). "
                "Проверьте адрес источника, сеть и права доступа, затем продолжите.")
    return None

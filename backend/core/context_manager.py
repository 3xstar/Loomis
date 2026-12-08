import ast
import asyncio
import io
import logging
import tokenize
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database.models import Project, SpecItem
from backend.services.project_workspace import validate_workspace
from worker.git_bridge import GitBridge, PROJECT_METADATA
from worker.sandbox import workspace_file


logger = logging.getLogger(__name__)
METADATA_FIELDS = dict(zip(PROJECT_METADATA, ("spec_content", "plan_content", "context_content")))


class HTMLInterfaces(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = {}
        self.classes = Counter()

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            if value and name == "id":
                self.ids[value] = None
            elif value and name == "class":
                self.classes.update(value.split())


def python_interfaces(source):
    def signatures(nodes, owner=""):
        for node in nodes:
            if isinstance(node, ast.ClassDef):
                yield from signatures(node.body, f"{owner}{node.name}.")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for decorator in node.decorator_list:
                    if (isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute)
                            and decorator.func.attr in {"get", "post", "put", "patch", "delete", "head",
                                                        "options", "route", "api_route", "websocket"}):
                        yield f"@{ast.unparse(decorator)}"
                prefix = "async " if isinstance(node, ast.AsyncFunctionDef) else ""
                returns = f" -> {ast.unparse(node.returns)}" if node.returns else ""
                yield f"{prefix}def {owner}{node.name}({ast.unparse(node.args)}){returns}"

    return signatures(ast.parse(source).body)


def workspace_interface_map(workspace, paths, target_path):
    budget = 6500
    lines = ["Карта интерфейсов проекта:"]
    candidates = [path for path in paths if Path(path).suffix.lower() in {".py", ".html"}
                  and not any(part.startswith(".") or part in {"node_modules", "__pycache__", "venv"}
                              for part in Path(path).parts)]
    for relative in sorted(candidates, key=lambda path: (path != target_path, path))[:200]:
        try:
            path = workspace_file(workspace, relative)
            if not path.is_file() or path.stat().st_nlink > 1 or path.stat().st_size > 256_000:
                continue
            data = path.read_bytes()
            if path.suffix.lower() == ".py":
                encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
                entries = python_interfaces(data.decode(encoding))
            else:
                parser = HTMLInterfaces()
                parser.feed(data.decode("utf-8-sig"))
                entries = [*(f"#{value}" for value in parser.ids),
                           *(f".{value}" for value, _ in parser.classes.most_common(24))]
            summary = ", ".join(" ".join(entry.split())[:240] for entry in entries)[:750]
        except (OSError, UnicodeError, LookupError, SyntaxError, ValueError, RecursionError):
            continue
        if summary:
            line = f"- {relative}: {summary}"
            if len(line) + 1 > budget:
                lines.append("Карта сокращена по лимиту размера.")
                break
            lines.append(line)
            budget -= len(line) + 1
    return "\n".join(lines) if len(lines) > 1 else ""


async def migrate_workspace_metadata(session: AsyncSession, project: Project) -> None:
    if not project.workspace_path:
        return
    workspace = Path(project.workspace_path).resolve()
    if not workspace.is_dir():
        return
    await validate_workspace(project, workspace, saved=True)

    pending = {name.casefold(): field for name, field in METADATA_FIELDS.items()
               if getattr(project, field) is None}

    def read_pending_sources():
        return {
            pending[path.name.casefold()]: path.read_bytes().decode("utf-8")
            for path in workspace.iterdir()
            if path.name.casefold() in pending and not path.is_symlink() and path.is_file()
        }

    for field, content in (await asyncio.to_thread(read_pending_sources)).items():
        setattr(project, field, content)
    await session.commit()
    await GitBridge(workspace, project.id).clean_project_metadata()


async def migrate_project_metadata(session: AsyncSession) -> None:
    projects = list(await session.scalars(select(Project).where(Project.deleted_at.is_(None))))
    for project in projects:
        try:
            await migrate_workspace_metadata(session, project)
        except (OSError, ValueError, RuntimeError, TimeoutError):
            logger.exception("Could not migrate workspace metadata for project %s", project.id)


async def spec_materials(session: AsyncSession, project: Project, *, include_main=False) -> str:
    items = await session.scalars(
        select(SpecItem)
        .where(SpecItem.project_id == project.id)
        .order_by(SpecItem.position, SpecItem.id)
    )
    sections = [f"# Техническое задание — {' '.join(project.name.split())}"]
    if project.description:
        sections.append(project.description.strip())
    for index, item in enumerate(items, start=1):
        title = " ".join(item.title.split())
        sections.append(f"## {index}. {title}\n\n{item.content.strip()}")
    main = (project.spec_content or "").strip()
    assembled = "\n\n".join(sections)
    if include_main and main and main != assembled:
        return f"{main}\n\n{assembled}\n"
    return assembled + "\n"


async def build_spec(session: AsyncSession, project: Project) -> None:
    main = (project.spec_content or "").strip()
    preserve_main = bool(main and not main.startswith("# Техническое задание — "))
    project.spec_content = await spec_materials(session, project, include_main=preserve_main)

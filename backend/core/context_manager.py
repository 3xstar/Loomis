import ast
import asyncio
import io
import logging
import re
import tokenize
from collections import Counter
from hashlib import sha256
from html.parser import HTMLParser
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.database.models import Project, SpecItem
from backend.services.project_workspace import validate_workspace
from worker.git_bridge import GitBridge, PROJECT_METADATA
from worker.sandbox import workspace_file

from .model_router import estimate_step_complexity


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


IMPORT_BLOCK = re.compile(r"(?ms)^<!-- loomis:materials ([a-f0-9]{64}) -->\n(.*?)\n<!-- /loomis:materials -->$")


def prompt_spec(text):
    return IMPORT_BLOCK.sub(r"\2", text or "")


def estimated_tokens(text):
    """Approximate text cost, including the higher byte density of Cyrillic."""
    return (len(text.encode("utf-8")) + 2) // 3


def history_budget(settings, prompt, *required, output_tokens=None):
    # No tokenizer or provider lookup. Reserve framing and response space first.
    window = settings.get("context_window") or settings.get("context_length") or settings.get("num_ctx") or 32768
    if not str(window).isdigit() or int(window) <= 0:
        window = 32768
    window = int(window)
    complexity = estimate_step_complexity("", prompt, ())
    cap = {"routine": 1536, "standard": 3072, "high": 6144, "review": 6144}[complexity]
    reserve = output_tokens or min(cap, max(512, window // 4))
    configured = settings.get("max_output_tokens") or settings.get("max_tokens")
    if not output_tokens and isinstance(configured, int) and configured > 0:
        reserve = configured
    available = window - reserve - 256 - sum(map(estimated_tokens, (prompt, *required)))
    if available < 0:
        raise ValueError(
            f"По приблизительной оценке обязательный контекст не помещается в окно {window} "
            f"токенов с резервом {reserve} на ответ. Увеличьте окно или разделите запрос."
        )
    return min(cap, available)


async def spec_materials(session: AsyncSession, project: Project, *, include_main=False) -> str:
    heading = f"# Техническое задание — {' '.join(project.name.split())}"
    sections = [heading]
    if project.description:
        sections.append(project.description.strip())
    # All items are requirements. Page by position and ID, never drop the tail.
    base = select(SpecItem).where(SpecItem.project_id == project.id)
    query = base
    index = 0
    while True:
        page = list(await session.scalars(query.order_by(SpecItem.position, SpecItem.id).limit(64)))
        for item in page:
            index += 1
            title = " ".join(item.title.split())
            sections.append(f"## {index}. {title}\n\n{item.content.strip()}")
        if len(page) < 64:
            break
        last = page[-1]
        query = base.where((SpecItem.position > last.position) |
                           ((SpecItem.position == last.position) & (SpecItem.id > last.id)))

    assembled = "\n\n".join(sections)
    main = (project.spec_content or "").strip() if include_main else ""
    if not include_main or (not index and not main):
        return assembled + "\n"

    # Tag only generated text. A manual edit and an import changing concurrently
    # cannot be merged safely from a hash alone.
    digest = sha256(assembled.encode()).hexdigest()
    block = f"<!-- loomis:materials {digest} -->\n{assembled}\n<!-- /loomis:materials -->"
    match = IMPORT_BLOCK.search(main)
    if match:
        if match[1] == digest:
            return main + "\n"
        if sha256(match[2].encode()).hexdigest() != match[1]:
            raise ValueError("ТЗ и импортированные материалы изменены одновременно. Сверьте правки перед сборкой.")
        return main[:match.start()] + block + main[match.end():] + "\n"
    # Upgrade exact legacy imports, retaining unrelated text on either side.
    if not index and not project.description:
        return (main or assembled) + "\n"
    parts = ("\n\n" + main + "\n\n").split("\n\n" + assembled + "\n\n", 1)
    if len(parts) == 2:
        before, after = parts
        while after.startswith(assembled + "\n\n"):
            after = after[len(assembled) + 2:]
        return "\n\n".join(filter(None, (before.strip(), block, after.strip()))) + "\n"
    return (main + "\n\n" if main else "") + block + "\n"


async def build_spec(session: AsyncSession, project: Project) -> None:
    project.spec_content = await spec_materials(session, project, include_main=True)

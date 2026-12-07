import re
from html import escape

from emoji import replace_emoji


INLINE = re.compile(
    r"`([^`\n]+)`|\[([^\]\n]+)\]\((https?://(?:[^\s<>()]|\([^\s<>()]*\))+)\)|"
    r"""(https?://[^\s<>"'`]+)|"""
    r"\*\*(.+?)\*\*|__(.+?)__|\*([^*\n]+)\*|(?<!\w)_([^_\n]+)_(?!\w)|~~(.+?)~~"
)
HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")
DIVIDER = re.compile(r":?-{3,}:?")
LIST_MARKER = re.compile(r"^(\s*)[-*+]\s+")
STEP_MARKER = re.compile(r"^(?:[-*+•]|\d+[.)])\s+")


def render_inline(line, *, links=True):
    pieces = []
    cursor = 0
    for match in INLINE.finditer(line):
        pieces.append(escape(line[cursor:match.start()]))
        code, label, url, bare_url, bold, strong, italic, emphasis, strike = match.groups()
        if code:
            pieces.append(f"<code>{escape(code)}</code>")
        elif label and links:
            pieces.append(f'<a href="{escape(url, quote=True)}">{render_inline(label, links=False)}</a>')
        elif bare_url and links:
            url = bare_url.rstrip(".,!?;:")
            while url.endswith(")") and url.count(")") > url.count("("):
                url = url[:-1]
            url = url.rstrip(".,!?;:")
            pieces.append(f'<a href="{escape(url, quote=True)}">{escape(url)}</a>')
            pieces.append(escape(bare_url[len(url):]))
        elif label or bare_url:
            pieces.append(escape(match[0]))
        else:
            tag = "b" if bold or strong else "s" if strike else "i"
            pieces.append(f"<{tag}>{render_inline(bold or strong or italic or emphasis or strike, links=links)}</{tag}>")
        cursor = match.end()
    pieces.append(escape(line[cursor:]))
    return "".join(pieces)


def table_cells(line):
    cells = re.split(r"(?<!\\)\|", line.strip())
    if len(cells) > 1 and not cells[0]:
        cells.pop(0)
    if len(cells) > 1 and not cells[-1]:
        cells.pop()
    return [cell.strip().replace(r"\|", "|") for cell in cells]


FENCE = re.compile(r"^\s*(`{3,}|~{3,})\s*([\w+#.-]*)\s*$")
DIAGRAM_HEADER = re.compile(
    r"^(?:flowchart|graph|sequenceDiagram|architecture-beta|erDiagram|stateDiagram(?:-v2)?|"
    r"classDiagram|mindmap|journey|gantt|pie|gitGraph|timeline|block-beta)\b"
)
DIAGRAM_LINK = re.compile(
    r"\s*\|\|--o\{|\s*[|o}{]+(?:--|\.\.)[|o}{]+|"
    r"\s*(?:<)?(?:--+>|==+>|-\.->|-->>|->>|--x|->|--\)|-\)|--+)\s*"
)
FLOW_LABEL = re.compile(r'^(\w+)\s*[\[({]+\s*"?(.+?)"?\s*[\])}]+$')


def mermaid_outline(source):
    aliases = {}
    statements = []
    for raw in source:
        line = raw.strip().rstrip(";")
        if not line or line.startswith("%%"):
            continue
        if DIAGRAM_HEADER.match(line):
            continue
        alias = re.fullmatch(r"(?:participant|actor)\s+(\S+)\s+as\s+(.+)", line)
        if alias:
            aliases[alias[1]] = alias[2]
            statements.append((alias[1], None))
            continue
        if re.match(r"^(?:direction|classDef|linkStyle|style|click)\s+", line):
            continue
        edge = DIAGRAM_LINK.split(line, maxsplit=1)
        for index, value in enumerate(edge):
            link_label = re.match(r"^\|[^|]+\|\s*", value) if index else None
            node_start = link_label.end() if link_label else 0
            label = FLOW_LABEL.fullmatch(value[node_start:].strip())
            if label:
                aliases[label[1]] = label[2]
                edge[index] = value[:node_start] + label[1]
        statements.append((edge[0].strip(), edge[1].strip() if len(edge) == 2 else None))

    def display(value):
        detail, separator, text = value.partition(": ")
        label = aliases.get(detail, detail)
        return label + separator + text

    for left, right in dict.fromkeys(statements):
        if right:
            label = re.match(r"^\|([^|]+)\|\s*(.+)", right)
            prefix = f"{label[1]}: " if label else ""
            yield f"• {display(left)} → {prefix}{display(label[2] if label else right)}"
        elif left not in {"end", "}", "{"}:
            yield f"• {display(left)}"


def compact_markup(text):
    normal = []
    code = []
    fence = None
    for line in text.splitlines():
        marker = FENCE.fullmatch(line)
        if fence:
            if marker and marker[1][0] == fence[1][0] and len(marker[1]) >= len(fence[1]) and not marker[2]:
                if fence[2].lower() == "mermaid":
                    yield from mermaid_outline(code)
                else:
                    yield fence[0]
                    yield from code
                    yield line
                code.clear()
                fence = None
            else:
                code.append(line)
        elif marker:
            yield from compact_tables("\n".join(normal))
            normal.clear()
            fence = marker
        else:
            normal.append(line)
    yield from compact_tables("\n".join(normal))
    if fence:
        if fence[2].lower() == "mermaid":
            yield from mermaid_outline(code)
        else:
            yield fence[0]
            yield from code


def compact_tables(text):
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        prefix = re.match(r"^\s*(?:>\s*)*", line)[0]
        header = table_cells(line[len(prefix):])
        if "|" in line and index + 1 < len(lines):
            divider = lines[index + 1].strip().lstrip("> ").strip()
            alignment = table_cells(divider.replace("+", "|"))
            if len(header) == len(alignment) and all(map(DIVIDER.fullmatch, alignment)):
                index += 2
                seen_row = False
                while index < len(lines):
                    row = lines[index].strip().lstrip("> ").strip()
                    if "|" not in row:
                        break
                    cells = table_cells(row)
                    if all(map(DIVIDER.fullmatch, cells)):
                        index += 1
                        continue
                    cells = (cells + [""] * len(header))[:len(header)]
                    tail = (cells[1:] if len(header) == 2 else
                            [f"{label}: {value}" for label, value in zip(header[1:], cells[1:]) if value])
                    detail = "; ".join(filter(None, tail))
                    yield f"{prefix}• {cells[0]}" + (f": {detail}" if detail else "")
                    seen_row = True
                    index += 1
                if not seen_row:
                    yield f"{prefix}• " + ": ".join(header)
                continue
        yield line
        index += 1


def _clip(text, limit):
    clipped = text[:limit]
    if len(text) > limit and " " in clipped:
        clipped = clipped.rsplit(" ", 1)[0]
    return clipped.rstrip()


def format_for_telegram(text, verbosity, *, language="ru"):
    """Yield HTML for a Telegram work log or plan."""
    normalized = "\n".join(compact_markup(replace_emoji(text, ""))).strip()
    if verbosity in {"concise", "brief"} and len(normalized) > 900:
        note = "[Summary shortened]" if language == "en" else "[Сводка сокращена]"
        lines = [line.strip() for line in normalized.splitlines()
                 if line.strip() and not line.lstrip().startswith(("```", "~~~"))]
        steps = [line for line in lines[1:] if STEP_MARKER.match(line) or HEADING.fullmatch(line)]
        if steps:
            lines = [lines[0], *steps]
        summary = []
        remaining = 900 - len(note) - 2
        for line in dict.fromkeys(lines):
            if remaining < 60:
                break
            limit = min(remaining - 1, 220 if len(lines) > 1 else remaining - 1)
            part = _clip(line, limit - 1) + "…" if len(line) > limit else line
            summary.append(part)
            remaining -= len(part) + 1
        normalized = "\n".join(summary) + "\n\n" + note
    elif sum(len(line.encode("utf-16-le")) // 2 + 4 for line in normalized.splitlines()) > 3500:
        note = "[Text shortened]" if language == "en" else "[Текст сокращён]"
        lines = []
        remaining = 3450 - len(note)
        for line in normalized.splitlines():
            length = len(line.encode("utf-16-le")) // 2 + 4
            if length > remaining:
                prefix = line.encode("utf-16-le")[:max(0, remaining - 8) * 2].decode("utf-16-le", "ignore")
                if prefix:
                    lines.append(_clip(line, len(prefix)) + "…")
                break
            lines.append(line)
            remaining -= length
        normalized = "\n".join(lines) + "\n\n" + note
    yield from _render_html(normalized)


def telegram_html(markdown: str):
    """Yield complete HTML messages with bounded rendered length."""
    yield from _render_html("\n".join(compact_markup(replace_emoji(markdown, ""))))


def _render_html(markdown: str):
    chunks = []
    size = 0
    in_code = False
    for line in markdown.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            in_code = not in_code
            continue
        heading = HEADING.fullmatch(line) if not in_code else None
        if heading:
            line = heading[1]
        if not in_code:
            if re.fullmatch(r"\s*(?:-{3,}|\*{3,}|_{3,})\s*", line):
                line = "────────"
            line = LIST_MARKER.sub(r"\1• ", line)
        quoted = not in_code and line.startswith("> ")
        if quoted:
            line = line[2:]
        for start in range(0, max(1, len(line)), 1500):
            part = line[start:start + 1500]
            if in_code:
                rendered = f"<code>{escape(part)}</code>" if part else ""
            else:
                rendered = render_inline(part)
                if heading and rendered:
                    rendered = f"<b>{rendered}</b>"
                if quoted and rendered:
                    rendered = f"<blockquote>{rendered}</blockquote>"
            length = len(part.encode("utf-16-le")) // 2 + 4
            if chunks and size + length > 3500:
                yield "\n".join(chunks)
                chunks, size = [], 0
            chunks.append(rendered)
            size += length
    if chunks and any(part.strip() for part in chunks):
        yield "\n".join(chunks)

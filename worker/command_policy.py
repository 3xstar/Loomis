import ast
import os
import re
import shlex
from pathlib import Path, PureWindowsPath


SYSTEM_COMMANDS = {
    "bcdedit", "diskpart", "format", "halt", "mkfs", "poweroff", "reboot", "reg", "shutdown",
}
SHELLS = {"ash", "bash", "cmd", "dash", "fish", "ksh", "powershell", "pwsh", "sh", "zsh"}
SCRIPT_INTERPRETERS = SHELLS | {"node", "python", "python3"}
FILE_MUTATORS = {
    "chmod", "chown", "clear-content", "copy", "copy-item", "cp", "del", "erase",
    "mkdir", "move", "move-item", "mv", "new-item", "rd", "remove-item", "ren",
    "rename-item", "rm", "rmdir", "set-content", "tee", "touch", "truncate",
}
DIRECTORY_COMMANDS = {"cd", "chdir", "pushd", "set-location"}
SYSTEM_PATH = re.compile(
    r"^(?:[a-z]:/+(?:windows|program files(?: \(x86\))?)(?:/|$)|"
    r"/+(?:etc|usr|bin)(?:/|$)|(?:[a-z]:)?/+$)", re.IGNORECASE,
)


def command_name(executable):
    name = PureWindowsPath(executable).name.lower()
    return re.sub(r"\.(?:exe|cmd|bat|ps1)$", "", name)


# Keep shell operators distinct from quoted arguments.
DOUBLE_QUOTED = r'"[^"]*"' if os.name == "nt" else r'"(?:[^"\\]|\\.)*"'
ESCAPED = r"\\" if os.name == "nt" else r"\\."
COMMAND_SEGMENTS = re.compile(
    rf"""(?:{DOUBLE_QUOTED}|'[^']*'|{ESCAPED}|&&|\|\||>>|[;&|<>]|[^"'\\;&|<>]+|\\)"""
)


def project_command_parts(command):
    if not isinstance(command, str) or len(command) > 16000 or re.search(r"[\x00\r\n]", command):
        raise ValueError("Expected a command string up to 16000 characters")
    start = 0
    for match in COMMAND_SEGMENTS.finditer(command):
        if match.group() in {"&&", ";", "|", ">", ">>", "||", "&", "<"}:
            yield command[start:match.start()], match.group()
            start = match.end()
    yield command[start:], None


def split_project_command(command):
    if not isinstance(command, str) or not command.strip() or len(command) > 16000 or re.search(r"[\x00\r\n]", command):
        raise ValueError("Expected one nonempty command up to 16000 characters")
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>")
    lexer.whitespace_split = True
    lexer.commenters = ""
    if os.name == "nt":
        lexer.escape = ""
    args = list(lexer)
    if ";" in args or "&&" in args:
        raise ValueError("Вызывай строго одну команду за один вызов run_command без ';' и '&&'.")
    if not args or not args[0] or any(re.fullmatch(r"[;&|<>]+", arg) for arg in args):
        raise ValueError("Expected a single executable and its arguments")
    return args


def validate_python_command(operands):
    python_args = iter(operands)
    for arg in python_args:
        if arg == "--" or not arg.startswith("-") or arg.startswith("-m"):
            return
        if inline := re.match(r"^-[bBdEiIOPqRsSuv]*c(.*)$", arg):
            try:
                tree = ast.parse(inline[1] or next(python_args, ""))
            except (SyntaxError, ValueError):
                return
            if any(isinstance(node, ast.Slice) for node in ast.walk(tree)):
                raise PermissionError("Не читай файлы срезами через Python -c. Используй read_file.")
            return
        if arg in {"-W", "-X"}:
            next(python_args, None)


def validate_project_command(args, project_dir):
    executable, *operands = args
    name = command_name(executable)
    options = [arg.lower() for arg in operands]
    if (name in SYSTEM_COMMANDS or name.startswith("mkfs.")
            or (name in {"net", "net1"} and options[:1] == ["user"])
            or (name == "dd" and any(arg.startswith(("if=", "of=")) for arg in options))):
        raise PermissionError(f"Blocked system command: {name}")

    if re.fullmatch(r"python(?:\d+(?:\.\d+)?)?|py", name):
        validate_python_command(operands)

    if name in SCRIPT_INTERPRETERS:
        switches_only = all(arg.startswith("-") or (name == "cmd" and arg.startswith("/")) for arg in options)
        if (not operands or "-" in operands
                or any(arg in {"-i", "--interactive", "-noexit", "/k", "-k"} for arg in options)
                or (name in SHELLS and switches_only
                    and options[0] not in {"--version", "--help", "-version", "-help", "/?"})):
            raise PermissionError(f"Interactive session is disabled: {name}")
    if name in SHELLS:
        for index, arg in enumerate(options):
            if arg in {"-c", "/c", "-command"}:
                nested = operands[index + 1:]
                if not nested or re.search(r"[\n\r;&|<>%!`$^()]", " ".join(nested)):
                    raise PermissionError("Expected one noninteractive shell command")
                nested_args = split_project_command(nested[0]) + nested[1:]
                if command_name(nested_args[0]) in {"docker", "docker-compose"}:
                    raise PermissionError("Pass Docker commands directly, one at a time.")
                if command_name(nested_args[0]) in SHELLS:
                    raise PermissionError("Nested shells are disabled")
                validate_project_command(nested_args, project_dir)
                break
            if arg in {"-enc", "-encodedcommand", "-e", "-ec"}:
                raise PermissionError("Encoded shell commands are disabled")

    for token in args:
        value = token.partition("=")[2] if "=" in token else token
        path = value.replace("\\", "/")
        if "://" in path:
            continue
        if SYSTEM_PATH.match(path):
            raise PermissionError(f"Blocked system path: {value}")
        win_path = PureWindowsPath(value)
        if (".." in path.split("/")
                or (name in FILE_MUTATORS | DIRECTORY_COMMANDS and not value.startswith("-"))):
            if (win_path.drive and os.name != "nt"
                    or not (project_dir / Path(path)).resolve().is_relative_to(project_dir)):
                raise PermissionError(f"Path leaves the project: {value}")

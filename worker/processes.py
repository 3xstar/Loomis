import asyncio
import os
import re
import shlex
import shutil
import signal
import subprocess
from pathlib import Path
from tempfile import TemporaryFile
from time import monotonic


NONINTERACTIVE = {
    "CI": "true",
    "GIT_TERMINAL_PROMPT": "0",
    "GCM_INTERACTIVE": "Never",
    "PIP_NO_INPUT": "1",
    "NPM_CONFIG_YES": "true",
    "DEBIAN_FRONTEND": "noninteractive",
}
IDLE_TIMEOUT = 60
PROBE_TIMEOUT = 4
OUTPUT_LIMIT = 256_000
PROBES = {
    "go": ("version",),
    "docker": ("version", "--format", "{{.Server.Version}}"),
    "dotnet": ("--list-sdks",),
    "sqlcmd": ("-?",),  # Offline help also works with the ODBC client.
}


class ToolBlocked(RuntimeError):
    def __init__(self, tool_name, *, message=None):
        super().__init__(message or (
            f'{tool_name} не отвечает. Возможно, в её окне открыт экран входа, принятия лицензии, '
            'баннер или программа ещё запускается. Проверьте её окно и нажмите «Продолжить».'
        ))


def noninteractive_env(environment=None):
    env = {**(os.environ if environment is None else environment), **NONINTERACTIVE}
    if os.name == "nt" and not env.get("PROCESSOR_ARCHITECTURE"):
        # The .NET 10 workload inventory dereferences this even for --info.
        import sysconfig
        arch = {"win-amd64": "AMD64", "win-arm64": "ARM64", "win32": "x86"}.get(sysconfig.get_platform())
        if arch:
            env["PROCESSOR_ARCHITECTURE"] = arch
    return env


def tool_label(executable):
    path = Path(executable)
    return path.stem if path.suffix.lower() in {".exe", ".cmd", ".bat", ".ps1"} else path.name


def shell_tools(command, environment):
    lexer = shlex.shlex(command, posix=os.name != "nt", punctuation_chars=";&|()<>")
    lexer.whitespace_split = True
    lexer.commenters = ""
    found = {}
    first = True
    for token in lexer:
        if re.fullmatch(r"[;&|()]+", token):
            first = True
        elif first and not re.match(r"^[\w]+=", token):
            first = False
            name = token.strip('"\'')
            if os.name == "nt" and name.startswith("%") and name.endswith("%"):
                name = environment.get(name[1:-1], name)
            binary = shutil.which(name, path=environment.get("PATH"))
            if binary:
                found.setdefault(tool_label(name), binary)
    return found


async def stop_process(process):
    if os.name == "nt":
        killer = await asyncio.create_subprocess_exec(
            "taskkill", "/PID", str(process.pid), "/T", "/F",
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW, env=noninteractive_env(),
        )
        try:
            await asyncio.wait_for(killer.wait(), 4)
        except TimeoutError:
            killer.kill()
            await killer.wait()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    await process.wait()


def read_output(stream, output_limit, output_head=0):
    size = stream.seek(0, os.SEEK_END)
    if output_head and output_limit is not None and size > output_limit:
        stream.seek(0)
        head = stream.read(output_head).decode(errors="replace")
        stream.seek(size - (output_limit - output_head))
        return head + "\n[... output truncated ...]\n" + stream.read().decode(errors="replace")
    stream.seek(max(0, size - output_limit) if output_limit is not None else 0)
    return stream.read().decode(errors="replace")


def _windows_shell_path(path):
    """Keep cmd.exe below its 8191 character limit when npm prepends bin directories."""
    import ctypes

    kept = []
    seen = set()
    fixed = {}
    for entry in path.split(";"):
        if entry in seen:
            continue
        seen.add(entry)
        directory = entry.strip('"')
        # Preserve relative, UNC, mapped network and inaccessible entries.
        if re.match(r"^[A-Za-z]:[\\/]", directory):
            root = directory[:2] + "\\"
            if root not in fixed:
                fixed[root] = ctypes.windll.kernel32.GetDriveTypeW(root) == 3  # DRIVE_FIXED
            if fixed[root]:
                try:
                    os.stat(directory)
                except (FileNotFoundError, NotADirectoryError):
                    continue
                except OSError:
                    pass
        kept.append(entry)
    return ";".join(kept) or path


async def run_process(command, *, directory, timeout, environment=None, idle_tool=None, merge=False,
                      output_limit=OUTPUT_LIMIT, output_head=0, stdin_file=None, stdout_file=None):
    """Run an argv or shell command with closed input and bounded process lifetime."""
    options = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
               if os.name == "nt" else {"start_new_session": True})
    with TemporaryFile() as out, TemporaryFile() as err:
        kwargs = dict(cwd=directory, env=noninteractive_env(environment), stdin=subprocess.DEVNULL if stdin_file is None else stdin_file,
                      stdout=out if stdout_file is None else stdout_file,
                      stderr=subprocess.STDOUT if merge else err, **options)
        if isinstance(command, str):
            env = kwargs["env"]
            if os.name == "nt" and len(env.get("PATH", "")) > 6144:
                # Leave room for npm's additions. Only change this child's environment.
                env["PATH"] = await asyncio.to_thread(_windows_shell_path, env["PATH"])
            process = await asyncio.create_subprocess_shell(command, **kwargs)
        else:
            process = await asyncio.create_subprocess_exec(*map(str, command), **kwargs)
        wait = asyncio.create_task(process.wait())
        deadline = last_output = monotonic()
        deadline += timeout
        sizes = (0, 0)
        try:
            while not wait.done():
                now = monotonic()
                current = (os.fstat(out.fileno()).st_size, os.fstat(err.fileno()).st_size)
                if sizes != current:
                    sizes, last_output = current, now
                if idle_tool and now - last_output >= IDLE_TIMEOUT:
                    raise ToolBlocked(idle_tool, message=f"{idle_tool}: нет вывода {IDLE_TIMEOUT:g} с. "
                                      "Проверьте окно программы и нажмите «Продолжить».")
                if now >= deadline:
                    if idle_tool and sizes == (0, 0):
                        raise ToolBlocked(idle_tool)
                    raise TimeoutError(f"Команда превысила таймаут ({timeout:g} с).")
                await asyncio.wait({wait}, timeout=min(0.2, deadline - now))
        except (ToolBlocked, TimeoutError, asyncio.CancelledError):
            await stop_process(process)
            await wait
            raise
        stdout, stderr = read_output(out, output_limit, output_head), read_output(err, output_limit, output_head)
        if idle_tool and process.returncode and re.search(
            r"terminal prompts disabled|cannot prompt because|"
            r"(?:login|sign.in|authentication) required|"
            r"(?:accept|agree to) (?:the )+(?:.*? )?license",
            stderr or stdout, re.I,
        ):
            raise ToolBlocked(idle_tool)
        return process.returncode, stdout, stderr


async def preflight_check_tool(tool_name, *, binary=None, environment=None, strict=False):
    env = noninteractive_env(environment)
    binary = binary or shutil.which(tool_name, path=env.get("PATH"))
    if not binary:
        raise FileNotFoundError(f"Не найден инструмент {tool_name}.")
    label = tool_label(tool_name)
    args = PROBES.get(label.lower(), ("--version",))
    try:
        code, out, _ = await run_process(
            (binary, *args), directory=None, timeout=PROBE_TIMEOUT, environment=env,
        )
    except TimeoutError as exc:
        raise ToolBlocked(label) from exc
    if strict and label.lower() == "dotnet" and not code and not out.strip():
        raise ToolBlocked(label, message="dotnet найден, но список установленных .NET SDK пуст.")
    # Some tools respond promptly with an unknown-option error for --version.
    if (strict and code) or (label.lower() == "docker" and (code or not out.strip())):
        raise ToolBlocked(label)

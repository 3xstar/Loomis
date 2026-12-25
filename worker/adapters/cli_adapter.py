import json
import os
import re
import shlex
from pathlib import Path
from tempfile import TemporaryDirectory

from worker.command_policy import command_name, split_project_command
from worker.deadlines import request_seconds
from worker.docker_commands import DOCKER_NAMES, run_docker_command
from worker.processes import ToolBlocked, noninteractive_env, preflight_check_tool, run_process, shell_tools
from worker.sandbox import Approval, authorize_command
from .base import AgentResult, BaseAgent, TokenUsage
from .media import refuses_media
from .provider_errors import HTTP_STATUS, format_provider_error, is_fatal_provider_error, is_transient_error


IMAGE_SUFFIXES = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}
COMMAND_OUTPUT_LIMIT = 4000


def command_output_tail(output: str) -> str:
    if len(output) > COMMAND_OUTPUT_LIMIT:
        return "[Beginning of command output truncated]\n" + output[-COMMAND_OUTPUT_LIMIT:]
    return output


async def run_shell(command: str, directory: Path, timeout: float, prompt: str = "", *, environment=None):
    env = noninteractive_env(environment)
    tools = shell_tools(command, env)
    for name, binary in tools.items():
        await preflight_check_tool(name, binary=binary, environment=env)
    tool = next(iter(tools), command.split(maxsplit=1)[0])
    if not prompt:
        docker = next((binary for name, binary in tools.items() if command_name(name) in DOCKER_NAMES), None)
        if docker:
            args = split_project_command(command)
            if command_name(args[0]) not in DOCKER_NAMES:
                raise PermissionError("Pass Docker commands directly, one at a time.")
            return await run_docker_command(docker, args[1:], directory=directory, timeout=timeout, environment=env)
        return await run_process(command, directory=directory, timeout=timeout, environment=env, idle_tool=tool)
    # Legacy agents and syntax checks consume a finite payload on stdin.
    with TemporaryDirectory() as payload_dir:
        payload = Path(payload_dir) / "stdin.txt"
        payload.write_bytes(prompt.encode())
        quoted = f'"{payload}"' if os.name == "nt" else shlex.quote(str(payload))
        return await run_process(f"{command} < {quoted}", directory=directory, timeout=timeout,
                                 environment=env)


class CliAgent(BaseAgent):
    def __init__(self, command: str, question_command: str | None = None, approval: Approval | None = None,
                 *, instruction="", images=(), image_input=False, environment=None):
        self.command = command
        self.question_command = question_command
        self.approval = approval
        self.instruction = instruction
        self.images = images
        self.image_input = image_input
        self.environment = environment

    async def _run(self, command, prompt, directory, timeout):
        if self.images and (not self.image_input or any(mime not in IMAGE_SUFFIXES for mime, _ in self.images)):
            return AgentResult("unsupported_media", "CLI-адаптер не принимает вложение этого типа.")
        try:
            await authorize_command(command, directory, self.approval)
            if self.instruction:
                prompt = f"{self.instruction}\n\n{prompt}"
            if self.images:
                with TemporaryDirectory() as attachments:
                    paths = []
                    for index, (mime_type, data) in enumerate(self.images):
                        path = Path(attachments) / f"{index}{IMAGE_SUFFIXES[mime_type]}"
                        path.write_bytes(data)
                        paths.append(path.as_posix())
                    arguments = f' --image "{",".join(paths)}"'
                    command = command.rstrip() + arguments
                    code, out, err = await run_shell(command, directory, timeout, prompt, environment=self.environment)
            else:
                code, out, err = await run_shell(command, directory, timeout, prompt, environment=self.environment)
        except ToolBlocked as exc:
            return AgentResult("tool_blocked", str(exc))
        except TimeoutError as exc:
            return AgentResult("timeout", str(exc) or f"Истёк дедлайн CLI-агента ({timeout:g} с).")
        except (OSError, ValueError) as exc:
            return AgentResult("error", str(exc))
        requests = {}
        unreported = set()
        seen = set()
        summary = None
        messages = []
        work_observed = False
        for line in out.splitlines():
            try:
                event = json.loads(line)
                if event.get("type") in {"item.started", "item.completed", "turn.completed", "tool_use", "assistant"}:
                    work_observed = True
                if event.get("type") == "item.completed" and event.get("item", {}).get("type") == "agent_message":
                    if isinstance(event["item"].get("text"), str):
                        messages.append(event["item"]["text"])
                elif event.get("type") == "result" and isinstance(event.get("result"), str):
                    messages.append(event["result"])
                usage = event.get("usage")
                usage = usage if isinstance(usage, dict) else {}
                event_id = event.get("event_id")
                request_id = next((source[key] for key in ("request_id", "turn_id", "response_id")
                                   for source in (event, usage) if source.get(key) is not None), None)
                key = request_id if request_id is not None else event.get("id")
                if key is None:
                    key = ("event", event_id) if event_id is not None else object()
                if not usage:
                    if event.get("type") == "turn.completed" and key not in requests:
                        unreported.add(key)
                    continue
                if event_id is not None:
                    if event_id in seen:
                        continue
                    seen.add(event_id)
                counts = TokenUsage.parse(usage)
                work_observed |= counts != TokenUsage()
                # A final CLI summary covers previous turns. Anonymous completed
                # turns are independent, even when their token counts coincide.
                cumulative = event.get("cumulative") or usage.get("cumulative") or event.get("type") in {
                    "usage.cumulative", "usage.updated", "result",
                }
                if request_id is None and cumulative:
                    if summary is None or counts.total >= summary.total:
                        summary = counts
                        # Progress snapshots may predate a missing turn. Only
                        # a credible final total can resolve it without its ID.
                        if (event.get("type") == "result" and not counts.usage_unknown
                                and counts.total >= sum(item.total for item in requests.values())):
                            unreported.clear()
                    continue
                unreported.discard(key)
                if key not in requests or counts.total >= requests[key].total:
                    requests[key] = counts
            except (ValueError, AttributeError, TypeError, KeyError):
                continue
        failure = "\n".join(filter(None, (err, out))) if code else ""
        fatal = is_fatal_provider_error(failure)
        if fatal:
            status = "error"
        elif code == 124:
            status = "timeout"
        elif code and is_transient_error(failure):
            status = "transient_error"
        else:
            status = "error" if code else "success"
        message = ("\n".join(messages) or out) if status == "success" else failure or f"CLI exit code {code}"
        if self.images and status in {"success", "error"} and refuses_media(message):
            status = "unsupported_media"
        per_request = sum(requests.values(), TokenUsage(usage_unknown=not requests))
        counts = summary if summary is not None and summary.total >= per_request.total else per_request
        if unreported:
            counts += TokenUsage(usage_unknown=True)
        if (status == "transient_error" and counts == TokenUsage() and not messages and not work_observed
                and {m[1] for m in HTTP_STATUS.finditer(failure)} == {"429"}):
            status = "rate_limit"
        terminal = "\n".join(filter(None, (out, err)))
        if code and any(match[1] == "503" for match in HTTP_STATUS.finditer(failure)):
            # CLI diagnostics may include private URLs, credentials and request IDs.
            # A process exit cannot prove that earlier calls or tools did no work.
            message = terminal = format_provider_error(503, failure)
            status = "transient_error" if code != 124 else "timeout"
        return AgentResult(status, message.strip(), counts.total, terminal, usage=counts)

    async def execute_task(self, prompt, work_dir, timeout):
        return await self._run(self.command, prompt, work_dir, timeout)

    async def ask_question(self, question, context, timeout: float | None = None):
        if timeout is None:
            timeout = request_seconds(120)
        if not self.question_command:
            return AgentResult("error", "Configure a read-only CLI question_command")
        with TemporaryDirectory() as directory:
            return await self._run(
                self.question_command, f"{context}\n\n{question}", Path(directory), timeout
            )

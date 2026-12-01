import asyncio
import json
import os
import re
import signal
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from worker.sandbox import Approval, authorize_command
from .base import AgentResult, BaseAgent
from .media import refuses_media


IMAGE_SUFFIXES = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}
COMMAND_OUTPUT_LIMIT = 4000


def command_output_tail(output: str) -> str:
    if len(output) > COMMAND_OUTPUT_LIMIT:
        return "[Beginning of command output truncated]\n" + output[-COMMAND_OUTPUT_LIMIT:]
    return output


async def run_shell(command: str, directory: Path, timeout: float, prompt: str = "", *, environment=None):
    options = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
               else {"start_new_session": True})
    process = await asyncio.create_subprocess_shell(
        command, cwd=directory, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=environment, **options
    )
    try:
        out, err = await asyncio.wait_for(process.communicate(prompt.encode()), timeout)
    except (TimeoutError, asyncio.CancelledError):
        if os.name == "nt":
            killer = await asyncio.create_subprocess_exec(
                "taskkill", "/PID", str(process.pid), "/T", "/F",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
            )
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
        await process.communicate()
        raise
    return process.returncode, out.decode(errors="replace"), err.decode(errors="replace")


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
        except TimeoutError:
            return AgentResult("timeout", "Agent deadline expired")
        except (OSError, ValueError) as exc:
            return AgentResult("error", str(exc))
        tokens = 0
        messages = []
        for line in out.splitlines():
            try:
                event = json.loads(line)
                if event.get("type") == "item.completed" and event.get("item", {}).get("type") == "agent_message":
                    messages.append(event["item"]["text"])
                elif event.get("type") == "result" and isinstance(event.get("result"), str):
                    messages.append(event["result"])
                usage = event.get("usage", {})
                tokens = usage.get("total_tokens") or sum(
                    usage.get(key, 0) for key in ("input_tokens", "output_tokens")
                ) or tokens
            except (ValueError, AttributeError, TypeError, KeyError):
                continue
        if re.search(r"rate.limit|too many requests|\b429\b|quota exceeded", err or (out if code else ""), re.I):
            status = "rate_limit"
        elif code and re.search(
            r"could not resolve (?:host|proxy)|temporary failure in name resolution|"
            r"network is unreachable|connection (?:reset|refused)|connectionerror|econnreset|enotfound",
            err or out, re.I,
        ):
            status = "network_error"
        elif code == 124 or (code and re.search(r"timed? out|timeout", err, re.I)):
            status = "timeout"
        else:
            status = "error" if code else "success"
        message = ("\n".join(messages) or out) if status == "success" else err or out or f"CLI exit code {code}"
        if self.images and status in {"success", "error"} and refuses_media(message):
            status = "unsupported_media"
        return AgentResult(status, message.strip(), tokens, "\n".join(filter(None, (out, err))))

    async def execute_task(self, prompt, work_dir, timeout):
        return await self._run(self.command, prompt, work_dir, timeout)

    async def ask_question(self, question, context):
        if not self.question_command:
            return AgentResult("error", "Configure a read-only CLI question_command")
        with TemporaryDirectory() as directory:
            return await self._run(
                self.question_command, f"{context}\n\n{question}", Path(directory), 120
            )

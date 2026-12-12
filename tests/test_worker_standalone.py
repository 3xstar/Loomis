import asyncio
import json
import os
from contextlib import asynccontextmanager

import pytest
from openai.types.chat import ChatCompletion
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from backend.database.db import engine
from worker import worker_node
from worker.adapters import api_adapter


def fake_python(directory):
    directory.mkdir()
    executable = directory / ("python.exe" if os.name == "nt" else "python")
    executable.touch()
    executable.chmod(0o755)
    return executable


@pytest.fixture
def command_environment(tmp_path, monkeypatch):
    fallback = fake_python(tmp_path / "path")
    monkeypatch.setenv("PATH", str(fallback.parent))
    monkeypatch.setattr(api_adapter, "refresh_windows_path", lambda: None)
    monkeypatch.setattr("worker.tools.refresh_windows_path", lambda: None)

    async def run_process(args, **kwargs):
        return 0, os.path.normcase(args[0]), ""

    monkeypatch.setattr(api_adapter, "run_process", run_process)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return workspace, fallback


def test_standalone_without_host_tool_paths(tmp_path, monkeypatch, command_environment):
    workspace, fallback = command_environment
    selected = fake_python(tmp_path / "selected")
    config = {"agents": {"local": {"provider": "api", "model": "stub", "settings": {}}}}
    responses = []
    received = asyncio.Event()

    class Socket:
        async def send(self, packet):
            message = json.loads(packet)
            if "id" in message:
                responses.append(message)
                received.set()

        async def __aiter__(self):
            for index, paths in enumerate((None, {"python": str(selected)}, {})):
                if paths is not None:
                    config["tool_paths"] = paths
                received.clear()
                yield json.dumps({"id": index, "operation": "question", "agent": "local",
                                  "prompt": "", "context": "", "timeout": 5, "project_id": 0})
                await asyncio.wait_for(received.wait(), timeout=5)

    @asynccontextmanager
    async def connect(*args, **kwargs):
        yield Socket()

    @asynccontextmanager
    async def completion(agent):
        async def complete(*, messages, **kwargs):
            last = messages[-1]["content"]
            if last.startswith(api_adapter.TEXT_TOOL_RESULTS_PREFIX):
                output, = json.loads(last.removeprefix(api_adapter.TEXT_TOOL_RESULTS_PREFIX))
            else:
                output = json.dumps({"tool": "run_command", "arguments": {"command": "python --version"}})
            return ChatCompletion.model_validate({
                "id": "response", "created": 0, "model": "stub", "object": "chat.completion",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": output}}],
            })

        yield complete

    async def ask_question(agent, prompt, context):
        return await agent.execute_task(prompt, workspace, 5)

    monkeypatch.setenv("LOOMIS_WORKER_TOKEN", "test-token")
    monkeypatch.setattr(worker_node, "connect", connect)
    monkeypatch.setattr(api_adapter.ApiAgent, "ask_question", ask_question)
    monkeypatch.setattr(api_adapter.ApiAgent, "_completion", completion)

    async def run():
        async with engine.begin() as connection:
            await connection.execute(text("DROP TABLE host_tool_paths"))
        await worker_node.serve("ws://localhost", "standalone", config)

    asyncio.run(run())

    assert [packet["message"] for packet in responses] == [
        f"Exit code 0\n{os.path.normcase(path)}" for path in (fallback, selected, fallback)
    ]
    assert os.environ["PATH"] == str(fallback.parent)


def test_embedded_uses_current_server_paths(tmp_path, command_environment):
    workspace, fallback = command_environment
    selected = fake_python(tmp_path / "selected")

    async def run():
        async def command():
            return await api_adapter.run_agent_command(workspace, "python --version")

        assert await command() == f"Exit code 0\n{os.path.normcase(fallback)}"
        async with engine.begin() as connection:
            await connection.execute(
                text("INSERT INTO host_tool_paths (tool, path) VALUES ('python', :path)"),
                {"path": str(selected)},
            )
        assert await command() == f"Exit code 0\n{os.path.normcase(selected)}"
        async with engine.begin() as connection:
            await connection.execute(text("DROP TABLE host_tool_paths"))
        with pytest.raises(OperationalError, match="host_tool_paths"):
            await command()

    asyncio.run(run())

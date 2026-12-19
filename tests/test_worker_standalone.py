import asyncio
import json
import os
import random
from base64 import b64decode
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from openai.types.chat import ChatCompletion
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from backend.database.db import engine
from backend.api import ws
from backend.settings import settings
from worker import worker_node
from worker.adapters import api_adapter
from worker.adapters.base import AgentResult
from worker.git_bridge import GitBridge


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

@asynccontextmanager
async def worker_link(monkeypatch, checkout, execute, *, compact=True, api=True):
    requests, responses = asyncio.Queue(), asyncio.Queue()
    packets = []
    ready = asyncio.Event()
    pool = ws.WorkerPool()
    config = {"agents": {"a": {"provider": "api", "settings": {}, "model": "stub"}},
              "workspaces": {"1": str(checkout)}}

    class Socket:
        headers = {"authorization": "Bearer test-token"}

        async def accept(self):
            pass

        async def close(self):
            pass

        async def send_json(self, packet):
            packets.append(packet)
            await requests.put(json.dumps(packet, ensure_ascii=False, separators=(",", ":")))

        async def receive_json(self):
            if pool.nodes:
                ready.set()
            return await responses.get()

        async def send(self, data):
            packet = json.loads(data)
            if "node" in packet:
                assert packet["compact_v2"]
                if not compact:
                    del packet["compact_v2"]
            await responses.put(packet)

        async def __aiter__(self):
            while True:
                yield await requests.get()

    socket = Socket()

    @asynccontextmanager
    async def connect(*args, **kwargs):
        yield socket

    def build_agent(**kwargs):
        if api:
            agent = object.__new__(api_adapter.ApiAgent)
            agent.used_requested_temperature = False
        else:
            agent = SimpleNamespace()
        agent.images = kwargs["images"]
        agent.approval = kwargs["approval"]
        agent.execute_task = execute.__get__(agent)
        return agent

    monkeypatch.setenv("LOOMIS_WORKER_TOKEN", "test-token")
    monkeypatch.setattr(settings, "loomis_worker_token", "test-token")
    monkeypatch.setattr(ws, "workers", pool)
    monkeypatch.setattr(worker_node, "connect", connect)
    monkeypatch.setattr(worker_node, "build_agent", build_agent)
    tasks = [asyncio.create_task(ws.worker_events(socket)),
             asyncio.create_task(worker_node.serve("ws://localhost", "n", config))]
    try:
        await asyncio.wait_for(ready.wait(), 5)
        yield pool, packets
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize("api", [True, False])
@pytest.mark.parametrize("compact", [True, False])
def test_worker_prompt_and_images(tmp_path, monkeypatch, api, compact):
    context = "  Префикс\r\n🙂e\u0301 "
    prompt = context + "\n\n  задача\n"
    images = [("image/png", b"abc"), ("image/png", b"def"), ("image/jpeg", b"abc")]
    calls = []

    async def execute(agent, text, workspace, timeout, **kwargs):
        calls.append((text.encode(), kwargs, agent.images))
        return AgentResult("success", "done")

    async def run():
        async with worker_link(monkeypatch, tmp_path, execute, compact=compact, api=api) as (pool, packets):
            result = await pool.dispatch("n", "a", 1, "execute", prompt, context, 30,
                                         images=images, workspace_patch=b"")
            assert result.status == "success", result.message
            packet, = packets
            full = context + "\n\n" + prompt
            assert packet["prompt"] == (prompt if compact else full)
            assert isinstance(packet["images"][2][1], dict) is compact
            assert calls == [((prompt if api else full).encode(), {"prefix": context} if api else {}, images)]

    asyncio.run(run())


def test_worker_api_consent_only_for_step_by_step(tmp_path, monkeypatch):
    from backend.core.orchestrator import orchestrator
    calls = []

    async def deny(project, command):
        calls.append((project, command))
        return False

    async def execute(agent, text, workspace, timeout, **kwargs):
        if text == "manual":
            assert not await agent.approval("dotnet build")
        else:
            assert agent.approval is None
        return AgentResult("success", "done")

    monkeypatch.setattr(orchestrator, "request_approval", deny)

    async def run():
        async with worker_link(monkeypatch, tmp_path, execute) as (pool, _):
            for mode in ("manual", "auto"):
                result = await pool.dispatch("n", "a", 1, "execute", mode, "", 30,
                                             api_command_approval=mode == "manual", workspace_patch=b"")
                assert result.status == "success", result.message
        assert calls == [(1, "dotnet build")]

    asyncio.run(run())


def test_cancel_before_base_confirmation():
    async def run():
        pool = ws.WorkerPool()
        packets = asyncio.Queue()
        peer = pool.nodes["n"] = dict(agents=["a"], lock=asyncio.Lock(), job=None,
                                      socket=SimpleNamespace(send_json=packets.put),
                                      compact_v2=True, worktree_patch=True)

        async def head_tree():
            return "a" * 40

        task = asyncio.create_task(pool.dispatch("n", "a", 1, "execute", "", "", 30,
                                                 workspace_bridge=SimpleNamespace(head_tree=head_tree)))
        assert (await asyncio.wait_for(packets.get(), 2))["type"] == "workspace_base"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert packets.empty() and not pool.pending and "probe" not in peer
        assert peer["job"] is None and not peer["lock"].locked()

    asyncio.run(run())


def test_worker_delta_cancel_and_changed_base(tmp_path, monkeypatch):
    async def run():
        local = GitBridge(tmp_path / "local", 1)
        remote = GitBridge(tmp_path / "remote", 1)
        if await local.system_git() is None:
            pytest.skip("Binary patch transport requires Git")
        data = random.Random(1).randbytes(1024 ** 2)
        for bridge in (local, remote):
            bridge.workspace.mkdir()
            await bridge.git("init")
            (bridge.workspace / "asset").write_bytes(data)
            (bridge.workspace / "a").write_bytes(b"old")
        base = await local.work_tree()
        assert await remote.work_tree() == base
        assert await local.head_tree() is None
        (remote.workspace / "a").write_bytes(b"unrelated edits")
        (local.workspace / "a").write_bytes(b"new")
        full = await local.export_worktree_patch()
        assert len(full) > len(data)
        # Use real Git tree objects without creating any commits.
        remote_trees = iter([base, base, base, "0" * 40, "0" * 40])

        async def head_tree(bridge):
            return base if bridge.workspace == local.workspace else next(remote_trees)

        monkeypatch.setattr(GitBridge, "head_tree", head_tree)
        started = asyncio.Event()
        calls = []

        async def execute(agent, prompt, workspace, timeout, **kwargs):
            calls.append(workspace)
            assert (workspace / "asset").read_bytes() == data
            assert (workspace / "a").read_bytes() == b"new"
            (workspace / "a").write_bytes(b"partial")
            if len(calls) == 1:
                started.set()
                await asyncio.Future()
            return AgentResult("success", "ok")

        async with worker_link(monkeypatch, remote.workspace, execute) as (pool, packets):
            interrupted = []

            async def dispatch():
                return await pool.dispatch("n", "a", 1, "execute", "task", "x" * 65536, 60,
                                           images=[("image/png", b"b" * 65536)] * 2,
                                           workspace_bridge=local, on_interrupted=interrupted.append)

            task = asyncio.create_task(dispatch())
            waiter = asyncio.create_task(started.wait())
            await asyncio.wait([task, waiter], return_when=asyncio.FIRST_COMPLETED, timeout=30)
            assert started.is_set(), task.result().message if task.done() else "worker timeout"
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            probe, job, cancel = packets
            assert probe["type"] == "workspace_base" and cancel["type"] == "cancel"
            assert job["workspace_base"] == base
            assert len(b64decode(job["workspace_patch"])) < 512
            assert len(json.dumps([probe, job], separators=(",", ":")).encode()) < len(full) // 5
            assert not calls[0].exists()
            result = await dispatch()
            assert result.status == "error" and "дерево" in result.message
            assert len(calls) == 1
            result = await dispatch()
            assert result.status == "success", result.message
            assert packets[-1]["workspace_base"] is None
            assert b64decode(packets[-1]["workspace_patch"]) == full
            await local.apply_worktree_patch(b64decode(interrupted[0].workspace_patch))
            assert (local.workspace / "a").read_bytes() == b"partial"
            assert (remote.workspace / "a").read_bytes() == b"unrelated edits"
            assert not await local.head() and not await remote.head()
            assert not list(tmp_path.glob("loomis-work-*"))

    asyncio.run(run())


def test_host_discovery_refreshes_once_per_command_off_loop(tmp_path, monkeypatch):
    import threading
    import worker.tools as tools

    loop_thread = threading.get_ident()
    visits = []
    refresh = lambda: visits.append(threading.get_ident())
    monkeypatch.setattr(api_adapter, "refresh_windows_path", refresh)
    monkeypatch.setattr(tools, "refresh_windows_path", refresh)
    monkeypatch.setattr(tools, "resolve_selected_binary", lambda *_: None)
    monkeypatch.setattr(tools, "path_binary", lambda *_: None)
    monkeypatch.setattr(tools, "windows_installation_binary", lambda *_: None)
    monkeypatch.setattr(api_adapter, "shell_tools", lambda *_: {})

    async def fake(*args, **kwargs):
        return 0, "ok", ""

    monkeypatch.setattr(api_adapter, "run_process", fake)
    for _ in range(2):
        assert asyncio.run(api_adapter.run_host_command(tmp_path, "echo ok", {})) == "Exit code 0\nok"
    assert len(visits) == 2 and loop_thread not in visits

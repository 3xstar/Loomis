import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import pytest

from backend.api.ws import WorkerPool, manager
from backend.core.orchestrator import Orchestrator, step_budget
from worker import worker_node
from worker.deadlines import active_timeout, human_wait


@pytest.mark.parametrize("minutes", [1, 2, 1440])
def test_active_budget(monkeypatch, minutes):
    async def run():
        loop = asyncio.get_running_loop()
        now = loop.time()
        monkeypatch.setattr(loop, "time", lambda: now)
        request = minutes * 60
        budget = step_budget(request)
        with pytest.raises(TimeoutError):
            async with active_timeout(budget) as step:
                async with active_timeout(request) as call:
                    now += 20
                    with human_wait():
                        now += 100000
                        await asyncio.sleep(0)
                    assert call.when() - now == pytest.approx(request - 20)
                    assert step.when() - now == pytest.approx(budget - 20)
                for _ in range(3):
                    async with active_timeout(request):
                        now += request - 1
                        await asyncio.sleep(0)
                now += budget - 3 * (request - 1) - 20
                await asyncio.sleep(0)
                await asyncio.sleep(0)
        assert step.expired()

    asyncio.run(run())


@pytest.mark.parametrize("timeout", [False, True])
def test_remote_stop_requires_matching_result(monkeypatch, timeout):
    async def run():
        pool = WorkerPool()
        packets = asyncio.Queue()
        socket = Mock(send_json=packets.put)
        peer = pool.nodes["remote"] = dict(
            agents=["agent"], lock=asyncio.Lock(), socket=socket, approval=None,
        )
        waiting = asyncio.Event()
        monkeypatch.setattr(manager, "publish_log", AsyncMock(side_effect=lambda *_: waiting.set()))
        received = []
        loop = asyncio.get_running_loop()
        now = loop.time()
        monkeypatch.setattr(loop, "time", lambda: now)

        async def execute():
            async with active_timeout(60):
                await pool.dispatch("remote", "agent", 7, "execute", "", "", 60,
                                    on_interrupted=received.append)

        task = asyncio.create_task(execute())
        key = (await packets.get())["id"]
        if timeout:
            now += 61
        else:
            task.cancel()
        assert await packets.get() == {"type": "cancel", "id": key}
        await waiting.wait()
        pool.nodes.pop("remote")
        pool.accept_result("remote", {"id": "old"})
        if not timeout:
            task.cancel()
        now += 300
        await asyncio.sleep(0)
        assert peer["lock"].locked() and not task.done() and not received
        manager.publish_log.assert_awaited()
        pool.accept_result("remote", dict(id=key, status="timeout", message="stopped",
                                          tokens=2, workspace_patch="partial"))
        with pytest.raises(TimeoutError if timeout else asyncio.CancelledError):
            await task
        assert received[0].workspace_patch == "partial"
        assert not peer["lock"].locked() and not pool.pending

    asyncio.run(run())


def test_pause_during_startup():
    async def run():
        engine = Orchestrator()
        runtime = engine.runtime(7)
        project = Mock(id=7, status="running", turn_state={})
        engine.load = AsyncMock(return_value=(project, []))
        engine.status = AsyncMock()
        async with runtime.execution_lock:
            pause = asyncio.create_task(engine.action(7, "pause"))
            await asyncio.sleep(0)
            engine.wake(7, runtime)
            assert runtime.task is None and not runtime.ready.is_set()
        assert await pause == "paused"

    asyncio.run(run())


def test_worker_replays_terminal_result_after_cleanup(monkeypatch):
    async def run():
        started, stopped = asyncio.Event(), asyncio.Event()
        registrations = []

        async def question(*args):
            started.set()
            try:
                await asyncio.Future()
            finally:
                await asyncio.sleep(0)
                stopped.set()

        class Socket:
            async def send(self, data):
                packet = json.loads(data)
                if "node" in packet:
                    registrations.append(packet)
                else:
                    assert stopped.is_set()
                    raise OSError("offline")

            async def __aiter__(self):
                if len(registrations) == 1:
                    yield json.dumps(dict(id="job", project_id=7, operation="question", agent="a",
                                          prompt="", context="", timeout=60))
                    await started.wait()

        @asynccontextmanager
        async def connect(*args, **kwargs):
            yield Socket()

        monkeypatch.setenv("LOOMIS_WORKER_TOKEN", "test")
        monkeypatch.setattr(worker_node, "connect", connect)
        monkeypatch.setattr(worker_node, "build_agent", lambda **kw: Mock(ask_question=question, tokens_used=0))
        config = {"agents": {"a": {"provider": "openai", "model": "test", "settings": {}}}}
        for _ in range(2):
            await asyncio.wait_for(worker_node.serve("ws://example.invalid", "remote", config), 2)
        assert stopped.is_set()
        assert registrations[1]["last_result"]["id"] == "job"
        assert registrations[1]["last_result"]["status"] == "timeout"

    asyncio.run(run())


def test_council_pause_waits_for_writer():
    async def run():
        engine = Orchestrator()
        runtime = engine.runtime(7)
        project = Mock(id=7, status="council", turn_state={})
        engine.load = AsyncMock(return_value=(project, []))
        engine.restore_checkpoint = AsyncMock()
        engine.status = AsyncMock()
        stopping, release = asyncio.Event(), asyncio.Event()

        async def council():
            async with runtime.execution_lock:
                generation = runtime.run_id
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    stopping.set()
                    await release.wait()
                runtime.check_run(generation)
                pytest.fail("stale council published a plan")

        engine.spawn_project_task(7, runtime, "council", council())
        first = asyncio.create_task(engine.action(7, "pause"))
        await asyncio.wait_for(stopping.wait(), 2)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        second = asyncio.create_task(engine.action(7, "pause"))
        await asyncio.sleep(0)
        engine.status.assert_not_awaited()
        release.set()
        assert await second == "planning"
        engine.status.assert_awaited_once()

    asyncio.run(run())

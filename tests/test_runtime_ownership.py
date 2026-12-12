import asyncio
import json
import multiprocessing
import os
import socket
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
from websockets.sync.client import connect


def test_compose_polling_owner():
    compose = (Path(__file__).parents[1] / "docker-compose.yml").read_text()
    server = compose.split("  loomis-server:", 1)[1].split("\n  loomis-", 1)[0]
    assert 'RELAY_ENABLE_BOT_POLLING: "true"' in server
    assert compose.count('RELAY_ENABLE_BOT_POLLING: "true"') == 1
    assert "relay_server.combined" in server and "relay_server.main:app" not in compose
    assert "aliases: [loomis-relay]" in server


def owner(pipe, root):
    os.environ.update(LOOMIS_DATA_DIR=str(root), DATABASE_URL=f"sqlite+aiosqlite:///{root.as_posix()}/db",
                      BOT_TOKEN="12345:test", LOOMIS_WORKER_TOKEN="worker", RELAY_SECRET="test",
                      SECRET_KEY="x" * 40, RELAY_ENABLE_BOT_POLLING="true",
                      LOOMIS_DESKTOP_CHILD="0", LOOMIS_DESKTOP_EMBEDDED="0")
    import uvicorn
    from aiogram import Bot
    from aiogram.types import Update, User as TelegramUser
    from backend import main
    from backend.api import projects, ws
    from backend.bot import handlers
    from backend.core import orchestrator as core
    from backend.database.models import AgentConfig, Project, TelegramProjectAction, User, utc_now
    from relay_server import combined, main as relay

    engine = core.orchestrator
    workspace = root / "project"
    workspace.mkdir(exist_ok=True)
    core.require_environment = core.validate_workspace = AsyncMock()
    projects.reconcile_workspace = AsyncMock(return_value=str(workspace))
    handlers.workspace_missing = AsyncMock(return_value=False)
    handlers.show_project_menu = AsyncMock()
    engine.prepare_resume = AsyncMock()
    engine.notify = AsyncMock(return_value=None)
    Bot.__call__ = AsyncMock(return_value=True)
    Bot.get_me = Bot.me = AsyncMock(return_value=TelegramUser(id=12345, is_bot=True, first_name="Test", username="testbot"))

    async def work(project_id, runtime):
        pipe.send("started")
        while "pc" not in ws.workers.nodes:
            await asyncio.sleep(.01)
        result = await ws.workers.dispatch("pc", "agent", project_id, "execute", "test", "", 30)
        pipe.send(result.message)
        await asyncio.Event().wait()

    engine.loop = work

    async def poll(bot, dp):
        assert dp is relay.dispatcher and bot is relay.app.state.bot
        async with main.async_session_factory() as session:
            project = await session.get(Project, 1)
            if not project:
                session.add(User(id=1, telegram_id=42, telegram_onboarded=True))
                await session.flush()
                project = Project(id=1, owner_id=1, name="Demo", status="awaiting_approval",
                                  autonomy_mode="step_by_step", workspace_path=str(workspace),
                                  plan_content="Plan", auto_commit=False)
                project.plan_digest = engine.plan_digest(project)
                session.add(project)
                await session.flush()
                session.add(AgentConfig(project_id=1, name="agent", provider="api", model="dummy",
                                        tested_at=utc_now()))
                await session.commit()
                await session.refresh(project)
            pipe.send((ports, project.plan_digest, project.agents_revision, project.status))
        while True:
            while not pipe.poll():
                await asyncio.sleep(.01)
            item = pipe.recv()
            if item == "stop":
                service.should_exit = True
                return
            if item == "state":
                async with main.async_session_factory() as session:
                    row = await session.get(TelegramProjectAction, "12345:4")
                    pipe.send(((await session.get(Project, 1)).status, row.result if row else None))
                continue
            await dp.feed_update(bot, Update.model_validate(item, context={"bot": bot}))
            await asyncio.gather(*tuple(engine.replies))
            pipe.send("handled")

    async def checked_poll(bot, dp):
        try:
            await poll(bot, dp)
        except Exception:
            import traceback
            pipe.send(traceback.format_exc())
            service.should_exit = True
            raise

    main.poll_telegram = checked_poll
    with socket.create_server(("127.0.0.1", 0)) as api, socket.create_server(("127.0.0.1", 0)) as public:
        ports = api.getsockname()[1], public.getsockname()[1]
        service = uvicorn.Server(uvicorn.Config(combined.combined_app(ports[1]), log_level="warning"))
        service.run(sockets=[api, public])


def worker(pipe, url):
    with connect(url, additional_headers={"Authorization": "Bearer worker"}, proxy=None) as ws:
        ws.send(json.dumps({"node": "pc", "agents": ["agent"]}))
        job = json.loads(ws.recv(timeout=15))
        assert job["operation"] == "execute" and job["project_id"] == 1
        ws.send(json.dumps({"type": "approval", "command": "echo test", "id": job["id"]}))
        answer = json.loads(ws.recv(timeout=15))
        assert answer == {"id": job["id"], "type": "approval_result", "approved": True}
        ws.send(json.dumps({"id": job["id"], "status": "success", "tokens": 0, "message": "done"}))
        pipe.send(answer["approved"])


@contextmanager
def process(target, *args):
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    proc = ctx.Process(target=target, args=(child, *args))
    proc.start()
    child.close()
    try:
        yield parent
        proc.join(15)
        assert proc.exitcode == 0
    finally:
        if proc.is_alive():
            proc.terminate()
            proc.join(10)
        parent.close()


def receive(pipe):
    assert pipe.poll(30), "Timed out waiting for child process"
    value = pipe.recv()
    if isinstance(value, str) and value.startswith("Traceback"):
        raise AssertionError(value)
    return value


def telegram(pipe, number, data):
    sender = {"id": 42, "is_bot": False, "first_name": "Test"}
    message = {"message_id": number, "date": 1700000000, "chat": {"id": 42, "type": "private"}}
    if data.startswith("/start"):
        update = {"message": {**message, "from": sender, "text": data}}
    else:
        update = {"callback_query": {"from": sender, "id": str(number), "chat_instance": "test",
                                     "message": message, "data": data}}
    pipe.send({"update_id": number, **update})
    assert receive(pipe) == "handled"


def test_owner_worker_and_telegram(tmp_path):
    actions = "/api/projects/1/actions"
    with process(owner, tmp_path) as pipe:
        (api, public), digest, revision, status = receive(pipe)
        with httpx.Client(base_url=f"http://127.0.0.1:{api}", trust_env=False) as desktop, \
                httpx.Client(base_url=f"http://127.0.0.1:{public}", trust_env=False) as relay:
            assert relay.get("/health", headers={"Host": f"localhost:{api}"}).status_code == 404
            ticket = {"key": "k" * 43, "code": "c" * 43, "action": "auth"}
            assert relay.post("/relay/telegram/start", json=ticket).json()["username"] == "testbot"
            telegram(pipe, 1, "/start auth_" + ticket["code"])
            assert relay.post("/relay/telegram/poll", json={"key": ticket["key"]}).json()["status"] == "approved"
            assert relay.post("/relay/telegram/recovery", headers={"Authorization": "Bearer test"},
                              json={"telegram_id": 42, "event": "restart"}).is_success
            login = relay.post("/relay/api/auth/telegram/login/start").json()
            telegram(pipe, 3, "/start " + login["deep_link"].split("start=")[1])
            tokens = relay.post("/relay/api/auth/telegram/login/poll", json={"key": login["key"]}).json()
            assert tokens["status"] == "authorized" and tokens["refresh_token"]
            headers = {"Authorization": "Bearer " + tokens["access_token"]}
            desktop.headers.update(headers)
            with connect(f"ws://127.0.0.1:{api}/ws/1", additional_headers=headers, proxy=None) as events:
                assert json.loads(events.recv(timeout=5))["status"] == status == "awaiting_approval"
                response = desktop.post(actions, json={"action": "approve", "plan_digest": digest,
                                                       "agents_revision": revision})
                assert response.json() == {"status": "running"}
                assert receive(pipe) == "started"
                assert json.loads(events.recv(timeout=5))["status"] == "running"
                with process(worker, f"ws://127.0.0.1:{public}/ws/workers") as pc:
                    request = json.loads(events.recv(timeout=15))
                    assert request["type"] == "approval"
                    key = request["id"]
                    telegram(pipe, 2, f"permit:{key}:1")
                    assert receive(pc) is True
                    assert receive(pipe) == "done"
                    assert desktop.post(f"/api/projects/1/approvals/{key}", json={"approved": False}).status_code == 409
                    assert json.loads(events.recv(timeout=5))["type"] == "approval_closed"
                telegram(pipe, 4, "project_action:1:pause")
                assert json.loads(events.recv(timeout=5))["status"] == "paused"
                pipe.send("state")
                assert receive(pipe) == ("paused", "paused")
                assert desktop.post(actions, json={"action": "resume"}).json() == {"status": "running"}
                assert receive(pipe) == "started"
        pipe.send("stop")

    with process(owner, tmp_path) as pipe:
        startup = [receive(pipe), receive(pipe)]
        assert "started" in startup
        startup.remove("started")
        assert startup[0][-1] == "running"
        telegram(pipe, 4, "project_action:1:pause")
        telegram(pipe, 2, f"permit:{key}:1")
        pipe.send("state")
        assert receive(pipe) == ("running", "paused")
        telegram(pipe, 5, "project_action:1:pause")
        pipe.send("state")
        assert receive(pipe)[0] == "paused"
        pipe.send("stop")

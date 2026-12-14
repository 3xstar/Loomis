"""History pagination and the desktop subscription handshake, entirely offline."""

import asyncio
import os
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from starlette.responses import JSONResponse

from backend.api import projects
from backend.database.db import async_session_factory, get_session
from backend.database.models import AgentConfig, AgentMessage, Project, User


def message(index, channel="team_chat", agent_id=None):
    return AgentMessage(id=index, project_id=1, channel=channel, agent_id=agent_id,
                        sender_name="User", target_name="all", content="x" * 200,
                        created_at=datetime(2026, 1, 1))


def test_history_snapshot_and_visibility(monkeypatch):
    broadcast = AsyncMock()
    monkeypatch.setattr(projects.manager, "broadcast", broadcast)

    async def check():
        async with async_session_factory() as session:
            session.add(User(id=1))
            await session.flush()
            project = Project(id=1, name="test", owner_id=1)
            session.add(project)
            await session.flush()
            session.add(AgentConfig(id=1, project_id=1, provider="mock", model="mock", name="A"))
            await session.flush()
            first = message(1, agent_id=1)
            first.step_title = "Выполнение шага разработки"
            session.add(first)
            session.add_all(message(i) for i in range(2, 1001))
            await session.commit()

            async def history(channel="team_chat", **params):
                return await projects.project_history(project, session, compact=True, channel=channel, **params)

            def ids(page):
                return [row["id"] for row in page["messages"]]

            await session.refresh(project)
            app = FastAPI()
            app.include_router(projects.router)
            app.dependency_overrides[projects.owned_project] = lambda: project
            app.dependency_overrides[get_session] = lambda: session
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                path = "/api/projects/1/history?compact=true&channel=team_chat"
                for invalid in ("limit=101", "limit=0", "after_id=-1"):
                    assert (await client.get(f"{path}&{invalid}")).status_code == 422
                assert ids((await client.get(f"{path}&limit=2")).json()) == [999, 1000]
            old = await projects.project_history(project, session)
            latest = await history()
            assert old["task_logs"] == [] and len(old["messages"]) == 1000
            assert old["messages"][0]["message"] == old["messages"][0]["content"]
            assert latest["completed_agent_ids"] == [1]
            assert ids(latest) == list(range(901, 1001)) and latest["has_more"]
            assert "task_logs" not in latest
            assert not {"type", "message"}.intersection(latest["messages"][0])
            assert len(JSONResponse(latest).body) < len(JSONResponse(old).body) / 10
            assert ids(await history(before_id=901, limit=2)) == [899, 900]
            with pytest.raises(HTTPException):
                await history(before_id=5, after_id=1)

            session.add_all([message(1001, "terminal", 1), message(1002), message(1003)])
            await session.commit()
            gap = await history(after_id=latest["snapshot_id"], limit=1)
            assert ids(gap) == [1002] and gap["has_more"]
            assert gap["history_version"] == latest["history_version"]
            session.add(message(1004))
            await session.commit()
            tail = await history(after_id=1002, snapshot_id=gap["snapshot_id"])
            assert ids(tail) == [1003] and not tail["has_more"]
            assert ids(await history("terminal", agent_id=1)) == [1001]
            await projects.clear_view(project, projects.ClearView(channel="terminal", agent_id=1), session)
            cleared = await history("terminal")
            assert not ids(cleared) and cleared["history_version"] != gap["history_version"]
            broadcast.assert_awaited_once()
            project.history_state = {"agent_messages": [[1, 1], [999, 1003]]}
            await session.commit()
            rollback = await history(limit=3)
            assert ids(rollback) == [997, 998, 1004]
            assert rollback["history_version"] != cleared["history_version"]
            assert rollback["completed_agent_ids"] == []
            assert ids(await projects.project_history(project, session)) == list(range(2, 999)) + [1004]

            # The other channel shares the ID space. Only the fixture defines adjacency.
            expected = list(range(1005, 21005, 2))
            session.add_all(message(i) for i in expected[:-1])
            completed = message(expected[-1], agent_id=1)
            completed.step_title = first.step_title
            session.add(completed)
            session.add_all(message(i, "terminal", 1) for i in range(1006, 21006, 200))
            await session.commit()
            page = await history(after_id=1004, include_completed=True)
            assert page["completed_agent_ids"] == [1]
            snapshot = page["snapshot_id"]
            for start in range(0, len(expected), 100):
                if start:
                    page = await history(after_id=ids(page)[-1], snapshot_id=snapshot)
                assert ids(page) == expected[start:start + 100]
                assert page["has_more"] == (start + 100 < len(expected))
            before = snapshot + 1
            for end in range(len(expected), 0, -100):
                page = await history(before_id=before, snapshot_id=snapshot)
                assert ids(page) == expected[end - 100:end]
                before = ids(page)[0]

    asyncio.run(check())


def test_desktop_subscription_and_window(tmp_path, monkeypatch):
    required = "PLAYWRIGHT_BROWSERS_PATH" in os.environ
    if required:
        import playwright.sync_api as playwright
    else:
        playwright = pytest.importorskip("playwright.sync_api")
    source = (Path(__file__).parents[1] / "desktop/ui/app.js").read_text(encoding="utf8")

    def section(start, end):
        pos = source.index(start)
        return source[pos:source.index(end, pos)]

    monkeypatch.chdir(tmp_path)
    with playwright.sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(env={**os.environ, "CHROME_LOG_FILE": str(tmp_path / "debug.log")})
        except playwright.Error as error:
            if not required and "Executable doesn't exist" in str(error):
                pytest.skip("Chromium unavailable")
            raise
        page = browser.new_page()
        page.set_content('<div id="team" style="height:400px;overflow:auto"></div><div id="terminal"></div>'
                         '<span id="terminal-count"></span><button id="clear-terminal"></button>')
        page.add_script_tag(content="""
            const byId = id => document.getElementById(id);
            const element = (tag, cls, text) => Object.assign(document.createElement(tag),
              {className: cls, textContent: text});
            const streams = {team:new Map(), terminal:new Map()}, deletedAgents = new Set();
            const historyPages = new Map(), project = {id:1}, token = 'test';
            let view = 'team';
            let selection = 1, projectHistoryLoaded, socket, frame, terminalAgent, refreshInFlight = false;
            const sameSession = () => true, accessExpiresAt = () => Infinity, loadAgents = async () => {};
            const syncProjectTyping = () => {}, updateAgentLights = () => {}, showRecoveryNotice = () => {};
            const recoverTeamComposer = async () => {}, refreshGuidance = async () => {};
            const notify = message => {throw Error(message)};
            const messageNode = event => {
              const node = element('article', '', event.id);
              node.style.height = '40px';
              return node;
            };
            class WebSocket {}
            const calls = [], pending = [];
            const api = url => {
              if (!url.includes('/history')) return Promise.resolve([]);
              calls.push(Object.fromEntries(new URLSearchParams(url.split('?')[1])));
              return new Promise(resolve => pending.push(resolve));
            };
            const eventFor = id => ({type:'team_chat', id});
            const respond = (first, last, snapshot, more=false, version='a') => pending.shift()({
              messages:Array.from({length:last-first+1}, (_,i) => eventFor(first+i)),
              snapshot_id:snapshot, has_more:more, history_version:version, completed_agent_ids:[7]
            });
            const ids = () => streams.team.get(0).map(item => item.event.id);
            const live = id => socket.onmessage({data:JSON.stringify(eventFor(id))});
        """ + section("function historyPage(", "function emptyChatPlaceholder")
            + section("function isChatAtBottom", "function renderTypingIndicator")
            + section("function receiveMessage", "function renderTerminalTabs")
            + section("const agentsWithCompletedSteps", "let clearPageTransition"))
        page.evaluate("window.ready = subscribeHistory(1, 1); socket.onopen(); live(1000); live(1001)")
        assert page.evaluate("calls.length") == 1
        page.evaluate("respond(901,1000,1000,true); ready")
        assert page.evaluate("ids()") == list(range(901, 1002))
        assert page.evaluate("agentsWithCompletedSteps.has(7)")
        top = page.evaluate("team.scrollTop=0; team.querySelector('article').getBoundingClientRect().top")
        page.evaluate("team.firstChild.click(); live(1002); respond(801,900,1000,true)")
        assert page.evaluate("team.querySelectorAll('article').length") == 200
        assert page.evaluate("team.querySelectorAll('article')[100].getBoundingClientRect().top") == top
        assert page.evaluate("ids().at(-1)") == 1002
        page.evaluate("connect(1,1,true); socket.onopen(); live(1202); respond(1001,1100,1201,true)")
        assert page.evaluate("calls.at(-1).after_id") == "1100"
        assert page.evaluate("calls.at(-1).snapshot_id") == "1201"
        page.evaluate("respond(1101,1200,1201,true)")
        page.evaluate("respond(1201,1201,1201)")
        assert page.evaluate("ids()") == list(range(801, 1203))
        assert page.evaluate("team.querySelectorAll('article')[100].getBoundingClientRect().top") == top
        page.evaluate("team.querySelector('.history-newer').click()")
        assert page.evaluate("team.querySelector('article').textContent") == "901"
        page.evaluate("void loadHistory(1,1); selection++; respond(10,20,20)")
        assert page.evaluate("ids().at(-1)") == 1202
        page.evaluate("void subscribeHistory(2,2)")
        page.wait_for_function("pending.length === 1", timeout=3000)
        page.evaluate("respond(21,22,22)")
        assert page.evaluate("ids()") == [21, 22]
        page.evaluate("socket.onopen(); respond(23,24,24,false,'b')")
        assert "after_id" not in page.evaluate("calls.at(-1)")
        page.evaluate("respond(24,24,24,false,'b')")
        assert page.evaluate("ids()") == [24]
        page.evaluate("view='terminal'; terminalAgent=7; refreshStream(view)")
        assert page.evaluate("calls.at(-1).agent_id") == "7"
        page.evaluate("terminalAgent=8; refreshStream(view)")
        assert page.evaluate("calls.at(-1).agent_id") == "8"
        page.evaluate("""window.replyTerminal = agent_id => pending.shift()({
            messages:[{id:agent_id, channel:'terminal', agent_id}], snapshot_id:24,
            history_version:'b', has_more:false
        }); replyTerminal(7)""")
        assert page.evaluate("terminal.textContent") == ""
        page.evaluate("replyTerminal(8)")
        assert page.evaluate("terminal.textContent") == "8"
        page.evaluate("terminalAgent=7; refreshStream(view)")
        assert page.evaluate("terminal.textContent") == "7"
        assert page.evaluate("pending.length") == 0
        browser.close()

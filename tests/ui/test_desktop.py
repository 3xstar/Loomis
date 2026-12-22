"""Exercise the shipped desktop assets without a backend or external network.

Windows setup: python -m playwright install chromium
"""

from hashlib import sha256
import json
import time
import os
from collections import Counter
from contextlib import chdir
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
from playwright.sync_api import Error, expect, sync_playwright


# Use the desktop loopback origin so browser features that require a secure context are available.
ORIGIN = "http://127.0.0.1"
ASSETS = Path(__file__).resolve().parents[2] / "desktop" / "ui"
PROJECTS = [
    {"id": project_id, "name": name, "status": "ready_to_plan", "team_editable": False}
    for project_id, name in [(1, "Project A"), (2, "Project B")]
]


def message(number, text=None):
    return {
        "id": number,
        "type": "team_chat",
        "channel": "team_chat",
        "sender_name": "Agent",
        "content": text or f"Message {number:04}",
        "created_at": "2026-01-01T00:00:00Z",
    }


@pytest.fixture(scope="module")
def browser(tmp_path_factory):
    log = tmp_path_factory.mktemp("chromium") / "debug.log"
    with chdir(log.parent), sync_playwright() as playwright:
        try:
            instance = playwright.chromium.launch(env={**os.environ, "CHROME_LOG_FILE": str(log)})
        except Error as exc:
            # The general suite can run without optional browser binaries.
            # An explicit browser path makes the browser required in the UI job.
            if "Executable doesn't exist at " in str(exc) and "PLAYWRIGHT_BROWSERS_PATH" not in os.environ:
                pytest.skip("Install Chromium with python -m playwright install chromium")
            raise
        try:
            yield instance
        finally:
            instance.close()


# Browser tests have no server or database. Override the backend fixture here.
@pytest.fixture
def isolated_database():
    pass


class Desktop:
    def __init__(self, page, language, scale):
        self.page = page
        self.language = language
        self.errors = []
        self.unexpected = []
        self.requests = Counter()
        self.sockets = {}
        self.hold = set()
        self.immediate = {}
        self.pending = {}
        self.spec_drafts = {}
        self.chat_drafts = {}
        self.local_attachment_outbox = False
        self.approvals = []
        self.history = {1: [message(n) for n in range(1, 1001)], 2: [message(2001, "B baseline")]}
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.route("**/*", self.http)
        page.route_web_socket("**/*", self.websocket)
        page.add_init_script(
            f"""
            localStorage.setItem('loomis-token', 'test-access');
            localStorage.setItem('loomis-refresh-token', 'test-refresh');
            localStorage.setItem('loomis-project:1', '1');
            localStorage.setItem('loomis-interface-scale', '{scale}');
            """
        )

    def websocket(self, socket):
        url = urlsplit(socket.url)
        if url.netloc != "127.0.0.1" or url.path not in ("/ws/1", "/ws/2"):
            self.unexpected.append(socket.url)
            socket.close()
            return
        self.sockets.setdefault(int(url.path[-1]), []).append(socket)

    def http(self, route):
        url = urlsplit(route.request.url)
        if url.scheme != "http" or url.netloc != "127.0.0.1":
            self.unexpected.append(route.request.url)
            route.abort()
            return
        if not url.path.startswith("/api/"):
            path = (ASSETS / (url.path.removeprefix("/static/").lstrip("/") or "index.html")).resolve()
            if path.is_relative_to(ASSETS) and path.is_file():
                if path.suffix == ".webm":
                    # Starlette supports byte ranges. Chromium only enables
                    # seeking in a network stream with a seekable response.
                    data = path.read_bytes()
                    headers = {"Accept-Ranges": "bytes", "Content-Type": "video/webm"}
                    requested = route.request.headers.get("range")
                    if requested:
                        first, _, last = requested.removeprefix("bytes=").partition("-")
                        start, end = int(first), min(int(last or len(data) - 1), len(data) - 1)
                        headers["Content-Range"] = f"bytes {start}-{end}/{len(data)}"
                        return route.fulfill(status=206, headers=headers, body=data[start:end + 1])
                    return route.fulfill(headers=headers, body=data)
                route.fulfill(path=path)
            else:
                self.unexpected.append(url.path)
                route.abort()
            return
        path = url.path.removeprefix("/api/")
        self.requests[path] += 1
        assert route.request.headers["authorization"] == "Bearer test-access"
        if path in self.immediate:
            route.fulfill(json=self.immediate.pop(path))
            return
        if path in self.hold:
            self.hold.remove(path)
            self.pending[path] = route
            return
        responses = {
            "auth/me": {"id": 1, "language": self.language, "username": "Test"},
            "auth/logout": {},
            "hub/models": [],
            "hub/leaderboard": [],
            "projects": PROJECTS,
            "projects/dashboard-usage": {"total_tokens": 0},
        }
        if path in responses:
            if path == "auth/logout":
                assert route.request.post_data_json == {"refresh_token": "test-refresh"}
            route.fulfill(json=responses[path])
            return

        for project in PROJECTS:
            prefix = f"projects/{project['id']}"
            if path == prefix:
                route.fulfill(json=project)
                return
            if path == prefix + "/agents":
                route.fulfill(json=[{"id": project["id"], "name": "Agent", "enabled": True}])
                return
            if path == prefix + "/spec-draft":
                item = self.spec_drafts.get(project["id"], {"version": 0, "text": "", "note": "", "edit": None})
                if route.request.method == "PUT":
                    payload = route.request.post_data_json
                    assert payload["version"] == item["version"]
                    item = {**payload, "version": payload["version"] + 1}
                    self.spec_drafts[project["id"]] = item
                route.fulfill(json=item)
                return
            if path == prefix + "/chat/draft":
                item = self.chat_drafts.get(project["id"], {"version": 0, "text": "", "delivery": None})
                if route.request.method == "PUT":
                    payload = route.request.post_data_json
                    assert payload["version"] == item["version"]
                    item = {**payload, "version": payload["version"] + 1}
                    self.chat_drafts[project["id"]] = item
                elif self.local_attachment_outbox:
                    item = {**item, "local_attachment_outbox": True}
                route.fulfill(json=item)
                return
            if path == prefix + "/guidance":
                route.fulfill(json={"scope": None, "items": []})
                return
            if path == prefix + "/approvals":
                route.fulfill(json=self.approvals)
                return
            if path == prefix + "/history":
                route.fulfill(json=self.snapshot(project["id"], parse_qs(url.query)))
                return
        self.unexpected.append(path)
        route.fulfill(status=404, json={"detail": f"Unstubbed request: {path}"})

    def snapshot(self, project_id, query=None):
        query = query or {}
        history = self.history[project_id]
        snapshot = int(query.get("snapshot_id", [history[-1]["id"]])[0])
        before = int(query.get("before_id", [snapshot + 1])[0])
        after = int(query.get("after_id", [0])[0])
        limit = int(query.get("limit", [100])[0])
        assert 1 <= limit <= 100
        matches = [item for item in history if after < item["id"] < before and item["id"] <= snapshot]
        return {
            "messages": matches[:limit] if after else matches[-limit:],
            "snapshot_id": snapshot,
            "history_version": 0,
            "completed_agent_ids": [],
            "has_more": len(matches) > limit,
        }

    def start(self, held=None):
        if held:
            self.hold.add(held)
        self.page.goto(ORIGIN)
        expect(self.page.get_by_role("button", name="Project A", exact=True)).to_have_attribute("aria-current", "true")

    def select(self, name):
        button = self.page.get_by_role("button", name=f"Project {name}", exact=True)
        button.click()
        expect(button).to_have_attribute("aria-current", "true")

    def received(self, text):
        return self.page.locator("#team article").get_by_text(text, exact=True)

    def release(self, path, payload, status=200):
        # The request event may be delivered before the route callback enters the hold map.
        deadline = time.monotonic() + 3
        while path not in self.pending and time.monotonic() < deadline:
            self.page.wait_for_timeout(20)
        assert path in self.pending, f"No held request for {path}"
        self.pending.pop(path).fulfill(status=status, json=payload)


@pytest.fixture
def desktop(browser):
    instances = []

    def create(width=1280, height=820, language="en", scale=100, motion="reduce"):
        context = browser.new_context(
            viewport={"width": width, "height": height},
            reduced_motion=motion,
            service_workers="block",
        )
        instance = Desktop(context.new_page(), language, scale)
        instances.append((context, instance))
        return instance

    yield create
    for context, instance in instances:
        context.close()
        assert not instance.errors
        assert not instance.unexpected


@pytest.mark.parametrize("width,height", [(1280, 820), (820, 620)])
@pytest.mark.parametrize("language", ["ru", "en"])
@pytest.mark.parametrize("scale", [100, 125])
def test_desktop_layout(desktop, width, height, language, scale):
    app = desktop(width, height, language, scale)
    app.start()
    page = app.page
    expect(app.received("Message 1000")).to_have_count(1)
    expect(page.locator("html")).to_have_attribute("lang", language)
    expect(page.locator("#interface-scale")).to_have_attribute("aria-valuetext", f"{scale}%")
    applied_scale = page.locator("html").evaluate("el => getComputedStyle(el).getPropertyValue('--ui-scale')")
    assert float(applied_scale) == scale / 100
    expect(page.get_by_role("log", name={"ru": "Общий чат ИИ", "en": "AI team chat"}[language])).to_be_visible()
    assert app.requests["projects/1/history"] == 1
    assert page.evaluate("matchMedia('(prefers-reduced-motion: reduce)').matches")
    assert page.locator("#team").evaluate("el => el.scrollHeight - el.clientHeight - el.scrollTop") <= 2
    send = page.locator("#send-button").bounding_box()
    assert send and 0 <= send["x"] < send["x"] + send["width"] <= width
    assert 0 <= send["y"] < send["y"] + send["height"] <= height
    app.select("B")
    expect(app.received("B baseline")).to_have_count(1)
    assert not page.locator("#project-work-area").evaluate("el => el.classList.contains('project-tab-switch')")


def visible_action_line(locator, index=0):
    return locator.evaluate("""(el, index) => {
        const range = document.createRange();
        range.selectNodeContents(el);
        const line = [...range.getClientRects()].at(index);
        if (!line) return 0;
        let top = Math.max(0, line.top);
        let bottom = Math.min(innerHeight, line.bottom);
        let left = Math.max(0, line.left);
        let right = Math.min(innerWidth, line.right);
        for (let node = el; node; node = node.parentElement) {
            const style = getComputedStyle(node);
            const rect = node.getBoundingClientRect();
            if (style.overflowY !== "visible") {
                top = Math.max(top, rect.top);
                bottom = Math.min(bottom, rect.bottom);
            }
            if (style.overflowX !== "visible") {
                left = Math.max(left, rect.left);
                right = Math.min(right, rect.right);
            }
        }
        return right > left ? Math.max(0, bottom - top) / line.height : 0;
    }""", index)


@pytest.mark.parametrize("scale", [100, 125])
@pytest.mark.parametrize("count", [1, 3])
@pytest.mark.parametrize("language", ["ru", "en"])
def test_approval_action_visible_and_keyboard_accessible(desktop, scale, count, language):
    app = desktop(820, 620, language, scale)
    page = app.page
    command = "Launch the requested local verification.\n" + "Detailed explanation. " * 100 + "\nEnd of action."
    app.approvals = [
        {"id": f"decision-{n}", "kind": "step", "command": command, "agent_name": "Astra",
         "expires_at": "2099-01-01T00:00:00Z"}
        for n in range(count)
    ]
    app.start()
    cards = page.locator("#command-approvals [data-approval-id]")
    expect(cards).to_have_count(count)
    card = cards.first
    action = card.locator(".approval-command")
    show, collapse, allow, decline = {
        "ru": ("Показать полный текст", "Свернуть текст", "Разрешить", "Отклонить"),
        "en": ("Show full text", "Collapse text", "Allow", "Decline"),
    }[language]
    disclosure = card.get_by_role("button", name=show, exact=True)
    buttons = card.locator(".spec-buttons button")
    expect(card.get_by_text("Astra", exact=True)).to_be_visible()
    expect(card.locator("time")).to_have_attribute("datetime", app.approvals[0]["expires_at"])
    assert visible_action_line(action) >= 0.9
    assert visible_action_line(action, -1) == 0
    for button in buttons.all():
        expect(button).to_be_in_viewport(ratio=1)
    disclosure.focus()
    page.keyboard.press("Enter")
    disclosure = card.get_by_role("button", name=collapse, exact=True)
    expect(disclosure).to_be_focused()
    expect(disclosure).to_have_attribute("aria-expanded", "true")
    assert action.text_content() == command
    assert visible_action_line(action) >= 0.9
    for button in buttons.all():
        expect(button).to_be_in_viewport(ratio=1)
    page.keyboard.press("Tab")
    expect(card.get_by_role("region")).to_be_focused()
    page.keyboard.press("Control+End")
    page.wait_for_function("""() => {
        const region = document.activeElement;
        return region.scrollTop > 0 && region.scrollHeight - region.clientHeight - region.scrollTop <= 1;
    }""")
    assert visible_action_line(action, -1) >= 0.9

    with page.expect_response("**/api/projects/1/approvals", timeout=10_000):
        app.sockets[1][-1].close(code=1011)
    expect(cards).to_have_count(count)
    expect(disclosure).to_have_attribute("aria-expanded", "true")
    expect(card.get_by_role("region")).to_be_focused()
    page.keyboard.press("Shift+Tab")
    expect(disclosure).to_be_focused()
    page.keyboard.press("Space")
    expect(card.get_by_role("button", name=show, exact=True)).to_have_attribute("aria-expanded", "false")
    assert visible_action_line(action) >= 0.9

    for n in range(count):
        path = f"projects/1/approvals/decision-{n}"
        current = cards.first
        if n == 0:
            page.keyboard.press("Tab")
        expect(current.get_by_role("button", name=allow, exact=True)).to_be_focused()
        assert visible_action_line(current.locator(".approval-command")) >= 0.9
        if n % 2:
            page.keyboard.press("Tab")
            expect(current.get_by_role("button", name=decline, exact=True)).to_be_focused()
        app.immediate[path] = {}
        with page.expect_response(f"**/api/{path}") as submitted:
            page.keyboard.press("Enter")
        assert submitted.value.status == 200
        assert submitted.value.request.post_data_json == {"approved": n % 2 == 0}
        assert app.requests[path] == 1
        expect(cards).to_have_count(count - n - 1)
    expect(page.get_by_role("button", name="Project A", exact=True)).to_be_focused()


def test_history_socket_order_paging_and_reconnect(desktop):
    app = desktop()
    page = app.page
    path = "projects/1/history"
    approval = {"id": "decision-1", "kind": "step", "command": "Approve test step"}
    stale_approval = {**approval, "id": "decision-2", "command": "Approve another step"}
    app.approvals = [approval, stale_approval]
    with page.expect_request(f"**/api/{path}?*"):
        app.start(held=path)
    expect(page.locator('[data-approval-id="decision-1"]')).to_be_visible()
    socket = app.sockets[1][0]
    socket.send(json.dumps(message(1000)))
    socket.send(json.dumps(message(1001)))
    app.release(path, app.snapshot(1))
    expect(app.received("Message 1001")).to_have_count(1)
    expect(app.received("Message 1000")).to_have_count(1)
    socket.send(json.dumps(message(1001)))
    socket.send(json.dumps(message(1002)))
    expect(app.received("Message 1002")).to_have_count(1)
    expect(app.received("Message 1001")).to_have_count(1)
    assert app.requests[path] == 1
    assert page.locator("#team").evaluate("el => el.scrollHeight - el.clientHeight - el.scrollTop") <= 2

    app.history[1].extend([message(1001), message(1002)])
    # Walk the real history controls through all 1000 records and the live tail.
    bodies = page.locator("#team article .message-body")
    seen = set(bodies.all_text_contents())
    for number in range(801, 0, -100):
        page.locator("#team .history-older").click()
        expect(app.received(f"Message {number:04}")).to_have_count(1)
        texts = bodies.all_text_contents()
        assert len(texts) == len(set(texts)) <= 200
        seen.update(texts)
    assert seen == {f"Message {number:04}" for number in range(1, 1003)}

    pane = page.locator("#team")
    position = """el => {
        const top = el.getBoundingClientRect().top;
        const first = [...el.querySelectorAll('article')]
            .find(node => node.getBoundingClientRect().bottom > top);
        return {scrollTop: el.scrollTop, text: first.textContent};
    }"""
    pane.evaluate("el => el.scrollTop = 300")
    before = pane.evaluate(position)
    approvals_path = "projects/1/approvals"
    app.hold.add(approvals_path)
    app.history[1].append(message(1003))
    with page.expect_request(f"**/api/{approvals_path}", timeout=10_000):
        socket.close(code=1011)
    assert len(app.sockets[1]) == 2
    app.sockets[1][-1].send(json.dumps({"type": "approval_closed", "id": "decision-2"}))
    expect(page.locator('[data-approval-id="decision-2"]')).to_have_count(0)
    # Decision 1 was closed offline. Decision 2 closed while the snapshot was in flight.
    app.release(approvals_path, [stale_approval])
    expect(page.locator("#command-approvals [data-approval-id]")).to_have_count(0)
    assert pane.evaluate(position) == before
    while page.locator("#team .history-newer").count():
        page.locator("#team .history-newer").click()
        page.wait_for_function("() => !historyPages.get(0).pending")
    expect(app.received("Message 1003")).to_have_count(1)


def test_large_history_disconnect(desktop):
    app = desktop()
    page = app.page
    path = "projects/1/history"
    app.start()
    expect(app.received("Message 1000")).to_have_count(1)
    page.evaluate("team.scrollTop = 300")
    expected = list(range(901, 11002))
    app.history[1].extend(message(i) for i in range(1001, 11001))
    app.hold.add(path)
    initial = app.requests[path]
    with page.expect_request(f"**/api/{path}?*", timeout=10000) as reconnect:
        app.sockets[1][-1].close(code=1011)
    query = parse_qs(urlsplit(reconnect.value.url).query)
    page.wait_for_function("() => historyPages.get(0).pending")
    response = app.snapshot(1, query)
    app.history[1].append(message(11001))
    socket = app.sockets[1][-1]
    for i in (1010, 11000, 11001, 11001):
        socket.send(json.dumps(message(i)))
    app.hold.add(path)
    with page.expect_request(f"**/api/{path}?*") as second:
        app.release(path, response)
    expect(app.received("Message 1100")).to_have_count(1)
    assert page.evaluate("team.scrollTop") == 300
    for i in range(1101, 1221):
        socket.send(json.dumps(message(i)))
    page.wait_for_function("() => historyPages.get(0).pending.overflow")
    assert page.evaluate("historyPages.get(0).pending.live.size") <= 100
    app.release(path, app.snapshot(1, parse_qs(urlsplit(second.value.url).query)))
    idle = "() => !historyPages.get(0).pending"
    page.wait_for_function(idle, timeout=30000)
    sample = """() => [streams.team.get(0).length, team.querySelectorAll('article').length]"""
    stored, articles = page.evaluate(sample)
    print("reconnect", stored, articles, app.requests[path] - initial)
    assert stored <= 500 and articles <= 200 and app.requests[path] - initial <= 4
    assert page.evaluate("team.scrollTop") == 300
    seen = []
    for _ in range(105):
        ids = page.evaluate("""() => Array.from(team.querySelectorAll('article .message-body'),
            node => Number(node.textContent.split(' ')[1]))""")
        assert ids == expected[ids[0]-901:ids[0]-901+len(ids)]
        seen.extend(i for i in ids if not seen or i > seen[-1])
        if not page.locator("#team .history-newer").count():
            break
        page.evaluate("team.querySelector('.history-newer').click()")
        page.wait_for_function(idle)
        size, count = page.evaluate(sample)
        stored, articles = max(size, stored), max(count, articles)
    print("with traversal", stored, articles, app.requests[path] - initial)
    assert seen == expected
    assert stored <= 500 and articles <= 200
    assert app.requests[path] - initial <= 101
    # Reverse through evicted pages, including the history before the disconnect.
    oldest = expected[-1]
    for _ in range(112):
        ids = page.evaluate("""() => historyPages.get(0).rendered.map(item => item.event.id)""")
        assert ids == list(range(ids[0], ids[-1] + 1))
        assert ids[0] <= oldest <= ids[-1] + 1
        oldest = ids[0]
        if not page.locator("#team .history-older").count():
            break
        page.evaluate("team.querySelector('.history-older').click()")
        page.wait_for_function(idle)
        size, count = page.evaluate(sample)
        assert size <= 500 and count <= 200
    assert oldest == 1


def test_project_drafts_send_failure_late_response_and_logout(desktop):
    app = desktop(motion="no-preference")
    page = app.page
    app.start()
    expect(app.received("Message 1000")).to_have_count(1)
    composer = page.locator("#message-input")
    send = page.locator("#send-button")
    chat = "projects/1/chat"
    composer.fill("A draft")
    app.hold.add(chat)
    with page.expect_request(f"**/api/{chat}") as submitted:
        send.click()
    assert submitted.value.post_data_json["question"] == "A draft"
    assert UUID(submitted.value.post_data_json["request_id"]).version == 4
    app.release(chat, {"detail": "Simulated send failure"}, status=422)
    expect(page.locator("#toasts")).to_contain_text("Simulated send failure")
    expect(composer).to_have_value("A draft")
    expect(send).to_be_enabled()

    app.hold.add(chat)
    with page.expect_request(f"**/api/{chat}"):
        send.click()
    app.select("B")
    expect(app.received("B baseline")).to_have_count(1)
    composer.fill("B draft")
    app.select("A")
    expect(app.received("Message 1000")).to_have_count(1)
    expect(composer).to_have_value("A draft")
    expect(send).to_be_disabled()
    app.release(chat, {"status": "running"})
    expect(composer).to_have_value("")
    expect(send).to_be_enabled()
    expect(app.received("B baseline")).to_have_count(0)
    assert app.requests["projects/1/history"] == 2
    assert app.requests["projects/2/history"] == 1
    app.select("B")
    expect(composer).to_have_value("B draft")

    chat = "projects/2/chat"
    app.hold.add(chat)
    with page.expect_request(f"**/api/{chat}"):
        send.click()
    page.locator("#logout-button").click()
    page.locator("#logout-confirm").click()
    expect(page.locator("#auth-screen")).to_be_visible()
    with page.expect_response(f"**/api/{chat}"):
        app.release(chat, {"detail": "Late session error"}, status=503)
    expect(page.locator("#project-list [aria-current=true]")).to_have_count(0)
    expect(page.locator("#team article")).to_have_count(0)
    expect(page.get_by_text("Late session error", exact=True)).to_have_count(0)
    assert page.evaluate("['loomis-token', 'loomis-refresh-token'].map(key => localStorage.getItem(key))") == [None, None]
    assert app.requests["auth/logout"] == 1


def test_team_attachment_restart_requires_same_file_and_reuses_request_id(desktop):
    app = desktop(language="ru")
    page = app.page
    app.start()
    send = page.locator("#send-button")
    check = page.locator("#chat-delivery-check")
    composer = page.locator("#message-input")
    path = "projects/1/media"
    contents = b"\x89PNG\r\n\x1a\nexample"
    file = {"name": "sample.png", "mimeType": "image/png", "buffer": contents}
    expect(page.locator("#chat-attach")).to_be_enabled()
    page.locator("#chat-file").set_input_files(file)
    app.hold.add(path)
    with page.expect_request(f"**/api/{path}", timeout=5000) as submitted:
        send.click()
    delivery = app.chat_drafts[1]["delivery"]
    request_id = delivery["request_id"]
    assert delivery["question"] == ""
    assert delivery["attachment"] == {"name": "sample.png", "sha256": sha256(contents).hexdigest(),
                                      "size": len(contents)}
    assert request_id in submitted.value.post_data
    receipt = f"projects/1/chat/receipts/{request_id}"
    app.release(path, {"detail": "Connection lost"}, status=503)
    expect(check).to_be_enabled()

    # Simulate closing and reopening the application without retaining the File object.
    app.immediate[receipt] = {"receipt_state": "not_found"}
    page.reload()
    expect(check).to_have_text("Выбрать тот же файл")
    assert app.requests[path] == 1
    assert page.locator("#chat-attachment .attachment-chip").count() == 0
    expect(page.locator("#chat-delivery-filename")).to_have_text("sample.png")
    page.locator("#chat-delivery-file").set_input_files({**file, "buffer": b"not the original"})
    expect(page.locator("#toasts")).to_contain_text("Файл отличается от исходного.")
    expect(check).to_have_text("Выбрать тот же файл")
    page.locator("#chat-delivery-file").set_input_files(file)
    expect(check).to_have_text("Повторить отправку")
    assert app.requests[path] == 1

    # A reply for the old upload may arrive after the draft has been rewritten.
    composer.fill("Preserve this newer text")
    app.hold.add(path)
    with page.expect_request(f"**/api/{path}", timeout=5000) as submitted:
        check.click()
    assert request_id in submitted.value.post_data
    assert "Preserve this newer text" not in submitted.value.post_data
    app.release(path, {"receipt_state": "completed", "responses": []}, status=201)
    expect(page.locator("#chat-delivery")).to_be_hidden()
    expect(composer).to_have_value("Preserve this newer text")
    assert app.requests[path] == 2


def test_team_attachment_checks_received_request_without_uploading_again(desktop):
    app = desktop(language="ru")
    page = app.page
    app.start()
    path = "projects/1/media"
    page.locator("#message-input").fill("My caption")
    expect(page.locator("#chat-attach")).to_be_enabled()
    page.locator("#chat-file").set_input_files({
        "name": "sample.png", "mimeType": "image/png", "buffer": b"\x89PNG\r\n\x1a\nexample",
    })
    app.hold.add(path)
    with page.expect_request(f"**/api/{path}", timeout=5000):
        page.locator("#send-button").click()
    request_id = app.chat_drafts[1]["delivery"]["request_id"]
    receipt = f"projects/1/chat/receipts/{request_id}"
    app.release(path, {"detail": "Connection lost"}, status=503)
    expect(page.locator("#chat-delivery-check")).to_be_enabled()

    app.immediate[receipt] = {"receipt_state": "completed", "responses": []}
    page.evaluate("window.dispatchEvent(new Event('online'))")
    expect(page.locator("#chat-delivery")).to_be_hidden()
    expect(page.locator("#chat-attachment .attachment-chip")).to_have_count(0)
    expect(page.locator("#message-input")).to_have_value("")
    assert app.requests[path] == 1
    assert app.requests[receipt] == 1


def test_team_attachment_can_skip_missing_upload_and_keep_caption(desktop):
    app = desktop(language="ru")
    page = app.page
    request_id = "38a0b0ed-6fd5-49e1-9ae3-e0dbe9687f00"
    receipt = f"projects/1/chat/receipts/{request_id}"
    app.chat_drafts[1] = {"version": 1, "text": "My caption", "delivery": {
        "request_id": request_id, "question": "My caption", "clear_on_complete": True,
        "attachment": {"name": "sample.png", "size": 20, "sha256": "a" * 64},
    }}
    app.immediate[receipt] = {"receipt_state": "not_found"}
    app.start()
    skip = page.locator("#chat-delivery-skip")
    expect(skip).to_be_visible()
    app.immediate[receipt + "/skip"] = {"receipt_state": "completed", "skipped": True}
    with page.expect_request(f"**/api/{receipt}/skip", timeout=5000) as submitted:
        skip.click()
    assert submitted.value.method == "POST"
    expect(page.locator("#chat-delivery")).to_be_hidden()
    expect(page.locator("#message-input")).to_have_value("My caption")
    assert app.requests["projects/1/media"] == 0


def test_team_attachment_batch_keeps_other_files_when_first_starts_a_run(desktop):
    app = desktop()
    page = app.page
    app.start()
    expect(page.locator("#chat-attach")).to_be_enabled()
    page.locator("#message-input").fill("My caption")
    page.locator("#chat-file").set_input_files([
        {"name": name, "mimeType": "image/png", "buffer": b"\x89PNG\r\n\x1a\nexample"}
        for name in ("first.png", "next.png")
    ])
    path = "projects/1/media"
    app.hold.add(path)
    with page.expect_request(f"**/api/{path}", timeout=5000):
        page.locator("#send-button").click()
    assert app.chat_drafts[1]["delivery"]["clear_on_complete"] is False
    app.release(path, {"receipt_state": "completed", "responses": [], "status": "running"}, status=201)
    expect(page.locator("#message-input")).to_have_value("My caption")
    expect(page.locator("#chat-attachment .attachment-name")).to_have_text(["next.png"])
    expect(page.locator("#chat-delivery")).to_be_hidden()
    assert app.requests[path] == 1


@pytest.fixture
def otp_desktop(browser):
    contexts = []

    def make(motion="no-preference"):
        context = browser.new_context(viewport={"width": 800, "height": 700}, reduced_motion=motion)
        contexts.append(context)
        page = context.new_page()
        ui = Desktop(page, "ru", 100)
        page.add_init_script("localStorage.removeItem('loomis-token'); localStorage.removeItem('loomis-refresh-token');")
        codes = []
        pending = []
        registrations = []

        def intercept(route):
            path = urlsplit(route.request.url).path
            if path == "/api/auth/login":
                route.fulfill(json={"otp_required": True, "key": "login-challenge"})
            elif path == "/api/auth/register":
                registrations.append(route.request.post_data_json)
                route.fulfill(status=202, json={"key": "signup-challenge"})
            elif path in ("/api/auth/login/verify", "/api/auth/register/verify"):
                codes.append((path, route.request.post_data_json))
                pending.append(route)
            else:
                ui.http(route)

        page.route("**/api/auth/**", intercept)
        page.goto(ORIGIN)
        return page, codes, pending, registrations, ui

    yield make
    for context in contexts:
        context.close()


def open_login_code(page):
    page.locator("#auth-username").fill("login-test")
    page.locator("#auth-password-input").fill("example-password")
    page.locator("#auth-submit").click()
    code = page.locator("#signup-code")
    expect(code).to_be_focused()
    return code


def paste_code(code, value):
    code.evaluate("""(node, text) => {
        const data = new DataTransfer();
        data.setData("text/plain", text);
        node.dispatchEvent(new ClipboardEvent("paste", {clipboardData: data, bubbles: true, cancelable: true}));
    }""", value)


def pending_otp_route(page, pending):
    # The request event can arrive before Playwright dispatches its route callback.
    for _ in range(100):
        if pending:
            return pending[0]
        page.wait_for_timeout(20)
    pytest.fail("No verification route arrived")


def test_email_login_auto_verifies_once_and_opens_workspace(otp_desktop):
    page, codes, pending, _, ui = otp_desktop()
    code = open_login_code(page)
    expect(page.locator("#signup-code-form button[type=submit]")).to_have_count(0)
    expect(page.locator(".auth-otp-cells > span")).to_have_count(6)
    code.press_sequentially("02134")
    assert not codes
    assert page.locator(".auth-otp-cells > span").all_text_contents() == list("02134") + [""]
    with page.expect_request("**/api/auth/login/verify"):
        code.press("5")
    pending_otp_route(page, pending)
    expect(code).to_have_attribute("readonly", "")
    expect(code).to_have_attribute("aria-busy", "true")
    expect(page.locator("#signup-code-status")).to_be_visible()
    code.press("Enter")
    paste_code(code, "654321")
    assert codes == [("/api/auth/login/verify", {"key": "login-challenge", "code": "021345"})]
    pending.pop().fulfill(json={"access_token": "test-access", "refresh_token": "test-refresh"})
    expect(page.locator("#app-screen")).to_be_visible()
    expect(page.locator("#signup-code-form")).to_be_hidden()
    assert not ui.errors and not ui.unexpected


@pytest.mark.parametrize("motion, animation", [("no-preference", "auth-otp-shake"), ("reduce", "none")])
def test_email_code_paste_error_and_correction(otp_desktop, motion, animation):
    page, codes, pending, _, ui = otp_desktop(motion)
    code = open_login_code(page)
    paste_code(code, "1234567")
    paste_code(code, "code 123456")
    expect(code).to_have_value("")
    assert not codes
    with page.expect_request("**/api/auth/login/verify"):
        paste_code(code, " 000-001\n")
    pending_otp_route(page, pending)
    pending.pop().fulfill(status=400, json={
        "detail": "Код неверен, истёк или исчерпаны попытки. Запросите новый код при необходимости.",
    })
    expect(code).to_have_attribute("aria-invalid", "true")
    expect(page.locator(".auth-otp-cells")).to_have_css("animation-name", animation)
    expect(page.locator("#signup-code-error")).to_contain_text("Код неверен")
    expect(page.locator("#app-screen")).to_be_hidden()
    expect(code).to_be_editable()
    assert code.evaluate("(input) => [input.selectionStart, input.selectionEnd]") == [0, 6]
    with page.expect_request("**/api/auth/login/verify"):
        code.press_sequentially("802396")
    pending_otp_route(page, pending)
    expect(code).not_to_have_attribute("aria-invalid", "true")
    assert [row["code"] for _, row in codes] == ["000001", "802396"]
    pending.pop().fulfill(json={"access_token": "test-access", "refresh_token": "test-refresh"})
    expect(page.locator("#app-screen")).to_be_visible()
    assert not ui.errors and not ui.unexpected


def test_email_code_back_discards_pending_verification(otp_desktop):
    page, codes, pending, _, ui = otp_desktop("reduce")
    code = open_login_code(page)
    with page.expect_request("**/api/auth/login/verify"):
        paste_code(code, "296143")
    pending_otp_route(page, pending)
    page.locator("#signup-code-back").click()
    expect(page.locator("#signup-code-form")).to_be_hidden()
    # The request is cancelled; Chromium may still accept the intercepted response
    # or reject it as already closed. Neither may start a session.
    try:
        pending.pop().fulfill(json={"access_token": "test-access", "refresh_token": "test-refresh"})
    except Error:
        pass
    expect(page.locator("#password-form")).to_be_visible()
    assert page.evaluate("localStorage.getItem('loomis-token')") is None
    code = open_login_code(page)
    expect(code).to_have_value("")
    expect(code).to_be_editable()
    assert len(codes) == 1
    assert not ui.errors and not ui.unexpected


def test_email_registration_preserves_verify_endpoint(otp_desktop):
    page, codes, pending, registrations, ui = otp_desktop("reduce")
    page.locator("#auth-mode-toggle").click()
    page.locator("#auth-username").fill("new_loomis_user")
    page.locator("#auth-email").fill("new@example.com")
    page.locator("#auth-password-input").fill("Ne7!Ug9$xF5?m")
    page.locator("#auth-confirm").fill("Ne7!Ug9$xF5?m")
    page.locator("#auth-submit").click()
    code = page.locator("#signup-code")
    expect(code).to_be_focused()
    assert len(registrations) == 1
    with page.expect_request("**/api/auth/register/verify"):
        paste_code(code, "836274")
    pending_otp_route(page, pending)
    assert codes == [("/api/auth/register/verify", {"key": "signup-challenge", "code": "836274"})]
    pending.pop().fulfill(status=201, json={"access_token": "test-access", "refresh_token": "test-refresh"})
    expect(page.locator("#app-screen")).to_be_visible()
    assert not ui.errors and not ui.unexpected


def test_resending_code_clears_cells_and_uses_new_challenge(otp_desktop):
    page, codes, pending, _, ui = otp_desktop("reduce")
    page.clock.install()
    attempts = []
    def resend(route):
        attempts.append(route.request.post_data_json)
        route.fulfill(json={"key": "replacement-challenge"})
    page.route("**/api/auth/email/resend", resend)
    code = open_login_code(page)
    code.press_sequentially("042")
    button = page.locator("#signup-code-form .otp-resend")
    expect(button).to_be_disabled()
    page.clock.fast_forward(61000)
    expect(button).to_be_enabled()
    button.click()
    expect(code).to_have_value("")
    expect(code).to_be_focused()
    expect(button).to_be_disabled()
    assert attempts == [{"key": "login-challenge"}]
    with page.expect_request("**/api/auth/login/verify"):
        paste_code(code, "346917")
    pending_otp_route(page, pending)
    assert codes == [("/api/auth/login/verify", {"key": "replacement-challenge", "code": "346917"})]
    pending.pop().fulfill(json={"access_token": "test-access", "refresh_token": "test-refresh"})
    expect(page.locator("#app-screen")).to_be_visible()
    assert not ui.errors and not ui.unexpected


def test_email_code_network_error_keeps_code_for_deliberate_retry(otp_desktop):
    page, codes, pending, _, ui = otp_desktop("reduce")
    code = open_login_code(page)
    with page.expect_request("**/api/auth/login/verify"):
        paste_code(code, "486129")
    pending_otp_route(page, pending)
    pending.pop().fulfill(status=503, json={"detail": "Тестовый сбой соединения"})
    expect(page.locator("#auth-error")).to_contain_text("Тестовый сбой соединения")
    expect(code).not_to_have_attribute("aria-invalid", "true")
    expect(code).to_have_value("486129")
    expect(code).to_be_editable()
    assert len(codes) == 1
    with page.expect_request("**/api/auth/login/verify"):
        code.press("Enter")
    pending_otp_route(page, pending)
    assert len(codes) == 2
    pending.pop().fulfill(json={"access_token": "test-access", "refresh_token": "test-refresh"})
    expect(page.locator("#app-screen")).to_be_visible()
    assert not ui.errors and not ui.unexpected


def test_email_code_layout_stays_centered_at_wide_and_narrow_widths(otp_desktop):
    page, _, _, _, _ = otp_desktop("reduce")
    open_login_code(page)
    for width in (960, 340):
        page.set_viewport_size({"width": width, "height": 700})
        card = page.locator(".auth-card").bounding_box()
        center = card["x"] + card["width"] / 2
        for selector in ("#signup-code-form > .hint:first-child",
                         "#signup-code-form label", ".auth-otp-cells", "#signup-code",
                         "#signup-code-form .otp-resend", "#signup-code-back"):
            box = page.locator(selector).bounding_box()
            assert abs(box["x"] + box["width"] / 2 - center) <= 1, (width, selector, box, card)
            assert card["x"] <= box["x"] and box["x"] + box["width"] <= card["x"] + card["width"]
        for selector in ("#signup-code-form > .hint:first-child", "#signup-code-form label"):
            expect(page.locator(selector)).to_have_css("text-align", "center")
        assert page.locator(".auth-otp-cells span").count() == 6
        assert page.locator(".auth-otp-cells").bounding_box() == page.locator("#signup-code").bounding_box()


def test_missing_cli_resume_and_sql_status(desktop, monkeypatch):
    app = desktop(language="ru")
    monkeypatch.setitem(PROJECTS[0], "status", "paused")
    preflight = {
        "ready": False, "missing_slots": [], "tools": [
            {"tool": "dotnet", "installed": False, "ready": False, "status": "Не найден"},
            {"tool": "sqlcmd", "installed": True, "ready": True,
             "status": "Клиент найден. Подключение к SQL Server не проверялось."},
        ],
    }
    app.page.route(ORIGIN + "/api/projects/1/check-environment", lambda route: route.fulfill(json=preflight))
    app.start()
    expect(app.page.locator("#resume-notice [data-action=resume]")).to_have_text("Проверить и продолжить")
    app.page.locator("#workspace-cycle-button").click(timeout=3000)
    tools = app.page.locator("#environment-preflight li")
    expect(tools.nth(0)).to_contain_text("dotnetНе найден")
    expect(tools.nth(1)).to_contain_text("Подключение к SQL Server не проверялось.")


@pytest.mark.parametrize("language", ["ru", "en"])
@pytest.mark.parametrize("kind", ["sql_review", "dotnet_build"])
def test_wpf_approval_is_specific_and_localized(desktop, language, kind):
    app = desktop(820, 620, language, 130)
    page = app.page
    sql = kind == "sql_review"
    action = "database/stock.sql" if sql else 'dotnet build "./src/Stock/Stock.csproj" --nologo'
    description = "Проверьте скрипты на отдельной тестовой базе. Loomis их не запускал." if sql else "Разрешить сборку копии проекта?"
    app.approvals = [{"id": "stock", "kind": kind, "command": description + "\n" + action,
                      "expires_at": "2099-01-01T00:00:00Z"}]
    app.start()
    card = page.locator('[data-approval-id="stock"]')
    en = language == "en"
    label = ("SQL verified" if en else "SQL проверен") if sql else ("Allow" if en else "Разрешить")
    expect(card.locator(".approval-command")).to_contain_text(action)
    if en:
        expect(card.locator(".approval-command")).to_contain_text("test database" if sql else "MSBuild")
    expect(card.get_by_role("button", name=label, exact=True)).to_be_visible()
    assert card.evaluate("e => e.scrollWidth <= e.clientWidth+1")
    assert not app.unexpected


@pytest.mark.parametrize("language", ["ru", "en"])
def test_desktop_build_request_survives_reconnect_and_holds_resume(desktop, language, monkeypatch):
    monkeypatch.setitem(PROJECTS[0], "status", "paused")
    app = desktop(820, 620, language, 130)
    page = app.page
    app.immediate["projects/1/check-environment"] = {"ready": True, "build_approval_required": True}
    app.start()
    resume = page.locator("#resume-notice button")
    expect(resume).to_have_text("Запросить сборку .NET" if language == "ru" else "Request .NET build")
    expect(resume).to_be_enabled()
    item = {"id": "build", "kind": "dotnet_build", "command": "Проверить сборку?\ndotnet build ./App.csproj",
            "expires_at": None}
    app.approvals = [item]
    app.sockets[1][-1].send(json.dumps({"type": "approval", **item}))
    card = page.locator('[data-approval-id="build"]')
    expect(card).to_be_visible()
    expect(card.locator("time")).to_have_count(0)
    expect(resume).to_be_disabled()
    expect(page.locator('[data-action="resume"]:enabled')).to_have_count(0)
    with page.expect_response("**/api/projects/1/approvals"):
        app.sockets[1][-1].close(code=1011)
    expect(card).to_have_count(1)
    for button in card.locator(".spec-buttons button").all():
        expect(button).to_be_in_viewport(ratio=1)
    path = "projects/1/approvals/build"
    app.immediate[path] = {"approved": False}
    with page.expect_request("**/api/" + path) as sent:
        card.get_by_role("button", name="Позже" if language == "ru" else "Later", exact=True).click()
    assert sent.value.post_data_json == {"approved": False}
    expect(card).to_have_count(0)
    expect(resume).to_be_enabled()
    assert not app.requests["projects/1/actions"]
    assert not app.unexpected


def test_spec_and_unsubmitted_note_survive_a_reload(desktop):
    app = desktop(width=1400)
    page = app.page
    project = {"id": 1, "name": "Project A", "status": "draft", "team_editable": True}
    page.route("**/api/projects", lambda r: r.fulfill(json=[project]))
    page.route("**/api/projects/1", lambda r: r.fulfill(json=project))
    def items(route):
        assert route.request.method == "GET"
        route.fulfill(json=[])
    page.route("**/api/projects/1/spec-items", items)
    app.start()
    panel = page.locator("#spec-panel")
    body = panel.locator("#spec-text")
    with page.expect_response(lambda r: r.url.endswith("/spec-draft") and r.request.method == "PUT"
                              and r.request.post_data_json["note"] == "Private note"):
        body.fill("Main text")
        panel.locator("#spec-notes summary").first.click()
        panel.locator("#spec-note-open").click()
        panel.locator("#spec-note-text").fill("Private note")
    page.reload()
    expect(body).to_have_value("Main text")
    expect(panel.locator("#spec-note-text")).to_have_value("Private note")
    expect(panel.locator("#spec-draft-state")).to_be_visible()
    with page.expect_response(lambda r: r.url.endswith("/spec-draft") and r.request.method == "PUT"):
        panel.locator("#spec-cancel-edit").click()
    page.reload()
    expect(body).to_have_value("Main text")
    expect(panel.locator("#spec-note-composer")).to_be_hidden()


def test_failed_spec_autosave_stops_dispatch_and_keeps_user_text(desktop):
    app = desktop(width=1400)
    page = app.page
    project = {"id": 1, "name": "Project A", "status": "draft", "team_editable": True}
    page.route("**/api/projects", lambda r: r.fulfill(json=[project]))
    page.route("**/api/projects/1", lambda r: r.fulfill(json=project))
    dispatched = []
    writes = []

    def store(route):
        if route.request.method != "PUT":
            return route.fallback()
        writes.append(route.request.post_data_json)
        route.fulfill(status=409, json={"detail": "Draft changed"})

    def dispatch(route):
        if route.request.method == "POST":
            dispatched.append(route.request.post_data_json)
        route.fulfill(json=[])

    page.route("**/api/projects/1/spec-draft", store)
    page.route("**/api/projects/1/spec-items", dispatch)
    page.route("**/api/projects/1/actions", dispatch)
    app.start()
    panel = page.locator("#spec-panel")
    body = panel.locator("#spec-text")
    action = panel.locator('[data-action="build_spec"]')
    body.fill("Keep these requirements")
    action.click()
    page.locator("#plan-confirm-submit").click()
    expect(action).to_be_enabled()
    expect(panel.locator("#spec-draft-state")).to_be_visible()
    expect(body).to_have_value("Keep these requirements")
    assert writes and not dispatched
    count = len(writes)
    page.evaluate("window.dispatchEvent(new Event('online'))")
    expect(panel.locator("#spec-draft-state")).to_contain_text("another window")
    assert len(writes) == count
    panel.locator("#spec-notes > summary").click()
    panel.locator("#spec-note-open").click()
    panel.locator("#spec-note-text").fill("Unsaved clarification")
    panel.locator("#spec-add").click()
    expect(panel.locator("#spec-add")).to_be_enabled()
    assert not dispatched


def test_spec_recovers_lost_put_before_writing_newer_text(desktop):
    app = desktop(width=1400)
    page = app.page
    project = {"id": 1, "name": "Project A", "status": "draft", "team_editable": True}
    page.route("**/api/projects", lambda r: r.fulfill(json=[project]))
    page.route("**/api/projects/1", lambda r: r.fulfill(json=project))
    page.route("**/api/projects/1/spec-items", lambda r: r.fulfill(json=[]))
    attempts = []

    def store(route):
        if route.request.method != "PUT":
            return route.fallback()
        row = route.request.post_data_json
        attempts.append(row)
        if len(attempts) == 1:
            return route.fulfill(status=503, json={"detail": "Reply lost after commit"})
        if row["version"] == 0 and row != attempts[0]:
            return route.fulfill(status=409, json={"detail": "Stale version"})
        route.fulfill(json={**row, "version": row["version"] + 1})

    page.route("**/api/projects/1/spec-draft", store)
    app.start()
    panel = page.locator("#spec-panel")
    body = panel.locator("#spec-text")
    body.fill("First")
    expect(panel.locator("#spec-draft-state")).to_be_visible()
    body.fill("Second")
    expect(panel.locator("#spec-draft-state")).to_be_hidden()
    assert [(r["version"], r["text"]) for r in attempts] == [(0, "First"), (0, "First"), (1, "Second")]
    expect(body).to_have_value("Second")


@pytest.mark.parametrize("failure", ["server", "missing_version", "offline", "rate_limit"])
def test_spec_autosave_retries_a_transient_failure_without_input_or_dispatch(desktop, failure):
    app = desktop(width=1400)
    page = app.page
    project = {"id": 1, "name": "Project A", "status": "draft", "team_editable": True}
    page.route("**/api/projects", lambda r: r.fulfill(json=[project]))
    page.route("**/api/projects/1", lambda r: r.fulfill(json=project))
    page.route("**/api/projects/1/spec-items", lambda r: r.fulfill(json=[]))
    attempts = []

    def store(route):
        if route.request.method != "PUT":
            return route.fallback()
        row = route.request.post_data_json
        attempts.append(row)
        if len(attempts) == 1:
            if failure == "rate_limit":
                return route.fulfill(status=429, json={"detail": "Too many requests"})
            if failure == "offline":
                return route.abort("internetdisconnected")
            if failure == "missing_version":
                return route.fulfill(json={})
            return route.fulfill(status=503, json={"detail": "Temporary outage"})
        route.fulfill(json={**row, "version": 1})

    page.route("**/api/projects/1/spec-draft", store)
    app.start()
    panel = page.locator("#spec-panel")
    body = panel.locator("#spec-text")
    body.fill("One step at a time")
    expect(panel.locator("#spec-draft-state")).to_be_visible()
    if failure == "offline":
        page.evaluate("window.dispatchEvent(new Event('online'))")
    expect(panel.locator("#spec-draft-state")).to_be_hidden(timeout=5500)
    assert attempts == [attempts[0]] * 2
    assert attempts[0]["text"] == "One step at a time"
    assert not app.requests["projects/1/actions"]
    expect(body).to_have_value("One step at a time")

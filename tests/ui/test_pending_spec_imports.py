"""Recovery of project materials across stale windows and dropped replies."""
import pytest
from playwright.sync_api import expect

from test_desktop import browser, desktop, isolated_database


FILE = {"id": "staged", "name": "rules.md"}
ITEM = {"id": 15, "title": "rules.md", "content": "Keep data offline"}


def open_brief(desktop, pending, items):
    app = desktop(width=1400)
    page = app.page
    project = {"id": 1, "name": "Project A", "status": "draft", "team_editable": True}
    draft = {"version": 1, "text": "My project", "note": "", "edit": None}

    def store(route):
        if route.request.method == "PUT":
            draft.update(route.request.post_data_json)
            draft["version"] += 1
            route.fulfill(json=draft)
        else:
            route.fulfill(json={**draft, "pending_files": pending})

    page.route("**/api/projects", lambda r: r.fulfill(json=[project]))
    page.route("**/api/projects/1", lambda r: r.fulfill(json=project))
    page.route("**/api/projects/1/spec-items", lambda r: r.fulfill(json=items))
    page.route("**/api/projects/1/spec-draft", store)
    app.start()
    panel = page.locator("#spec-panel")
    expect(panel.locator("#spec-text")).to_have_value("My project")
    return page, panel.locator('[data-action="build_spec"]'), panel.locator("#spec-pending-files")


@pytest.mark.parametrize("resume", [False, True])
def test_pending_import_requires_user_choice(desktop, resume):
    pending, items = [FILE], []
    page, plan, queue = open_brief(desktop, pending, items)

    def finish(route):
        assert route.request.method == ("POST" if resume else "DELETE")
        pending.clear()
        if resume:
            items.append(ITEM)
            route.fulfill(status=201, json=ITEM)
        else:
            route.fulfill(status=204)

    page.route("**/api/projects/1/spec-draft/files/*", finish)
    expect(queue).to_contain_text(FILE["name"])
    expect(plan).to_be_disabled()
    queue.get_by_role("button", name="Resume" if resume else "Remove").click()
    expect(queue).to_be_hidden()
    expect(plan).to_be_enabled()
    if resume:
        expect(page.locator("#spec-items")).to_contain_text(FILE["name"])
    else:
        expect(page.locator("#spec-items")).to_be_empty()


def test_another_window_staged_a_file_after_loading(desktop):
    pending, actions = [], []
    page, plan, queue = open_brief(desktop, pending, [])
    pending.append(FILE)

    def conflict(route):
        actions.append(route.request.post_data_json["action"])
        route.fulfill(status=409, json={"detail": {"code": "pending_spec_files",
                                                  "message": "Pending", "pending_files": pending}})

    page.route("**/api/projects/1/actions", conflict)
    plan.click()
    page.locator("#plan-confirm-submit").click()
    expect(queue).to_contain_text(FILE["name"])
    expect(plan).to_be_disabled()
    assert actions == ["build_spec"]


@pytest.mark.parametrize("lost", ["PUT", "POST"])
def test_refresh_import_after_lost_reply_without_resubmitting(desktop, lost):
    pending, items, calls = [], [], []
    page, plan, queue = open_brief(desktop, pending, items)

    def upload(route):
        method = route.request.method
        calls.append(method)
        if method == "PUT":
            pending.append(FILE)
        else:
            pending.clear()
            items.append(ITEM)
        if method == lost:
            route.fulfill(status=503, json={"detail": "Reply lost"})
        else:
            route.fulfill(status=201, json=FILE)

    page.route("**/api/projects/1/spec-draft/files/*", upload)
    page.locator("#spec-file").set_input_files({"name": "rules.md", "mimeType": "text/markdown", "buffer": b"Keep data offline"})
    if lost == "PUT":
        expect(queue).to_contain_text(FILE["name"])
        expect(plan).to_be_disabled()
        assert calls == ["PUT"]
    else:
        expect(page.locator("#spec-items")).to_contain_text(FILE["name"])
        expect(queue).to_be_hidden()
        expect(plan).to_be_enabled()
        assert calls == ["PUT", "POST"]
    expect(page.locator("#spec-text")).to_have_value("My project")


def test_resume_refreshes_materials_if_another_window_already_imported_the_file(desktop):
    pending, items = [FILE], []
    page, plan, queue = open_brief(desktop, pending, items)
    expect(plan).to_be_disabled()
    pending.clear()
    items.append(ITEM)
    page.route("**/api/projects/1/spec-draft/files/*",
               lambda route: route.fulfill(status=404, json={"detail": "Already imported"}))
    queue.get_by_role("button", name="Resume").click()
    expect(queue).to_be_hidden()
    expect(page.locator("#spec-items")).to_contain_text(FILE["name"])
    expect(plan).to_be_enabled()
    expect(page.locator("#spec-text")).to_have_value("My project")


def test_autosave_after_failed_initial_read_restores_pending_files(desktop):
    app = desktop(width=1400)
    page = app.page
    project = {"id": 1, "name": "Project A", "status": "draft", "team_editable": True}
    page.route("**/api/projects", lambda r: r.fulfill(json=[project]))
    page.route("**/api/projects/1", lambda r: r.fulfill(json=project))
    page.route("**/api/projects/1/spec-items", lambda r: r.fulfill(json=[]))
    reads = []

    def store(route):
        if route.request.method != "GET":
            return route.fallback()
        reads.append(1)
        if len(reads) == 1:
            return route.fulfill(status=503, json={"detail": "Temporary outage"})
        route.fulfill(json={"version": 0, "text": "", "note": "", "edit": None,
                            "pending_files": [FILE]})

    page.route("**/api/projects/1/spec-draft", store)
    app.start()
    expect(page.locator("#spec-draft-state")).to_be_visible()
    page.locator("#spec-text").fill("Keep my new brief")
    expect(page.locator("#spec-draft-state")).to_be_hidden()
    expect(page.locator("#spec-pending-files")).to_contain_text(FILE["name"])
    expect(page.locator('[data-action="build_spec"]')).to_be_disabled()
    assert app.spec_drafts[1]["text"] == "Keep my new brief"
    assert not app.requests["projects/1/actions"]

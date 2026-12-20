"""Desktop recovery with three isolated project agents and no external network."""
import pytest
from playwright.sync_api import expect

from test_desktop import PROJECTS, browser, desktop, isolated_database, message


@pytest.mark.parametrize("language,scenario", [
    ("ru", "retry"), ("en", "retry"), ("ru", "stop"),
    ("ru", "lost"), ("en", "lost"), ("en", "missing"),
])
def test_failed_model_does_not_block_others(desktop, language, scenario):
    stop = scenario == "stop"
    app = desktop(820, 620, language, 125)
    page = app.page
    app.start()
    page.set_default_timeout(4500)
    models = [{"id": n, "name": f"Local {n}", "adapter_type": "api",
               "config_json": {"model": "fixture"}} for n in (7, 8, 9)]
    draft = {**PROJECTS[1], "status": "draft", "team_editable": True}
    added, attempts, creates, held = [], [], [], []

    def projects(route):
        if route.request.method == "POST":
            creates.append(route.request.post_data_json)
            return route.fulfill(json=draft)
        route.fulfill(json=[PROJECTS[0], draft])

    def attach(route):
        model_id, = route.request.post_data_json["preset_ids"]
        attempts.append(model_id)
        if scenario in ("lost", "missing") and len(attempts) == 1:
            if scenario == "lost":
                added.append(dict(id=91, preset_id=7, name="Local 7", enabled=True, settings={"tool_check": "native"}))
            return route.abort()
        if stop and len(attempts) == 1:
            held.append(route)
            return
        if not stop and model_id == 8 and attempts.count(8) == 1:
            return route.fulfill(status=400, json={"detail": "timeout"}, headers={"X-Loomis-Probe-Timeout": "60"})
        agent = dict(id=model_id, name=f"Local {model_id}", enabled=True, settings={"tool_check": "native"})
        added.append(agent)
        route.fulfill(status=201, json=[agent])

    page.route("**/api/projects/check-environment", lambda r: r.fulfill(json={"requirements": [], "missing_slots": []}))
    page.route("**/api/hub/models", lambda r: r.fulfill(json=models))
    page.route("**/api/projects", projects)
    page.route("**/api/projects/2/spec-items", lambda r: r.fulfill(json=[]))
    page.route("**/api/projects/2", lambda r: r.fulfill(json=draft))
    page.route("**/api/projects/2/agents", lambda r: r.fulfill(json=added))
    page.route("**/api/projects/2/agents/from-hub", attach)
    page.locator("#new-project-button").click()
    page.locator("#project-name").fill("Project B")
    page.locator("#project-hub-tab").click()
    for model in models:
        page.locator("#project-model-dialog").get_by_text(model["name"], exact=True).click()
    page.locator("#project-picker-done").click()
    page.locator("#project-create-submit").click()
    if scenario in ("lost", "missing"):
        report = page.locator("#agent-probe-report")
        expect(report).to_be_visible()
        expect(page.locator("#agent-creation-notice")).to_be_hidden()
        expect(report).to_contain_text("Local 7")
        if scenario == "lost":
            expect(report).to_contain_text("Подключены" if language == "ru" else "Connected")
            expect(page.locator("#agent-presets input:checked")).to_have_count(2)
            expect(page.locator('#agent-presets input[value="7"]')).to_have_count(0)
            report.get_by_role("button").click()
        else:
            expect(report).to_contain_text("No confirmation")
            expect(page.locator("#agent-presets input:checked")).to_have_count(3)
        assert attempts == [7] and len(creates) == 1
        return
    if stop:
        panel = page.locator("#project-probe-progress")
        expect(panel).to_contain_text("Local 7")
        panel.locator("button").click()
        expect(panel.locator("button")).to_be_disabled()
        page.wait_for_timeout(80)
        added.append(dict(id=7, name="Local 7", enabled=True, settings={"tool_check": "native"}))
        held.pop().fulfill(status=201, json=added)
    report = page.locator("#agent-probe-report")
    expect(report).to_be_visible()
    if stop:
        expect(report).to_contain_text("остановлены")
        expect(page.locator("#agent-presets input:checked")).to_have_count(2)
        report.get_by_role("button").click()
        expect(page.locator("#agent-modal")).to_be_hidden()
        assert attempts == [7] and len(creates) == 1
        return
    for fragment in ("Local 7", "Local 9", "Local 8", "60"):
        expect(report).to_contain_text(fragment)
    expect(page.locator('#agent-presets input[value="8"]')).to_be_checked()
    expect(page.locator("#agent-presets input")).to_have_count(1)
    expect(page.locator("#import-submit")).to_be_enabled()
    expect(page.locator("#import-submit")).to_be_in_viewport(ratio=0.99)
    page.locator("#import-submit").click()
    expect(page.locator("#agent-modal")).to_be_hidden()
    assert len(creates) == 1 and attempts == [7, 8, 9, 8]
    assert len(added) == 3


def test_old_sync_message_and_missing_folder(desktop):
    app = desktop(language="ru")
    app.history[1] = [{**message(1), "sender_name": "Loomis",
                       "content": "Разработка приостановлена: синхронизирован статус с другого устройства. [project_sync]"}]
    paused = {**PROJECTS[0], "status": "paused", "workspace_missing": True}
    app.page.route("**/api/projects", lambda r: r.fulfill(json=[paused, PROJECTS[1]]))
    app.page.route("**/api/projects/1", lambda r: r.fulfill(json=paused))
    app.page.route("**/api/projects/1/check-environment", lambda r: r.fulfill(json={"ready": True, "tools": []}))
    app.start()
    expect(app.page.locator("#team")).to_contain_text("Статус проекта обновлён из аккаунта")
    expect(app.page.locator("#team")).not_to_contain_text("project_sync")
    expect(app.page.locator("#resume-notice")).to_contain_text("Укажите папку")
    expect(app.page.locator("#project-bind-folder")).to_be_visible()

"""Both shelves open the actual Project team modal and render the same roster."""
import pytest
from playwright.sync_api import expect

from test_desktop import desktop, browser
from test_gamedev_desktop import FIRST, standalone, start_creation, game_workspace, open_existing


@pytest.fixture
def isolated_database():
    # Both entry points here use browser/native doubles, not SQLAlchemy.
    pass


@pytest.mark.parametrize("connected", [False, True])
def test_game_team_matches_project_team_at_same_state(standalone, desktop, connected):
    app = desktop(width=1040, height=690, language="ru", scale=125)
    project = {"id": 1, "name": "Project A", "status": "draft", "team_editable": True}
    roster = [{"id": 7, "name": "Paired fixture", "provider": "openai", "model": "fixture",
               "enabled": True}] if connected else []
    page = app.page
    page.route("**/api/projects", lambda route: route.fulfill(json=[project]))
    page.route("**/api/projects/1", lambda route: route.fulfill(json=project))
    page.route("**/api/projects/1/agents", lambda route: route.fulfill(json=roster))
    page.route("**/api/projects/1/spec-items", lambda route: route.fulfill(json=[]))
    page.route("**/api/projects/1/team-recovery", lambda route: route.fulfill(json={"locked":False, "slots":[]}))
    app.start()
    page.locator("#workspace-team-button").click()
    project_team = page.locator("#workspace-team-modal")
    expect(project_team.locator("#agent-grid")).to_have_text(
        "Paired fixtureopenai · fixture" if connected else "В проекте пока нет агентов."
    )

    game = standalone(width=1040, language="ru", scale=125,
                      initial=[{**FIRST,"team":{"preset_id":7,"reviewer_ids":[]}}] if connected else [])
    if connected:
        game.evaluate("""() => pywebview.api.game_dev_models = async () => ({ok:true,
            models:[{id:7,name:'Paired fixture',provider:'openai',model:'fixture'}]})""")
        view = open_existing(game, FIRST["title"])
    else:
        create = start_creation(game)
        create.locator("#local-games-name").fill("Paired new game")
        create.locator("#local-games-create-submit").click()
        view = game_workspace(game)
    view.locator("#local-games-team-button").click()
    game_team = game.locator("#workspace-team-modal")
    expect(game_team.locator("#add-agent-button")).to_be_enabled()
    assert game.locator("#local-games-team-modal").count() == 0
    assert game_team.aria_snapshot() == project_team.aria_snapshot()
    layout = """modal => {
      const {x, y} = modal.getBoundingClientRect();
      return ['.modal-head', '.team-modal-actions', '#agent-grid'].map(selector => {
        const rect = modal.querySelector(selector).getBoundingClientRect();
        return [rect.x - x, rect.y - y, rect.width, rect.height].map(Math.round);
      });
    }"""
    assert game_team.evaluate(layout) == project_team.evaluate(layout)
    # The shared Add action is outside the title bar and carries a visible label.
    expect(game_team.locator(".modal-head #add-agent-button")).to_have_count(0)
    expect(game_team.locator("#add-agent-button")).to_have_text("Добавить модель")

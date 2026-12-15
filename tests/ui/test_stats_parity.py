"""Drill through real toolbar buttons to the shared in-progress stats modal."""

import pytest
from playwright.sync_api import expect

from test_desktop import browser, desktop  # noqa: F401
from test_gamedev_desktop import (  # noqa: F401
    MODEL, choose_manual_game_models, choose_models, close_game_model_recovery, game_workspace, standalone, start_creation,
)


@pytest.fixture
def isolated_database():
    pass


@pytest.mark.parametrize("usage", ["no-team", "connected", "confirmed", "partial"])
def test_game_stats_are_the_same_noncompleted_project_modal(standalone, desktop, usage):
    counts = {
        "no-team": [],
        "connected": [{"agent_id": 7, "name": MODEL, "tokens": 0, "contribution_percent": 0}],
        "confirmed": [{"agent_id": 7, "name": MODEL, "tokens": 30, "contribution_percent": 100}],
        "partial": [{"agent_id": 7, "name": MODEL, "tokens": None, "contribution_percent": None}],
    }[usage]
    stats = {"total_tokens": 30 if usage in ("confirmed", "partial") else 0,
             "usage_unknown": usage == "partial", "agents": counts}
    app = desktop(language="ru")
    app.immediate["projects/1/stats"] = stats
    app.start()
    project_page = app.page
    project_page.locator("#stats-button").click()
    projects = project_page.locator("#stats-modal")
    expect(projects.locator("#stats-modal-title")).to_have_text("Статистика проекта")
    expect(projects.locator(".stats-total")).to_contain_text("токенов по проекту")
    expected = projects.inner_html()

    page = standalone(language="ru")
    create = start_creation(page)
    if usage != "no-team":
        choose_models(page, create.locator("#local-games-creation-models"))
    else:
        choose_manual_game_models(create)
    page.evaluate("""stats => {
      pywebview.api.game_dev_stats = async () => ({...stats, ok: true, builds: 2, duration_seconds: 7});
    }""", {**stats, "attribution_incomplete": usage == "partial",
             "agents": [] if usage in ("connected", "partial") else counts})
    create.locator("#local-games-name").fill("Stats parity")
    create.locator("#local-games-create-submit").click()
    view = game_workspace(page)
    if usage == "no-team":
        close_game_model_recovery(page)
    view.locator("#local-games-stats-button").click()
    games = page.locator("#stats-modal")
    expect(games.locator("#stats-modal-title")).to_have_text("Статистика проекта")
    expect(games.locator(".stats-total")).to_contain_text("токенов по проекту")
    assert games.inner_html() == expected
    expect(games.locator(".completion-stats-summary")).to_have_count(0)
    if usage == "no-team":
        expect(games.get_by_text("В проекте пока нет агентов.", exact=True)).to_be_visible()
    if usage == "partial":
        expect(games.locator(".stats-total strong")).to_have_text("≥ 30")
        expect(games.locator("tbody td").first).to_have_text("—")
    games.locator(".close-modal").click()
    expect(view.locator("#local-games-stats-button")).to_be_focused()

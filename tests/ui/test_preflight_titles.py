"""Both check panels use the same heading style in creation and Cycle."""

import pytest
from playwright.sync_api import expect

from test_gamedev_desktop import (
    browser, desktop, isolated_database, open_games, standalone, start_creation,
)


def title_style(view, name):
    title = view.get_by_role("heading", name=name, exact=True, level=3)
    expect(title).to_be_visible()
    return title.evaluate("""title => {
        const {fontSize, fontFamily, fontWeight, letterSpacing, lineHeight} = getComputedStyle(title);
        return {fontSize, fontFamily, fontWeight, letterSpacing, lineHeight,
                height: title.getBoundingClientRect().height};
    }""")


@pytest.mark.parametrize(("language", "scale", "components", "editor"), [
    ("ru", 125, "Проверка компонентов", "Проверка редактора"),
    ("en", 100, "Component check", "Editor check"),
])
def test_preflight_title_type_matches_across_creation_and_cycle(
    desktop, standalone, language, scale, components, editor,
):
    app = desktop(width=1040, height=800, language=language, scale=scale, motion="reduce")
    page = app.page
    project = {"id": 1, "name": "Project A", "status": "draft", "team_editable": True}
    page.route("**/api/projects", lambda route: route.fulfill(json=[project]))
    page.route("**/api/projects/1", lambda route: route.fulfill(json=project))
    page.route("**/api/projects/1/spec-items", lambda route: route.fulfill(json=[]))
    for endpoint in ("projects", "projects/1"):
        page.route(f"**/api/{endpoint}/check-environment", lambda route: route.fulfill(json={
            "ready": True, "tools": [{"tool": "git", "installed": True, "status": "Found"}],
        }))

    app.start()
    page.locator("#workspace-cycle-button").click()
    cycle = page.locator("#workspace-cycle-modal")
    baseline = title_style(cycle, components)
    assert baseline["fontSize"] == "16px"
    cycle.locator(".close-modal").click()
    page.locator("#new-project-button").click()
    assert title_style(page.locator("#project-modal"), components) == baseline

    game_page = standalone(width=1040, height=800, language=language, scale=scale,
                           motion="reduce", windows=True)
    view = open_games(game_page)
    view.locator("#local-games-cycle-button").click()
    game_cycle = game_page.locator("#local-games-cycle-modal")
    assert title_style(game_cycle, editor) == baseline
    game_cycle.locator(".close-modal").click()
    view.locator("#local-games-back").click()
    create = start_creation(game_page)
    assert title_style(create, editor) == baseline

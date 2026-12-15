"""Rendering parity between the regular project and GameDev workspace headers."""

import pytest
from playwright.sync_api import expect

from test_gamedev_desktop import ROOT, browser, desktop, isolated_database, open_games, standalone


def workflow_geometry(view, panel):
    expect(view.locator(panel)).to_be_visible()
    return view.evaluate("""(view, panel) => {
        const [header, back, icon, capsule, firstPanel] =
          ['.topbar', '.workspace-list-back', '.workspace-list-back svg', '.project-stepper', panel]
            .map(selector => view.querySelector(selector).getBoundingClientRect());
        const headerStyle = getComputedStyle(view.querySelector('.topbar'));
        return {back:[back.width, back.height], icon:[icon.width, icon.height],
          headerLine:headerStyle.borderBottomWidth,
          above:capsule.y - header.bottom, below:firstPanel.y - capsule.bottom,
          capsuleHeight:capsule.height};
    }""", panel)


@pytest.mark.parametrize("width", (420, 820, 1040))
def test_game_and_project_header_rails_have_identical_spacing_at_125_percent(standalone, desktop, width):
    app = desktop(width=width, height=800, language="ru", scale=125)
    project = {
        "id": 1, "name": "Project A", "status": "draft", "team_editable": True,
        "workspace_path": ROOT + r"\QA game",
    }
    app.page.route("**/api/projects", lambda route: route.fulfill(json=[project]))
    app.page.route("**/api/projects/1", lambda route: route.fulfill(json=project))
    app.page.route("**/api/projects/1/spec-items", lambda route: route.fulfill(json=[]))
    app.start()
    project_layout = workflow_geometry(app.page.locator("#project-page"), "#spec-panel")

    game = standalone(width=width, height=800, language="ru", scale=125, windows=True)
    view = open_games(game)
    expect(view.locator("#local-games-status")).to_be_hidden()
    assert workflow_geometry(view, "#local-games-spec") == project_layout
    assert project_layout["back"] == [37.5, 37.5]
    assert project_layout["headerLine"] == "0.8px"

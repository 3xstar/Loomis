"""Both workspace types use the actual project rename dialog."""

import pytest
from playwright.sync_api import expect

from test_gamedev_desktop import (
    GAME_ID, browser, calls, desktop, isolated_database, open_games, standalone,
)


def show_rename(page, card, menu):
    card.click(button="right")
    page.locator(menu).get_by_role("menuitem", name="Переименовать", exact=True).click()
    dialog = page.locator("#rename-modal")
    expect(dialog).to_be_visible()
    expect(dialog.locator("#rename-name")).to_be_focused()
    return dialog


def layout(dialog):
    return dialog.evaluate("""modal => {
      const bounds = modal.getBoundingClientRect();
      const head = modal.querySelector('.modal-head').getBoundingClientRect();
      // The longer Project title may wrap first in a narrow window; compare
      // identical control geometry relative to the header, not its line count.
      return ['label', 'input', 'button[type=submit]'].map(selector => {
        const rect = modal.querySelector(selector).getBoundingClientRect();
        return [rect.x - bounds.x, rect.y - head.bottom, rect.width, rect.height];
      });
    }""")


@pytest.mark.parametrize("width", (420, 1040))
def test_game_rename_reuses_project_dialog_geometry_and_focus(standalone, desktop, width):
    app = desktop(width=width, height=800, language="ru", scale=125)
    app.start()
    project = show_rename(app.page, app.page.locator("#project-list .project-item").first, "#project-context-menu")
    expect(project.get_by_role("heading", name="Переименовать проект")).to_be_visible()
    expect(project.get_by_label("Новое название")).to_have_attribute("maxlength", "255")
    geometry = layout(project)
    project.get_by_role("button", name="Закрыть").click()
    expect(project).to_be_hidden()

    page = standalone(width=width, height=800, language="ru", scale=125, windows=True)
    view = open_games(page)
    view.locator("#local-games-back").click()
    card = page.locator("#game-library-list .game-library-card").first
    rename = show_rename(page, card, "#game-context-menu")
    expect(rename.get_by_role("heading", name="Переименовать игру")).to_be_visible()
    field = rename.get_by_label("Новое название")
    expect(field).to_have_attribute("maxlength", "100")
    expect(field).to_have_value("QA game")
    assert layout(rename) == geometry
    rename.get_by_role("button", name="Закрыть").click()
    expect(rename).to_be_hidden()
    expect(card).to_be_focused()
    assert not calls(page, "workspace-action")

    rename = show_rename(page, card, "#game-context-menu")
    rename.get_by_label("Новое название").fill("  Новое имя  ")
    rename.get_by_role("button", name="Сохранить").click()
    expect(rename).to_be_hidden()
    expect(card).to_contain_text("Новое имя")
    expect(page.locator("#sidebar-game-list [data-game-id]")).to_contain_text("Новое имя")
    assert calls(page, "workspace-action") == [["workspace-action", GAME_ID, "rename", "Новое имя"]]


def test_game_rename_failure_leaves_shared_dialog_and_typed_name(standalone):
    page = standalone(windows=True, language="ru")
    view = open_games(page)
    view.locator("#local-games-back").click()
    card = page.locator("#game-library-list .game-library-card").first
    page.evaluate("pywebview.api.game_dev_workspace_action = async () => ({ok:false, code:'io_error'})")
    rename = show_rename(page, card, "#game-context-menu")
    rename.get_by_label("Новое название").fill("Не менять")
    save = rename.get_by_role("button", name="Сохранить")
    save.click()
    expect(save).to_be_enabled()
    expect(rename).to_be_visible()
    expect(rename.get_by_label("Новое название")).to_have_value("Не менять")
    expect(card).to_contain_text("QA game")

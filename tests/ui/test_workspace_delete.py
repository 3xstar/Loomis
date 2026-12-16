"""The game list uses the actual project deletion UI and a verified native target."""
import pytest
from playwright.sync_api import expect

from test_gamedev_desktop import (
    GAME_ID, ROOT, browser, calls, desktop, isolated_database, open_games, standalone,
)


def game_list(page):
    view = open_games(page)
    view.locator("#local-games-back").click()
    card = page.locator("#game-library-list .game-library-card")
    expect(card).to_be_visible()
    return card


def choose_delete(page, card):
    card.click(button="right")
    page.locator("#game-context-menu [data-game-action=delete]").click()
    modal = page.locator("#delete-modal")
    expect(modal).to_be_visible()
    return modal


def test_game_deletion_uses_the_same_layout_as_project(standalone, desktop):
    app = desktop(width=1040, height=800, language="ru", scale=125, motion="reduce")
    path = ROOT + r"\QA game"
    project = {"id": 1, "name": "Project A", "status": "draft", "workspace_path": path}
    page = app.page
    page.route("**/api/projects", lambda route: route.fulfill(json=[project]))
    page.route("**/api/projects/1", lambda route: route.fulfill(json=project))
    page.route("**/api/projects/1/spec-items", lambda route: route.fulfill(json=[]))
    app.start()
    page.locator("#workspace-project-back").click()
    page.locator("#project-library-list button").filter(has_text="Project A").click(button="right")
    page.locator("#project-context-menu [data-project-action=delete]").click()
    project_modal = page.locator("#delete-modal")
    expect(project_modal).to_be_visible()

    game = standalone(width=1040, height=800, language="ru", scale=125, motion="reduce")
    modal = choose_delete(game, game_list(game))
    expect(modal.locator("#delete-title")).to_have_text("Удалить игру «QA game»?")
    expect(modal.locator("#delete-local-path")).to_have_text(path)
    expect(modal.locator("#delete-local-label")).to_have_text(
        "Также удалить папку игры с компьютера (включая все файлы)")
    expect(modal.locator("#delete-local-folder")).to_be_focused()
    expect(modal.locator("#delete-local-folder")).not_to_be_checked()
    expect(modal.locator("#delete-github-option")).to_be_hidden()
    assert modal.aria_snapshot().replace("игру «QA game»", "проект «Project A»").replace(
        "папку игры", "папку проекта") == project_modal.aria_snapshot()
    geometry = """modal => ['.modal-head', '#delete-local-option', '#delete-local-folder',
        '#delete-local-path', '.modal-actions', '#confirm-delete'].map(selector => {
      const {x,y,width,height} = modal.querySelector(selector).getBoundingClientRect();
      const p = modal.getBoundingClientRect();
      return [x-p.x,y-p.y,width,height].map(Math.round);
    })"""
    assert modal.evaluate(geometry) == project_modal.evaluate(geometry)


def test_checked_game_delete_requires_confirmation_and_native_ticket(standalone):
    page = standalone(language="ru")
    card = game_list(page)
    modal = choose_delete(page, card)
    modal.locator("#delete-local-folder").check()
    modal.get_by_role("button", name="Отмена").click()
    assert not [row for row in calls(page, "workspace-action") if row[2] == "delete"]
    assert page.evaluate("id => Boolean(gameDevMock.folders[id])", GAME_ID)
    modal = choose_delete(page, card)
    expect(modal.locator("#delete-local-folder")).not_to_be_checked()
    modal.locator("#delete-local-folder").check()
    modal.locator("#confirm-delete").click()
    expect(card).to_have_count(0)
    expect(modal).to_be_hidden()
    expect(page.locator("#toasts")).to_have_text("Игра удалена.")
    assert calls(page, "workspace-action") == [
        ["workspace-action", GAME_ID, "delete", None, True, "game-folder-ticket"]]
    assert not page.evaluate("id => Boolean(gameDevMock.folders[id])", GAME_ID)


def test_unverified_game_path_allows_only_list_removal(standalone):
    page = standalone()
    card = game_list(page)
    page.evaluate("""() => gameDevMock.deleteInfo = {ok:true, can_delete_files:false,
      folder_path:"C:/Not the game", delete_token:"must-not-use"}""")
    modal = choose_delete(page, card)
    expect(modal.locator("#delete-local-option")).to_be_hidden()
    expect(modal.locator("#delete-local-path")).to_be_empty()
    expect(modal.locator("#delete-local-hint")).to_contain_text("could not be verified")
    modal.locator("#confirm-delete").click()
    expect(card).to_have_count(0)
    expect(page.locator("#toasts")).to_have_text("Game deleted.")
    assert calls(page, "workspace-action") == [["workspace-action", GAME_ID, "delete", None]]
    assert page.evaluate("id => Boolean(gameDevMock.folders[id])", GAME_ID)


def test_rejected_checked_delete_does_not_remove_game_or_retry_stale_ticket(standalone):
    page = standalone()
    card = game_list(page)
    page.evaluate("() => gameDevMock.deleteError = 'delete_changed'")
    modal = choose_delete(page, card)
    modal.locator("#delete-local-folder").check()
    modal.locator("#confirm-delete").click()
    expect(page.locator("#toasts")).to_contain_text("The game folder changed")
    expect(page.locator("#toasts")).not_to_contain_text("Game deleted.")
    expect(modal).to_be_visible()
    expect(card).to_have_count(1)
    expect(modal.locator("#confirm-delete")).to_be_enabled()
    modal.locator("#confirm-delete").click()
    expect(page.locator("#toasts")).to_contain_text("verify the game folder again")
    assert len(calls(page, "workspace-action")) == 1


def test_account_lock_closes_game_delete_and_clears_the_path(standalone):
    page = standalone()
    modal = choose_delete(page, game_list(page))
    modal.locator("#delete-local-folder").check()
    page.evaluate("showWorkspace(false)")
    expect(modal).to_be_hidden()
    expect(modal.locator("#delete-local-path")).to_be_empty()
    assert not calls(page, "workspace-action")

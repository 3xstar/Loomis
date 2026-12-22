"""Plan discussion must be a real explicit action before generation."""
import pytest
from playwright.sync_api import expect

from test_desktop import browser
from test_gamedev_desktop import (
    FIRST, GAME_ID, brief_stage, calls, open_games, standalone,
)


@pytest.fixture
def isolated_database():
    pass


def test_game_plan_is_revised_then_approved_before_build_and_final(standalone):
    page = standalone()
    view = open_games(page)
    brief = view.locator("#local-games-request")
    brief.fill("Make a short platformer with a checkpoint")
    expect(view.locator("#game-workspace-steps li")).to_have_count(4)
    expect(view.locator('[data-game-stage="develop"]')).to_be_disabled()
    expect(view.locator('[data-game-stage="final"]')).to_be_disabled()

    view.locator("#local-games-review").click()
    expect(view.locator('[data-game-stage="plan"]')).to_have_attribute("aria-current", "step")
    assert not calls(page, "game-plan-start")
    assert not calls(page, "generate")
    view.locator("#local-games-plan-start").click()
    expect(view.locator("#local-games-plan")).to_contain_text("Fixture development plan.")
    assert len(calls(page, "game-plan-start")) == 1
    expect(view.locator('[data-game-stage="develop"]')).to_be_disabled()

    view.locator("#local-games-plan-feedback").fill("Make the last jump safer.")
    view.locator("#local-games-plan-revise").click()
    expect(view.locator("#local-games-plan")).to_contain_text("Revised development plan: Make the last jump safer.")
    first, revised = calls(page, "game-plan-start")
    assert revised[2]["parent_request_id"] == first[2]["request_id"]
    assert revised[2]["feedback"] == "Make the last jump safer."
    assert not calls(page, "generate")

    view.locator("#local-games-plan-approve").click()
    assert calls(page, "game-plan-approve") == [["game-plan-approve", GAME_ID, revised[2]["request_id"], "b" * 64]]
    if view.locator("#local-games-plan").is_visible():
        view.locator("#local-games-develop").click()
    expect(view.locator('[data-game-stage="develop"]')).to_have_attribute("aria-current", "step")
    assert not calls(page, "generate")

    # Changing the specification invalidates the previously approved snapshot.
    brief_stage(view)
    brief.fill("A different brief")
    expect(view.locator('[data-game-stage="develop"]')).to_be_disabled()
    view.locator("#local-games-review").click()
    expect(view.locator("#local-games-plan-start")).to_be_enabled()
    view.locator("#local-games-plan-start").click()
    expect(view.locator("#local-games-plan-approve")).to_be_enabled()
    view.locator("#local-games-plan-approve").click()
    if view.locator("#local-games-plan").is_visible():
        view.locator("#local-games-develop").click()
    view.locator("#local-games-build").click()
    approved = calls(page, "game-plan-approve")[-1]
    assert calls(page, "generate")[0][1]["approved_plan"] == {"request_id": approved[2], "digest": approved[3]}
    assert calls(page, "generate")[0][1]["request"] == "A different brief"
    page.evaluate("item => gameDevMock.finish({ok:true,state:'ready',revision:item})", FIRST)
    final = view.locator('[data-game-stage="final"]')
    expect(final).to_be_enabled()
    final.click()
    expect(final).to_have_attribute("aria-current", "step")
    expect(view.get_by_text(FIRST["project_path"], exact=True)).to_be_visible()
    assert not calls(page, "open")


@pytest.mark.parametrize("language,engine", [("ru", "godot4"), ("en", "roblox-studio"),
                                              ("ru", "unity"), ("en", "unreal")])
def test_optional_question_never_blocks_an_original_idea(standalone, language, engine):
    page = standalone(language=language, windows=True)
    view = open_games(page, engine)
    page.evaluate("""() => {
        const api = window.pywebview.api;
        const start = api.game_dev_plan_start;
        api.game_dev_plan_start = async (...args) => {
            const result = await start(...args);
            if (!args[1].feedback) Object.assign(result.plan, {
                state:"ready", question:"Какой жанр?", text:"Реализовать идею из ТЗ."
            });
            return result;
        };
    }""")
    idea = "Воспоминания ветра растут в тишине, а при движении меняют прошлое."
    view.locator("#local-games-request").fill(idea)
    view.locator("#local-games-review").click()
    view.locator("#local-games-plan-start").click()
    expect(view.locator("#local-games-plan-heading")).to_have_text(
        "План по ТЗ" if language == "ru" else "Plan based on your brief")
    expect(view.locator("#local-games-plan-question")).to_have_text("Какой жанр?")
    expect(view.locator("#local-games-plan-status")).to_contain_text(
        "без ответа" if language == "ru" else "without answering")
    expect(view.locator("#local-games-plan-approve")).to_be_enabled()
    expect(view.locator("#local-games-plan-revise")).to_be_disabled()
    expect(view.locator('[data-game-stage="develop"]')).to_be_disabled()
    assert not calls(page, "generate")
    view.locator("#local-games-plan-approve").click()
    if view.locator("#local-games-plan").is_visible():
        view.locator("#local-games-develop").click()
    view.locator("#local-games-build").click()
    first, = calls(page, "game-plan-start")
    data = calls(page, "generate")[0][1]
    assert data.get("engine", "godot4") == engine and data["source_project"] is True
    assert data["approved_plan"]["request_id"] == first[2]["request_id"]
    assert data["request"] == idea and "universal" not in data and "genre" not in data

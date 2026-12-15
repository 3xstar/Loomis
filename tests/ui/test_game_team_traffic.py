"""Model lamps reflect read-only progress, never a global build guess."""
import pytest
from playwright.sync_api import expect

from test_desktop import browser
from test_gamedev_desktop import (
    FIRST, GAME_ID, brief_stage, calls, choose_models, develop_stage,
    game_workspace, open_existing, standalone, start_creation,
)


@pytest.fixture
def isolated_database():
    pass


def set_progress(page, phase, rows, request_id="active-run"):
    page.evaluate("""([state, agents, request_id]) => {
        gameDevMock.traffic = {ok:true, state, request_id, agents:agents.map(
            ([id,status,last_error]) => ({id,status,last_error:last_error ?? null}))};
    }""", [phase, rows, request_id])


def start_with_team(standalone):
    item = {**FIRST, "team": {"preset_id": 7, "reviewer_ids": [8, 9]}}
    page = standalone(clock=True, initial=[item])
    page.evaluate("""() => {
      pywebview.api.game_dev_models = async () => ({ok:true, models:[
        {id:7,name:'Lead fixture'}, {id:8,name:'Level designer'}, {id:9,name:'Playtest advisor'}]});
      gameDevMock.traffic = {ok:true, request_id:null, state:null, agents:[]};
      pywebview.api.game_dev_progress = async game => {
        gameDevMock.calls.push(['team-traffic', game]);
        return gameDevMock.traffic;
      };
    }""")
    return page, open_existing(page, "Skyline")


def open_team(view):
    view.locator("#local-games-team-button").click()
    return view.page.locator("#workspace-team-modal")


def lamp(team, name):
    return team.locator(".agent-card").filter(has_text=name).locator(".traffic-light")


def test_game_team_shows_each_models_actual_state_while_generation_waits(standalone):
    page, view = start_with_team(standalone)
    team = open_team(view)
    expect(lamp(team, "Lead fixture")).to_have_attribute("data-state", "sleeping")
    page.wait_for_function("() => gameDevMock.calls.some(row => row[0] === 'team-traffic')")
    team.locator(".close-modal").click()
    brief_stage(view)
    view.locator("#local-games-request").fill("A collaborative revision")
    develop_stage(view)
    view.locator("#local-games-build").click()
    assert len(calls(page, "generate")) == 1

    set_progress(page, "running", [[7, "waiting"], [8, "working"], [9, "waiting"]])
    team = open_team(view)
    expect(lamp(team, "Lead fixture")).to_have_attribute("data-state", "waiting")
    expect(lamp(team, "Level designer")).to_have_attribute("data-state", "working")
    expect(lamp(team, "Level designer").locator(".signal-working")).to_have_css("opacity", "1")
    expect(lamp(team, "Playtest advisor")).to_have_attribute("data-state", "waiting")
    first = lamp(team, "Level designer")
    first.evaluate("el => el.dataset.originalNode = 'yes'")

    page.evaluate("() => gameDevMock.traffic = {ok:false, code:'connection'}")
    page.clock.fast_forward(1500)
    expect(first).to_have_attribute("data-state", "working")
    expect(first).to_have_attribute("title", "Working · Last confirmed status")

    set_progress(page, "running", [[7, "waiting"], [8, "completed"], [9, "working"]])
    page.clock.fast_forward(3100)
    expect(first).to_have_attribute("data-state", "completed")
    expect(first).to_have_attribute("title", "Task completed")
    expect(first).to_have_attribute("data-original-node", "yes")
    expect(lamp(team, "Playtest advisor")).to_have_attribute("data-state", "working")
    expect(lamp(team, "Lead fixture")).to_have_attribute("data-state", "waiting")

    set_progress(page, "rejected", [[7, "sleeping"], [8, "completed"], [9, "error"]])
    page.clock.fast_forward(1500)
    expect(lamp(team, "Playtest advisor")).to_have_attribute("data-state", "error")
    expect(lamp(team, "Lead fixture")).to_have_attribute("data-state", "sleeping")
    team.locator(".close-modal").click()
    reads = len(calls(page, "team-traffic"))
    page.clock.fast_forward(5000)
    assert len(calls(page, "team-traffic")) == reads
    assert {row[1] for row in calls(page, "team-traffic")} == {GAME_ID}
    assert len(calls(page, "generate")) == 1
    assert not calls(page, "resume")


def test_late_traffic_reply_does_not_change_another_games_team(standalone):
    page, view = start_with_team(standalone)
    page.evaluate("""id => {
      pywebview.api.game_dev_progress = async game => {
        if (game === id) return new Promise(resolve => {window.finishOldTraffic = resolve});
        return {ok:true, request_id:null, state:null, agents:[]};
      };
    }""", GAME_ID)
    team = open_team(view)
    page.wait_for_function("() => !!window.finishOldTraffic")
    team.locator(".close-modal").click()
    view.locator("#local-games-back").click()
    create = start_creation(page)
    choose_models(page, create.locator("#local-games-creation-models"))
    create.locator("#local-games-name").fill("Another game")
    create.locator("#local-games-create-submit").click()
    new_view = game_workspace(page)
    expect(new_view.locator("#game-workspace-title")).to_have_text("Another game")
    team = open_team(new_view)
    expect(lamp(team, "Lead fixture")).to_have_attribute("data-state", "sleeping")
    page.evaluate("""() => finishOldTraffic({ok:true,state:'running',request_id:'old',
      agents:[{id:7,status:'working'}]})""")
    expect(lamp(team, "Lead fixture")).to_have_attribute("data-state", "sleeping")
    assert not calls(page, "generate")

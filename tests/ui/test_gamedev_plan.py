from playwright.sync_api import expect

from test_gamedev_desktop import FIRST, browser, calls, isolated_database, open_games, standalone


def install_plan_bridge(page):
    page.evaluate("""() => {
      const state = gameDevMock;
      const api = pywebview.api;
      api.game_dev_plan_get = async () => ({ok:true, plan:state.plan || null});
      api.game_dev_plan_start = async (id, body) => {
        state.calls.push(["propose", id, body]);
        const workspace = state.workspaces[id];
        if (workspace.brief.trim() !== body.brief ||
            workspace.model_ids.join(',') !== body.model_ids.join(',')) {
          return {ok:false, code:'invalid_input'};
        }
        if (state.losePlanResponse) {
          state.losePlanResponse = false;
          throw Error('local response lost');
        }
        const revision = (state.plan?.revision || 0) + 1;
        state.plan = {...body, state:'ready', revision, digest:'digest-' + revision,
          text: body.feedback ? "Revised: " + body.feedback : "Build the opening scene.",
          responses:[{id:7, text:"Test the design first."}]};
        return {ok:true, plan:state.plan};
      };
      api.game_dev_plan_approve = async (id, request, digest) => {
        state.calls.push(["approve-plan", id, request, digest]);
        if (state.plan?.request_id !== request || state.plan.digest !== digest) return {ok:false};
        state.plan = {...state.plan, state:'approved'};
        return {ok:true, plan:state.plan};
      };
    }""")


def start_plan_discussion(page):
    install_plan_bridge(page)
    view = open_games(page)
    brief = view.locator("#local-games-request")
    brief.fill("Opening scene")
    view.locator("#local-games-review").click()
    expect(view.locator("#local-games-plan-title")).to_have_text("Plan discussion")
    expect(view.locator("#local-games-plan-start")).to_be_enabled()
    return view


def test_game_plan_revision_approval_and_final_open_real_saved_build(standalone):
    page = standalone(godot=r"C:\Godot.exe")
    view = start_plan_discussion(page)
    develop = view.locator('[data-game-stage="develop"]')
    final = view.locator('[data-game-stage="final"]')
    expect(develop).to_be_disabled()
    expect(final).to_be_disabled()
    assert not calls(page, "propose")  # Opening the panel doesn't run a model.
    view.locator("#local-games-plan-start").click()
    expect(view.locator("#local-games-plan-proposal-text")).to_have_text("Build the opening scene.")
    view.locator("#local-games-plan-feedback").fill("Add two checkpoints")
    view.locator("#local-games-plan-revise").click()
    expect(view.locator("#local-games-plan-proposal-text")).to_have_text("Revised: Add two checkpoints")
    assert calls(page, "propose")[1][2]["parent_request_id"] == calls(page, "propose")[0][2]["request_id"]
    expect(develop).to_be_disabled()
    view.locator("#local-games-plan-approve").click()
    expect(develop).to_be_enabled()
    view.locator("#local-games-develop").click()
    view.locator("#local-games-build").click()
    assert calls(page, "generate")[0][1]["approved_plan"] == {
        "request_id": calls(page, "propose")[1][2]["request_id"],
        "digest": "digest-2",
    }
    page.evaluate("item => gameDevMock.finish({ok:true,state:'ready',revision:item})", FIRST)
    expect(final).to_be_enabled()
    expect(develop).to_have_attribute("aria-current", "step")
    final.click()
    expect(view.locator("#local-games-result-title")).to_have_text("Final")
    expect(view.locator("#local-games-result-name")).to_have_text(FIRST["title"])
    expect(view.locator("#local-games-playtest")).to_contain_text("not run")
    expect(view.locator("#local-games-open-godot")).to_be_enabled()
    view.locator("#local-games-confirm-build").click()
    expect(page.locator("#game-stage-tag")).to_have_attribute("data-phase", "complete")
    expect(view.locator("#local-games-confirm-build")).to_have_text("Return to review")


def test_game_plan_transport_ambiguity_reuses_original_request_only_on_explicit_retry(standalone):
    page = standalone()
    view = start_plan_discussion(page)
    page.evaluate("gameDevMock.losePlanResponse = true")
    start = view.locator("#local-games-plan-start")
    start.click()
    expect(view.locator("#local-games-plan-status")).to_contain_text("could not be confirmed")
    view.locator("#local-games-plan-check").click()
    expect(start).to_be_enabled()
    assert len(calls(page, "propose")) == 1
    start.click()
    expect(view.locator("#local-games-plan-proposal-text")).to_have_text("Build the opening scene.")
    assert calls(page, "propose")[0][2] == calls(page, "propose")[1][2]
    view.locator("#local-games-plan-approve").click()
    expect(view.locator("#local-games-develop")).to_be_visible()
    view.locator('[data-game-stage="brief"]').click()
    view.locator("#local-games-request").fill("A changed opening")
    expect(view.locator('[data-game-stage="develop"]')).to_be_disabled()
    assert len(calls(page, "propose")) == 2

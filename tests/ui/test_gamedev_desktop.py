"""Desktop GameDev UI driven through a native-bridge double. No auth/backend or model."""

import json
import re
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from test_desktop import ASSETS, ORIGIN, browser, desktop


GAME_ID = "game-test-parkour"
REV_1 = "rev-1234567890abcdef"
REV_2 = "rev-234567890abcdef1"
MODEL = "fixture:latest"
GODOT = r"C:\Tools\Godot_v4.7.2-stable_win64.exe"
ROOT = r"C:\Local\LoomisGameDev\games"
BG_NAME = "sky <b>blue</b>.png"
SOUND_NAME = "chime.wav"
ROBLOX = r"C:\Local\LoomisGameDev\exports\roblox\game-test-parkour\rev-1234567890abcdef\parkour.rbxlx"


def record(revision, title, created):
    return {
        "game_id": GAME_ID, "revision_id": revision, "title": title, "created_at": created,
        "project_path": ROOT + "\\" + GAME_ID + "\\" + revision + r"\project.godot",
        "playtest": "not_run",
    }


FIRST = record(REV_1, "Skyline", "2026-01-02T03:04:05Z")
SECOND = record(REV_2, "Skyline II", "2026-01-02T03:05:06Z")


@pytest.fixture
def isolated_database():
    pass


def native_bridge(*, pending_session=False, initial=(), busy=False, godot=None, windows=False, studio=None, environment_ready=True):
    state = {
        "pendingSession": pending_session, "revisions": list(initial), "busy": busy,
        "model": MODEL, "godotPath": godot, "chosenGodot": GODOT, "buildRoot": ROOT,
        "assets": {
            "background": {"token": "1" * 32, "name": BG_NAME},
            "checkpoint_sound": {"token": "2" * 32, "name": SOUND_NAME},
        },
        "calls": [], "workspaces": {}, "folders": {}, "materialRows": {}, "gameNotes": {}, "environmentReady": environment_ready,
        "windows": windows, "studio": studio,
        "roblox": ROBLOX,
    }
    return "window.gameDevMock = " + json.dumps(state) + ";\n" + r"""
    (() => {
      const state = window.gameDevMock;
      const push = (method, ...args) => state.calls.push([method, ...args]);
      window.pywebview = {api: {
        load_preferences: async () => ({}),
        load_session: async () => state.pendingSession ? new Promise(() => {}) : null,
        save_preferences: async () => true,
        save_session: async () => true,
        clear_session: async () => true,
        game_dev_bootstrap: async () => {
          push("bootstrap");
          return {ok: true, godot_path: state.godotPath, build_root: state.buildRoot,
                  pending: state.pending, guidance: state.guidance, busy: state.busy, revisions: state.revisions,
                  studio_supported: state.windows, studio_path: state.studio, workspaces:Object.values(state.workspaces)};
        },
        game_dev_catalog: async () => {
          push("catalog");
          return {ok:true, revisions:state.revisions, workspaces:Object.values(state.workspaces)};
        },
        game_dev_models: async () => {
          push("models");
          return {ok:true, models:[{id:7,name:state.model}]};
        },
        game_dev_resume_design: async (retry) => {
          push("resume", retry);
          const result = state.resumed;
          if (result?.revision) {
            state.revisions.unshift(result.revision);
            state.pending = null;
          }
          return result ?? {ok:true, state:"running"};
        },
        game_dev_save_guidance: async (id, text) => {
          push("guidance-save", id, text);
          state.guidance = {request_id:id, text, state:"saved"};
          return {ok:true, guidance:state.guidance};
        },
        game_dev_apply_guidance: async id => {
          push("guidance-apply", id);
          const result = state.applied;
          if (result?.revision) state.revisions.unshift(result.revision);
          return result;
        },
        game_dev_clear_guidance: async id => {
          push("guidance-close", id);
          state.guidance = null;
          return {ok:true};
        },
        game_dev_check_team: async ({preset_ids, manual}) => {
          push("team-check", preset_ids || [], Boolean(manual));
          if (manual) return {ok:true, state:"ready", models:[{id:33, name:manual.name, state:"ready"}]};
          return {ok:true, state:"ready", models:preset_ids.map(id => ({id, name:String(id), state:"ready"}))};
        },
        game_dev_plan_get: async game => ({ok:true, plan:state.plans?.[game] || null}),
        game_dev_plan_start: async (game, options) => {
          push("game-plan-start", game, options);
          state.plans ||= {};
          const prior = state.plans[game];
          const plan = state.plans[game] = {
            request_id:options.request_id, state:"ready", prior_revision:options.prior_revision, brief:options.brief, dimension:state.workspaces[game]?.dimension,
            model_ids:options.model_ids, revision:(prior?.revision || 0) + 1,
            digest:(prior ? "b" : "a").repeat(64), feedback:options.feedback || null,
            text:options.feedback ? "Revised development plan: " + options.feedback
              : "Fixture development plan. Build and verify the first playable level.",
            responses:[{id:options.model_ids[0],text:"Start by validating the player controls."}],
            known_tokens:12, usage_unknown:false,
          };
          return {ok:true, plan};
        },
        game_dev_plan_approve: async (game, request, digest) => {
          push("game-plan-approve", game, request, digest);
          const plan = state.plans?.[game];
          if (!plan || plan.state !== "ready" || plan.request_id !== request || plan.digest !== digest) {
            return {ok:false, code:"plan_stale"};
          }
          plan.state = "approved";
          return {ok:true, plan};
        },
        game_dev_stats: async () => ({ok:true, total_tokens:46, duration_seconds:7, completed_steps:3, builds:2,
          agents:[{agent_id:7,name:state.model,model:"fixture",tokens:30,contribution_percent:66.7},
            {agent_id:8,name:"Level designer",tokens:16,contribution_percent:33.3}]}),
        game_dev_check_model: async (id) => {
          push("probe", id);
          return state.probeReply || {ok:true, state:"responded", http_status:405};
        },
        game_dev_select_godot: async () => {
          push("select_godot");
          state.godotPath = state.chosenGodot;
          return {ok: true, godot_path: state.godotPath, cancelled: false};
        },
        game_dev_select_studio: async () => {
          push("pick-studio");
          state.studio = "C:/Local Editors/RobloxStudioBeta.exe";
          return {ok:true, studio_path:state.studio};
        },
        game_dev_open_studio: async (gameId, revisionId) => {
          push("open-studio", gameId, revisionId);
          return {ok:true};
        },
        game_dev_reveal: async (gameId, revisionId) => {
          push("reveal", gameId, revisionId);
          return {ok:true};
        },
        game_dev_select_asset: async (role) => {
          push("select_asset", role);
          return {ok: true, asset: state.assets[role] ?? null};
        },
        game_dev_editor_environment: async engine => {
          push("environment", engine);
          return {ok: true, found: state.environmentReady || (engine === "godot4" ? Boolean(state.godotPath) : Boolean(state.studio))};
        },
        game_dev_choose_location: async () => ({ok:true, key:"native-key", path:"C:/My Games"}),
        game_dev_workspace_action: async (id, action, title, deleteFiles, ticket) => {
          if (action === "delete_info") {
            push("delete-info", id);
            return state.deleteInfo || {ok:true, folder_path:state.folders[id], can_delete_files:true,
              delete_token:"game-folder-ticket"};
          }
          if (deleteFiles) push("workspace-action", id, action, title, deleteFiles, ticket);
          else push("workspace-action", id, action, title);
          if (action === "rename") state.workspaces[id].title = title;
          if (action === "delete") {
            if (state.deleteError) return {ok:false, code:state.deleteError};
            if (deleteFiles && ticket === "game-folder-ticket") delete state.folders[id];
            delete state.workspaces[id];
            state.revisions = state.revisions.filter(item => item.game_id !== id);
          }
          return {ok:true, title, ...(deleteFiles ? {files_deleted:true} : {})};
        },
        game_dev_create_workspace: async (title, engine, ids, location, dimension) => {
          if (location) push("location", location);
          push("create", title, engine, ids);
          const game_id = Object.keys(state.workspaces).length ? "game-other-draft" : "game-test-parkour";
          const workspace = {title, engine, dimension, game_id, brief:"", model_ids:ids};
          state.workspaces[game_id] = workspace;
          const folder_path = location ? "C:/My Games/" + title : state.buildRoot + "\\" + title;
          state.folders[game_id] = folder_path;
          return {ok:true, workspace, folder_path, materials:[]};
        },
        game_dev_workspace: async id => {
          const build = state.revisions.find(item => item.game_id === id);
          const workspace = state.workspaces[id] || {...build, brief:"",
            model_ids:build?.team ? [build.team.preset_id, ...build.team.reviewer_ids] : [7]};
          return {ok:true, workspace, folder_path:state.folders[id] || state.buildRoot + "\\" + id,
                  notes:state.gameNotes[id] || [], materials:state.materialRows[id] || []};
        },
        game_dev_note: async (id, action, note, text) => {
          push("note", id, action, note, text);
          let notes = state.gameNotes[id] ||= [];
          if (action === "add") notes.push({id:"note-" + notes.length, text});
          if (action === "edit") notes.find(row => row.id === note).text = text;
          if (action === "remove") notes = state.gameNotes[id] = notes.filter(row => row.id !== note);
          return {ok:true, notes};
        },
        game_dev_save_workspace: async (id, brief, ids) => {
          push("save-draft", id, brief, ids);
          if (state.workspaces[id]) {
            if (brief !== null) state.workspaces[id].brief = brief;
            if (ids !== null) state.workspaces[id].model_ids = ids;
          }
          return {ok:true};
        },
        game_dev_material: async (id, parent, action, name) => {
          push("material", id, parent, action, name);
          const rows = state.materialRows[id] ||= [];
          if (action === "remove") {
            state.materialRows[id] = rows.filter(row => JSON.stringify(row.path) !== JSON.stringify([...parent, name]));
            return {ok:true, materials:state.materialRows[id]};
          }
          rows.push({path:[...parent, name || "chime.wav"], directory:action === "folder"});
          return {ok:true, materials:rows};
        },
        game_dev_generate: (options) => {
          push("generate", options);
          return new Promise(resolve => {
            state.finish = result => {
              if (result.revision) state.revisions.unshift(result.revision);
              state.finish = null;
              resolve(result);
            };
          });
        },
        game_dev_open: async (gameId, revisionId) => {
          push("open", gameId, revisionId);
          return state.godotPath ? {ok: true} : {ok: false, code: "no_godot"};
        },
        game_dev_export_roblox: async (gameId, revisionId) => {
          push("export_roblox", gameId, revisionId);
          return {ok: true, place_path: state.roblox};
        },
      }};
    })();
    """


@pytest.fixture
def standalone(browser):
    contexts = []

    def make(language="en", width=1040, height=690, scale=100, signed_in=True, clock=False, motion="reduce", **native):
        context = browser.new_context(
            viewport={"width": width, "height": height}, reduced_motion=motion,
            service_workers="block",
        )
        page = context.new_page()
        page.set_default_timeout(5000)
        if clock:
            page.clock.install()
        errors = []
        unexpected = []

        def routes(route):
            target = urlsplit(route.request.url)
            asset = (ASSETS / (target.path.removeprefix("/static/").lstrip("/") or "index.html")).resolve()
            if target.path == "/api/hub/models":
                return route.fulfill(json=[{"id": ident, "name": label, "adapter_type": "openai",
                    "config_json": {"model": label}} for ident, label in [
                        (7, MODEL), (8, "Level designer"), (9, "Playtest advisor"), (10, "Spare")]])
            if target.path == "/api/hub/presets":
                return route.fulfill(json=[
                    {"id": 1, "name": "Fixture team", "models": [{"id": ident} for ident in (7, 8, 9)]},
                    {"id": 2, "name": "Unsupported", "models": [{"id": 99}]},
                ])
            if f"{target.scheme}://{target.netloc}" == ORIGIN and asset.is_relative_to(ASSETS) and asset.is_file():
                route.fulfill(path=asset)
            else:
                unexpected.append(route.request.url)
                route.abort()

        def socket(route):
            unexpected.append(route.url)
            route.close()

        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", routes)
        page.route_web_socket("**/*", socket)
        page.add_init_script(
            f"localStorage.setItem('loomis-language', {json.dumps(language)});"
            f"localStorage.setItem('loomis-interface-scale', {json.dumps(str(scale))});"
        )
        if not native.pop("web_only", False):
            page.add_init_script(native_bridge(**native))
        contexts.append((context, errors, unexpected))
        page.goto(ORIGIN)
        if signed_in:
            page.evaluate("showWorkspace(true)")  # Auth transition, with no Relay in this fixture.
        return page

    yield make
    for context, errors, unexpected in contexts:
        context.close()
        assert not errors
        assert not unexpected, "Local games must not use web auth, Relay or external requests"


def show_library(page):
    library = page.locator("#game-library")
    if not library.is_visible():
        page.locator("#workspace-games").click()
    expect(library).to_be_visible()
    return library


def start_creation(page, engine="godot4"):
    library = show_library(page)
    library.locator("#game-library-create").click()
    dialog = page.locator("#local-games-dialog")
    expect(dialog).to_be_visible()
    dialog.locator(f"[data-engine={engine}]").click()
    expect(dialog.locator("#local-games-create")).to_be_visible()
    return dialog


def choose_models(page, block, ids=(7,)):
    block.locator('[data-model-mode=hub]').click()
    picker = page.locator("#project-model-dialog")
    for ident in ids:
        picker.locator(f'label:has(input[value="{ident}"])').click()
    picker.locator("#project-picker-done").click()
    expect(picker).not_to_be_visible()


def choose_manual_game_models(form):
    form.locator("#local-games-creation-models [data-model-mode=manual]").click()


def close_game_model_recovery(page):
    picker = page.locator("#agent-modal")
    expect(picker.locator("#agent-form")).to_be_visible()
    picker.locator(".close-modal").click()



def game_workspace(page):
    view = page.locator("#game-workspace-page")
    expect(view.locator("#local-games-workflow")).to_be_visible()
    expect(page.locator("#local-games-dialog")).to_be_hidden()
    return view


def open_games(page, engine="godot4"):
    library = show_library(page)
    library.locator("#game-library-create").click()
    dialog = page.locator("#local-games-dialog")
    if not page.locator("#game-workspace-page").is_visible():
        expect(dialog).to_be_visible()
        dialog.locator(f"[data-engine={engine}]").click()
        choose_models(page, dialog.locator("#local-games-creation-models"))
        dialog.locator("#local-games-name").fill("QA game")
        dialog.locator("#local-games-create-submit").click()
    return game_workspace(page)


def open_existing(page, name):
    library = show_library(page)
    library.locator(".game-library-card").filter(has_text=name).click()
    return game_workspace(page)


def brief_stage(view):
    if not view.locator("#local-games-request").is_visible():
        view.locator('[data-game-stage="brief"]').click()


def develop_stage(view):
    develop = view.locator('[data-game-stage="develop"]')
    if view.locator("#local-games-build-actions").is_visible() and view.locator("#local-games-build").is_enabled():
        return
    plan_stage = view.locator('[data-game-stage="plan"]')
    # Older saved builds remain openable without models; the planning
    # workflow is only required by tests asking to generate fresh work.
    if not view.locator("#local-games-model").input_value():
        if not view.locator("#local-games-build-actions").is_visible():
            develop.click()
        return
    if not view.locator("#local-games-plan").is_visible():
        plan_stage.click()
    new_plan = view.locator("#local-games-plan-start")
    approve = view.locator("#local-games-plan-approve")
    proceed = view.locator("#local-games-develop")
    # Wait until any previously saved plan has been read.
    view.page.wait_for_function("""() => ['plan-start','plan-approve','develop'].some(id => {
      const button = document.getElementById('local-games-' + id);
      return button && !button.disabled && button.getClientRects().length;
    })""")
    if proceed.is_visible() and proceed.is_enabled():
        proceed.click()
        return
    if new_plan.is_visible() and new_plan.is_enabled():
        new_plan.click()
    if approve.is_visible():
        approve.click()
    if view.locator("#local-games-plan").is_visible():
        proceed.click()


def calls(page, method):
    return page.evaluate("method => window.gameDevMock.calls.filter(call => call[0] === method)", method)


def test_roblox_export_uses_selected_revision_and_shows_local_file(standalone):
    page = standalone(initial=(FIRST, SECOND))
    dialog = open_existing(page, "Skyline II")
    button = dialog.get_by_role("button", name="Export for Roblox Studio")
    expect(button).to_be_enabled()
    revision = dialog.get_by_role("combobox", name="Continue from build")
    revision.select_option(REV_1)
    button.click()
    expect(dialog.get_by_text(ROBLOX, exact=True)).to_be_visible()
    expect(dialog.get_by_role("status")).to_contain_text("Studio was not launched")
    assert calls(page, "export_roblox") == [["export_roblox", GAME_ID, REV_1]]
    assert not calls(page, "open") and not calls(page, "generate")
    revision.select_option(REV_2)
    expect(dialog.get_by_text(ROBLOX, exact=True)).not_to_be_visible()


def test_build_and_revise_in_account_workspace(standalone):
    page = standalone(environment_ready=False)
    expect(page.locator("#auth-screen")).to_be_hidden()
    create = start_creation(page)
    create.locator("#local-games-environment-pick").click()
    expect(create.locator("#local-games-environment-state")).to_have_text("Editor found.")
    choose_models(page, create.locator("#local-games-creation-models"))
    create.locator("#local-games-name").fill("QA game")
    create.locator("#local-games-create-submit").click()
    dialog = game_workspace(page)
    expect(dialog.locator("#local-games-model")).to_have_value("7")
    brief_stage(dialog)
    open_game_materials(dialog)
    dialog.locator("#local-games-material-add").click()
    expect(dialog.get_by_text(SOUND_NAME, exact=True)).to_be_visible()
    assert calls(page, "material")[-1][2:] == [[], "import", None]

    brief = "Three platforms and a checkpoint in the middle."
    brief_stage(dialog)
    dialog.locator("#local-games-request").fill(brief)
    develop_stage(dialog)
    dialog.get_by_role("button", name="Build game", exact=True).click()
    expect(dialog.get_by_role("status")).to_contain_text("Saving the brief")
    expect(dialog.get_by_role("button", name="Build game", exact=True)).to_be_disabled()
    approved = calls(page, "game-plan-approve")[-1]
    assert calls(page, "generate") == [["generate", {
        "preset_id": 7, "request": brief, "source_project": True, "game_id": GAME_ID,
        "approved_plan": {"request_id": approved[2], "digest": approved[3]},
    }]]

    # Leaving the workspace does not cancel the native job or send another request.
    dialog.locator("#local-games-back").click()
    expect(dialog).not_to_be_visible()
    dialog = open_games(page)
    expect(dialog.get_by_role("status")).to_contain_text("Saving the brief")
    assert len(calls(page, "generate")) == 1
    page.evaluate("item => window.gameDevMock.finish({ok:true, state:'ready', revision:item})", FIRST)

    expect(dialog.get_by_role("status")).to_contain_text("Build saved.")
    expect(dialog.get_by_role("combobox", name="Continue from build", exact=True)).to_have_value(REV_1)
    expect(dialog.get_by_text(FIRST["project_path"], exact=True)).to_be_visible()
    expect(dialog.get_by_text("Playtest not run.")).to_be_visible()
    assert not calls(page, "open")

    dialog.get_by_role("button", name="Open in Godot").click()
    expect(dialog.get_by_role("status")).to_have_text("Requested to open this revision in Godot. When the editor opens, press F5.")
    expect(dialog.get_by_text("Playtest not run.")).to_be_visible()
    assert calls(page, "open") == [["open", GAME_ID, REV_1]]

    change = "Make the last jump longer."
    brief_stage(dialog)
    dialog.get_by_label("What should change in this game?").fill(change)
    develop_stage(dialog)
    dialog.get_by_role("button", name="Build new revision").click()
    expect(dialog.get_by_role("status")).to_contain_text("Saving the brief")
    approved = calls(page, "game-plan-approve")[-1]
    assert calls(page, "generate")[-1] == ["generate", {
        "preset_id": 7, "request": change, "source_project": True,
        "game_id": GAME_ID, "prior_revision": REV_1,
        "approved_plan": {"request_id": approved[2], "digest": approved[3]},
    }]
    page.evaluate("item => window.gameDevMock.finish({ok:true, state:'ready', revision:item})", SECOND)
    expect(dialog.get_by_role("combobox", name="Continue from build", exact=True)).to_have_value(REV_2)
    expect(dialog.get_by_text(SECOND["project_path"], exact=True)).to_be_visible()
    dialog.get_by_role("combobox", name="Continue from build", exact=True).select_option(REV_1)
    expect(dialog.get_by_text(FIRST["project_path"], exact=True)).to_be_visible()


def test_russian_narrow_layout_keeps_failed_revision_draft_and_material(standalone):
    page = standalone(language="ru", width=360, height=620, scale=125, initial=[FIRST])
    dialog = open_existing(page, "Skyline")
    assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    box = dialog.bounding_box()
    assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= 360
    brief_stage(dialog)
    open_game_materials(dialog)
    dialog.locator("#local-games-material-add").click()
    expect(dialog.get_by_text(SOUND_NAME, exact=True)).to_be_visible()
    brief = "Подними последнюю платформу."
    brief_stage(dialog)
    dialog.get_by_label("Что изменить в этой игре?").fill(brief)
    develop_stage(dialog)
    dialog.get_by_role("button", name="Собрать новую версию").click()
    page.evaluate("""() => window.gameDevMock.finish({
      ok:false, code:'invalid_input', error:'Model unavailable.'})""")
    expect(dialog.get_by_role("status")).to_contain_text("Проверьте выбранную модель")
    expect(dialog.get_by_text("Подробности", exact=True)).to_have_count(0)
    expect(dialog.get_by_text("Model unavailable.")).to_have_count(0)
    expect(dialog.get_by_label("Что изменить в этой игре?")).to_have_value(brief)
    brief_stage(dialog)
    expect(dialog.get_by_text(SOUND_NAME, exact=True)).to_be_visible()
    develop_stage(dialog)
    expect(dialog.get_by_role("combobox", name="Продолжить из сборки", exact=True)).to_have_value(REV_1)
    expect(dialog.get_by_role("button", name="Собрать новую версию")).to_be_enabled()
    assert len(calls(page, "generate")) == 1
    assert not calls(page, "open")


def test_busy_native_profile_refreshes_without_a_button(standalone):
    page = standalone(busy=True, clock=True)
    dialog = start_creation(page)
    expect(dialog.get_by_role("status")).to_contain_text("A build is already running on this PC.")
    submit = dialog.locator("#local-games-create-submit")
    expect(submit).to_be_enabled()
    dialog.locator("#local-games-name").fill("QA game")
    choose_manual_game_models(dialog)
    submit.click()
    assert calls(page, "create") == []
    page.evaluate("window.gameDevMock.busy = false")
    page.clock.fast_forward(12_001)
    expect(dialog.locator("#local-games-create-submit")).to_be_enabled()
    assert not calls(page, "generate")


def test_signed_out_native_window_has_no_game_entry(standalone):
    page = standalone(signed_in=False)
    expect(page.locator("#auth-screen")).to_be_visible()
    expect(page.locator("#workspace-games")).not_to_be_visible()
    assert not calls(page, "bootstrap")


def test_signout_closes_dialog_and_clears_previous_account_files(standalone):
    page = standalone(initial=(FIRST,))
    dialog = open_existing(page, "Skyline")
    expect(dialog.get_by_text(FIRST["project_path"], exact=True)).to_be_visible()
    page.evaluate("showWorkspace(false)")
    expect(dialog).not_to_be_visible()
    expect(page.locator("#workspace-games")).not_to_be_visible()
    assert page.locator("#local-games-result-path").text_content() == ""


def test_desktop_only_entry_not_exposed_in_ordinary_browser(standalone):
    page = standalone(web_only=True)
    expect(page.locator("#auth-screen")).to_be_hidden()
    expect(page.locator("#workspace-games")).not_to_be_visible()
    expect(page.locator("#new-project-button")).to_be_visible()


def test_signed_in_desktop_can_open_local_games_without_switching_projects(desktop):
    app = desktop()
    app.page.add_init_script(native_bridge(initial=[FIRST], godot=GODOT))
    app.start()
    project = app.page.locator("#project-list").get_by_role("button", name="Project A", exact=True)
    expect(project).to_have_attribute("aria-current", "true")
    dialog = open_existing(app.page, "Skyline")
    expect(dialog.get_by_text(FIRST["project_path"], exact=True)).to_be_visible()
    dialog.locator("#local-games-back").click()
    expect(dialog).not_to_be_visible()
    expect(project).to_be_hidden()
    app.page.locator("#workspace-projects").click()
    expect(app.page.locator("#project-library")).to_be_visible()
    expect(app.page.locator("#home-page")).to_be_hidden()
    expect(project).to_be_visible()
    expect(project).to_have_attribute("aria-current", "false")
    project.click()
    expect(project).to_have_attribute("aria-current", "true")
    expect(app.page.locator("#project-page")).to_be_visible()


def test_game_build_checks_saved_receipt_without_resending(standalone):
    page = standalone()
    dialog = open_games(page)
    brief_stage(dialog)
    dialog.locator("#local-games-request").fill("Keep this after the network breaks")
    develop_stage(dialog)
    dialog.get_by_role("button", name="Build game", exact=True).click()
    page.evaluate("""() => {
      gameDevMock.pending = {request: "Keep this after the network breaks"};
      gameDevMock.finish({ok:false, code:'connection'});
    }""")
    expect(dialog.get_by_role("status")).to_contain_text("The connection was lost")
    expect(dialog.locator("#local-games-request")).to_have_value("Keep this after the network breaks")
    page.evaluate('item => gameDevMock.resumed = {ok:true, state:"ready", revision:item}', FIRST)
    page.evaluate("window.dispatchEvent(new Event('online'))")
    expect(dialog.get_by_role("status")).to_contain_text("Build saved.")
    assert len(calls(page, "generate")) == 1
    assert calls(page, "resume") == [["resume", False]]

def test_live_game_guidance_waits_for_explicit_new_request(standalone):
    page = standalone()
    dialog = open_games(page)
    brief_stage(dialog)
    dialog.locator("#local-games-request").fill("Start a 2D parkour game")
    develop_stage(dialog)
    dialog.get_by_role("button", name="Build game", exact=True).click()
    page.evaluate("""() => {
      gameDevMock.finish({ok:true, state:'running', request_id:'base-request', guidance:null});
    }""")
    expect(dialog.get_by_text("Waiting for the model.", exact=False)).to_be_visible()
    editor = dialog.locator("#local-games-guidance-text")
    editor.fill("Shorter jumps please")
    dialog.get_by_role("button", name="Save guidance", exact=True).click()
    expect(dialog.get_by_text("Guidance saved. The current request will continue unchanged.")).to_be_visible()
    assert calls(page, "guidance-save") == [["guidance-save", "base-request", "Shorter jumps please"]]
    assert len(calls(page, "generate")) == 1
    assert not calls(page, "guidance-apply")
    page.evaluate("""item => {
      const current = gameDevMock.guidance;
      gameDevMock.resumed = {ok:true, state:'ready', revision:item,
          guidance:{...current, state:'ready', title:'Original track'}};
    }""", FIRST)
    if dialog.get_by_role("button", name="Check build", exact=True).is_visible():
        dialog.get_by_role("button", name="Check build", exact=True).click()
    apply = dialog.get_by_role("button", name="Add guidance to the brief", exact=True)
    expect(apply).to_be_visible()
    expect(dialog.get_by_text("Original track", exact=True)).to_be_visible()
    assert not calls(page, "guidance-apply")
    apply.click()
    expect(dialog.locator("#local-games-request")).to_have_value(re.compile("Shorter jumps please"))
    expect(dialog.locator("#local-games-build")).to_be_disabled()
    assert not calls(page, "guidance-apply")
    assert len(calls(page, "generate")) == 1
    develop_stage(dialog)
    dialog.get_by_role("button", name="Build new revision").click()
    assert "Shorter jumps please" in calls(page, "generate")[-1][1]["request"]
    page.evaluate("item => gameDevMock.finish({ok:true,state:'ready',revision:item})", SECOND)
    expect(dialog.get_by_role("combobox", name="Continue from build", exact=True)).to_have_value(REV_2)


def test_choose_roblox_and_revise_without_a_godot_build(standalone):
    page = standalone()
    dialog = open_games(page, "roblox-studio")
    brief_stage(dialog)
    expect(dialog.get_by_text("Files stay with the game on this PC.", exact=False)).to_have_count(0)
    expect(dialog.get_by_role("button", name="Select Godot")).to_be_hidden()
    brief_stage(dialog)
    dialog.locator("#local-games-request").fill("A Roblox parkour course")
    develop_stage(dialog)
    dialog.get_by_role("button", name="Build game", exact=True).click()
    roblox_first = {**FIRST, "project_path": ROBLOX, "engine": "roblox-studio"}
    page.evaluate("item => gameDevMock.finish({ok:true,state:'ready',revision:item})", roblox_first)
    expect(dialog.get_by_role("status")).to_contain_text("Roblox version saved")
    expect(dialog.get_by_text(ROBLOX, exact=True)).to_be_visible()
    expect(dialog.get_by_role("button", name="Open in Godot")).to_be_hidden()
    expect(dialog.get_by_role("button", name="Export for Roblox Studio")).to_be_hidden()
    assert calls(page, "generate")[0][1]["engine"] == "roblox-studio"
    brief_stage(dialog)
    dialog.get_by_label("What should change in this game?").fill("Make the finish higher")
    develop_stage(dialog)
    dialog.get_by_role("button", name="Build new revision").click()
    submitted = calls(page, "generate")[-1][1]
    assert submitted["engine"] == "roblox-studio" and submitted["prior_revision"] == REV_1
    roblox_second = {**SECOND, "project_path": ROBLOX.replace(REV_1, REV_2), "engine": "roblox-studio"}
    page.evaluate("item => gameDevMock.finish({ok:true,state:'ready',revision:item})", roblox_second)
    expect(dialog.get_by_role("combobox", name="Continue from build", exact=True)).to_have_value(REV_2)
    assert not calls(page, "open") and not calls(page, "export_roblox")

def test_reconnecting_game_only_checks_until_resend_is_explicit(standalone):
    page = standalone()
    dialog = open_games(page)
    brief_stage(dialog)
    dialog.locator("#local-games-request").fill("A request that never reached the backend")
    develop_stage(dialog)
    dialog.get_by_role("button", name="Build game", exact=True).click()
    page.evaluate("""() => {
      gameDevMock.pending = {request: "A request that never reached the backend", request_id:"saved"};
      gameDevMock.finish({ok:false, code:'connection'});
      gameDevMock.resumed = {ok:true, state:'not_found', request_id:'saved'};
    }""")
    expect(dialog.get_by_role("status")).to_contain_text("The connection was lost")
    page.evaluate("window.dispatchEvent(new Event('online'))")
    retry = dialog.get_by_role("button", name="Send saved brief", exact=True)
    expect(retry).to_be_enabled()
    page.evaluate("window.dispatchEvent(new Event('online'))")
    expect(retry).to_be_enabled()
    assert len(calls(page, "generate")) == 1
    assert calls(page, "resume") == [["resume", False]]
    page.evaluate('item => gameDevMock.resumed = {ok:true, state:"ready", revision:item}', FIRST)
    retry.click()
    expect(dialog.get_by_role("status")).to_contain_text("Build saved.")
    assert calls(page, "resume") == [["resume", False], ["resume", True]]
    assert len(calls(page, "generate")) == 1

def test_game_recovers_on_a_status_timer_without_browser_online_event(standalone):
    page = standalone()
    dialog = open_games(page)
    brief_stage(dialog)
    dialog.locator("#local-games-request").fill("Wait for a saved receipt")
    develop_stage(dialog)
    dialog.get_by_role("button", name="Build game", exact=True).click()
    page.evaluate("""item => {
      gameDevMock.pending = {request: "Wait for a saved receipt", request_id:"saved"};
      gameDevMock.finish({ok:false, code:'connection'});
      gameDevMock.resumed = {ok:true, state:'ready', revision:item};
    }""", FIRST)
    expect(dialog.get_by_role("status")).to_contain_text("The connection was lost")
    expect(dialog.get_by_role("status")).to_contain_text("Build saved.", timeout=7500)
    assert len(calls(page, "generate")) == 1
    assert calls(page, "resume") == [["resume", False]]

def test_game_form_has_no_model_diagnostics_or_permanent_material_disclaimer(standalone):
    page = standalone()
    dialog = open_games(page, "roblox-studio")
    expect(dialog.get_by_text("Model connection", exact=True)).to_have_count(0)
    expect(dialog.get_by_role("button", name="Check model address")).to_have_count(0)
    brief_stage(dialog)
    expect(dialog.get_by_text("Files stay with the game on this PC.", exact=False)).to_have_count(0)
    assert calls(page, "probe") == []
    assert calls(page, "generate") == []


@pytest.mark.parametrize("motion, count", [("no-preference", 1), ("reduce", 0)])
def test_engine_form_transition_respects_reduced_motion(standalone, motion, count):
    page = standalone(motion=motion)
    page.evaluate("""() => {
      const animate = Element.prototype.animate;
      window.engineTransitions = [];
      Element.prototype.animate = function(frames, opts) {
        if (this.id === 'local-games-create') engineTransitions.push(opts.duration);
        return animate.call(this, frames, opts);
      };
    }""")
    dialog = start_creation(page)
    expect(dialog.locator("#local-games-name")).to_be_focused()
    assert page.evaluate("engineTransitions") == [185] * count


def test_windows_studio_editor_picker_and_explicit_version_open(standalone):
    place = {**FIRST, "project_path": ROBLOX, "engine": "roblox-studio"}
    page = standalone(initial=[place], windows=True)
    dialog = open_existing(page, "Skyline")
    open_studio = dialog.get_by_role("button", name="Open in Roblox Studio", exact=True)
    expect(open_studio).to_be_disabled()
    dialog.locator("#local-games-setup > summary").click()
    expect(dialog.get_by_text("Studio was not found", exact=False)).to_be_visible()
    dialog.get_by_role("button", name="Select Roblox Studio", exact=True).click()
    expect(open_studio).to_be_enabled()
    assert not calls(page, "open-studio")
    open_studio.click()
    expect(dialog.get_by_role("status")).to_have_text("Requested to open this revision in Roblox Studio.")
    assert calls(page, "open-studio") == [["open-studio", GAME_ID, REV_1]]
    dialog.get_by_role("button", name="Show build folder", exact=True).click()
    expect(dialog.get_by_role("status")).to_have_text("Sent the build folder to File Explorer.")
    assert calls(page, "reveal") == [["reveal", GAME_ID, REV_1]]
    expect(dialog.get_by_text("Playtest not run.")).to_be_visible()


def test_workspace_switch_and_engine_picker_reveal_only_the_selected_form(standalone):
    page = standalone(width=1500, height=920)
    expect(page.locator("#home-page")).to_be_visible()
    expect(page.locator("#workspace-projects")).to_have_attribute("aria-pressed", "false")
    expect(page.locator("#new-project-button")).to_be_visible()
    expect(page.locator("#new-game-button")).to_be_hidden()
    show_library(page)
    expect(page.locator("#workspace-games")).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#new-project-button")).to_be_hidden()
    expect(page.locator("#new-game-button")).to_be_visible()
    page.locator("#new-game-button").click()
    dialog = page.get_by_role("dialog", name="Choose an engine")
    expect(dialog).to_be_visible()
    expect(page.locator("#local-games-form")).to_be_hidden()
    expect(page.locator("#local-games-build")).to_be_hidden()
    expect(dialog.locator("#local-games-refresh")).to_be_hidden()

    tiles = dialog.locator(".engine-tile")
    assert tiles.count() == 4
    geometry = tiles.evaluate_all("(tiles) => tiles.map(t => [t.offsetTop, t.offsetWidth, t.offsetHeight])")
    assert len({row[0] for row in geometry}) == 1
    assert all(abs(w - h) <= 1 for _, w, h in geometry)
    for name in ("Unity", "Unreal Engine"):
        expect(dialog.get_by_role("button", name=name, exact=True)).to_be_enabled()
    for icon in tiles.locator("img").all():
        assert icon.evaluate("(img) => img.complete && img.naturalWidth > 0")
    dialog.get_by_role("button", name="Godot 4").click()
    dialog = page.locator("#local-games-dialog")
    expect(dialog.locator("#local-games-name")).to_be_visible()
    expect(page.locator("#local-games-request")).to_be_hidden()
    expect(page.locator("#local-games-materials")).to_be_hidden()
    expect(dialog.locator("#local-games-create [data-model-mode]")).to_have_count(3)
    dialog.locator("#local-games-create-back").click()

    picker = page.get_by_role("dialog", name="Choose an engine")
    expect(picker.get_by_role("button", name="Godot 4")).to_be_focused()
    picker.get_by_role("button", name="Roblox Studio").click()
    expect(dialog.locator("#local-games-name")).to_be_visible()
    expect(page.locator("#local-games-studio-profile")).to_be_hidden()
    expect(page.locator("#local-games-request")).to_be_hidden()
    page.keyboard.press("Escape")
    expect(page.locator("#new-game-button")).to_be_focused()
    assert not calls(page, "generate")


def test_engine_picker_fits_narrow_mode(standalone):
    page = standalone(language="ru", width=360, height=620, scale=125)
    library = show_library(page)
    library.locator("#game-library-create").click()
    dialog = page.get_by_role("dialog", name="Выберите движок")
    expect(dialog).to_be_visible()
    assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    assert dialog.locator(".engine-grid").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    expect(dialog.get_by_role("button", name="Unreal Engine")).to_be_enabled()


def test_pending_roblox_build_is_reopened_in_its_own_form_without_resending(standalone):
    page = standalone()
    page.evaluate("""() => gameDevMock.pending = {
      request_id: "saved", request: "Keep my game", engine: "roblox-studio",
    }""")
    library = show_library(page)
    resume = library.get_by_role("button", name="Return to build")
    expect(resume).to_be_visible()
    resume.click()
    dialog = game_workspace(page)
    expect(dialog.locator("#local-games-request")).to_have_value("Keep my game")
    expect(dialog.locator("#local-games-godot-profile")).to_be_hidden()
    expect(dialog.get_by_role("button", name="Build game", exact=True)).to_be_disabled()
    assert not calls(page, "generate")


def test_shelf_controls_and_games_empty_state(standalone):
    page = standalone(language="ru", width=1280, height=800)
    library = show_library(page)
    empty = library.locator("#game-library-empty")
    expect(empty).to_be_visible()
    expect(library.locator(".topbar").get_by_role("heading")).to_have_text("Игры")
    expect(library.locator(".topbar")).not_to_contain_text("Loomis GameDev")
    expect(library.get_by_role("heading", name="Пока нет игр")).to_be_visible()
    expect(page.locator("#sidebar-game-empty")).to_be_visible()

    game_button = page.locator("#new-game-button")
    expect(game_button).to_have_text("Создать игру")
    toggle = page.locator("#workspace-shelf-switch").bounding_box()
    button = game_button.bounding_box()
    assert abs(button["x"] - toggle["x"]) <= 1
    assert abs(button["width"] - toggle["width"]) <= 1
    game_button.click()
    expect(page.locator("#local-games-dialog").get_by_role("heading", name="Выберите движок")).to_be_visible()
    page.keyboard.press("Escape")
    expect(game_button).to_be_focused()

    page.locator("#workspace-projects").click()
    expect(game_button).to_be_hidden()
    expect(page.locator("#sidebar-game-empty")).to_be_hidden()
    project_button = page.locator("#new-project-button")
    expect(project_button).to_have_text("Создать проект")
    assert project_button.bounding_box() == button

    page.locator("#sidebar-toggle").click()
    expect(page.locator("#sidebar-toggle")).to_have_attribute("aria-expanded", "false")
    expect(project_button).to_be_visible()
    expect(game_button).to_be_hidden()
    show_library(page)
    expect(project_button).to_be_hidden()
    expect(game_button).to_be_visible()
    expect(page.locator("#sidebar-game-empty")).to_be_hidden()
    page.locator("#workspace-projects").click()
    page.locator("#sidebar-toggle").click()

    page.evaluate("(game) => window.gameDevMock.revisions.push(game)", FIRST)
    show_library(page)
    expect(library.locator(".game-library-card")).to_contain_text("Skyline")
    expect(empty).to_be_hidden()
    expect(page.locator("#sidebar-game-empty")).to_be_hidden()


def test_games_empty_not_shown_until_a_successful_load(standalone):
    page = standalone()
    page.evaluate("""() => {
      const bridge = window.pywebview.api;
      bridge.game_dev_bootstrap = () => new Promise(resolve => {
        window.completeLibrary = resolve;
      });
    }""")
    library = show_library(page)
    status = library.locator("#game-library-status")
    expect(status).to_have_text("Loading games…")
    expect(library.locator("#game-library-empty")).to_be_hidden()
    expect(page.locator("#sidebar-game-empty")).to_be_hidden()
    page.evaluate("window.completeLibrary({ok: false, code: 'unknown'})")
    expect(status).not_to_have_text("Loading games…")
    expect(status).not_to_have_text("")
    expect(library.locator("#game-library-empty")).to_be_hidden()
    expect(page.locator("#sidebar-game-empty")).to_be_hidden()


def test_project_empty_state_when_list_has_loaded(desktop):
    app = desktop(language="ru")
    app.immediate["projects"] = []
    app.page.goto(ORIGIN)
    expect(app.page.locator("#sidebar-project-empty")).to_have_text("Пока нет проектов")
    expect(app.page.locator("#sidebar-project-empty")).to_be_visible()
    assert app.page.locator("#new-project-button").bounding_box()["y"] < app.page.locator("#sidebar-project-empty").bounding_box()["y"]
    app.page.evaluate("loadProjects()")
    expect(app.page.locator("#sidebar-project-empty")).to_be_hidden()
    expect(app.page.get_by_role("button", name="Project A", exact=True)).to_be_visible()


def test_game_library_updates_visible_snapshot_without_a_model_or_refresh_button(standalone):
    page = standalone(clock=True)
    library = show_library(page)
    expect(library.locator("#game-library-empty")).to_be_visible()
    expect(library.get_by_role("button", name="Refresh list")).to_have_count(0)
    assert len(calls(page, "bootstrap")) == 1
    games = [{**FIRST, "game_id": f"game-{n}", "title": f"Game {n}",
              "created_at": f"2026-01-02T03:04:{n:02}Z"} for n in range(1, 7)]
    page.evaluate("(games) => { gameDevMock.revisions = games; }", games)
    page.clock.fast_forward(12_001)
    expect(library.locator(".game-library-card")).to_have_count(6)
    expect(page.locator("#sidebar-game-list button")).to_have_count(4)
    expect(page.locator("#sidebar-game-list button").first).to_have_attribute("aria-label", "Game 6")
    page.evaluate("() => { gameDevMock.revisions = []; }")
    page.clock.fast_forward(12_001)
    expect(library.locator("#game-library-empty")).to_be_visible()
    expect(page.locator("#sidebar-game-list button")).to_have_count(0)
    assert len(calls(page, "catalog")) == 2
    assert len(calls(page, "bootstrap")) == 1
    assert len(calls(page, "models")) == 1
    assert calls(page, "generate") == []


def test_primary_pages_and_home_actions_have_distinct_destinations(desktop):
    app = desktop()
    page = app.page
    page.add_init_script(native_bridge())
    app.start()
    snapshot = [{"id": n, "name": f"Project {chr(64 + n)}", "status": "ready_to_plan",
                 "team_editable": False} for n in range(1, 8)]
    page.route("**/api/projects", lambda route: route.fulfill(json=snapshot))
    page.locator("#workspace-projects").click()
    library = page.locator("#project-library")
    expect(library).to_be_visible()
    expect(library.locator(".project-item")).to_have_count(7)
    expect(page.locator("#home-page")).to_be_hidden()
    expect(page.locator("#project-list .project-item")).to_have_count(4)
    expect(page.locator("#project-list .project-item").first).to_have_attribute("aria-label", "Project A")
    snapshot[:] = snapshot[:-1]
    page.evaluate("window.dispatchEvent(new Event('online'))")
    expect(library.locator(".project-item")).to_have_count(6)
    expect(page.locator("#project-list").get_by_role("button", name="Project G")).to_have_count(0)
    library.get_by_role("button", name="Project B", exact=True).click()
    expect(page.locator("#current-project-name")).to_have_text("Project B")
    expect(page.locator("#project-list .project-item").first).to_have_attribute("aria-current", "true")
    page.locator("#brand-home").click()
    home = page.locator("#home-page")
    expect(home).to_be_visible()
    expect(library).to_be_hidden()
    expect(page.locator("#project-page")).to_be_hidden()
    expect(home.locator("#lighter-toggle")).to_be_visible()
    page.evaluate("""() => document.querySelector('#lighter-toggle')
      .dispatchEvent(new CustomEvent('lighterrestore', {detail: true}))""")
    # Existing accounts can resume the last workspace directly from Home.
    resume = home.get_by_role("button", name="Return to project")
    expect(resume).to_contain_text("Project B")
    resume.click()
    expect(page.locator("#project-page")).to_be_visible()
    expect(page.locator("#current-project-name")).to_have_text("Project B")
    page.locator("#brand-home").click()
    expect(home.get_by_role("button", name="Create game")).to_be_visible()
    expect(home.get_by_role("button", name="Set up models")).to_be_visible()
    expect(home.get_by_text("Quick start", exact=True)).to_have_count(0)
    home.get_by_role("button", name="Create game").click()
    expect(page.locator("#local-games-picker")).to_be_visible()
    page.keyboard.press("Escape")
    home.get_by_role("button", name="Set up models").click()
    expect(page.locator("#hub-page")).to_be_visible()
    page.get_by_role("button", name="Back to home").click()
    expect(home).to_be_visible()


def test_catalog_cards_load_only_the_selected_games_history_and_keep_the_exact_base(standalone):
    other = {**FIRST, "game_id": "other-game", "title": "Another game"}
    page = standalone(initial=[SECOND, other], godot=GODOT)
    page.evaluate("""(data) => {
        window.pywebview.api.game_dev_history = async game => {
          gameDevMock.calls.push(["history", game]);
          return {ok:true, revisions:game === data.a.game_id ? [data.b, data.a] : [data.other]};
        };
    }""", {"a": FIRST, "b": SECOND, "other": other})
    library = show_library(page)
    expect(library.locator(".game-library-card")).to_have_count(2)
    assert calls(page, "history") == []
    dialog = open_existing(page, "Skyline II")
    version = dialog.locator("#local-games-revision")
    expect(version.locator("option")).to_have_count(2)
    expect(version).to_have_value(REV_2)
    assert calls(page, "history") == [["history", GAME_ID]]
    version.select_option(REV_1)
    expect(dialog.locator("#local-games-result-path")).to_have_text(FIRST["project_path"])
    expect(dialog.locator("#local-games-refresh")).to_have_count(0)
    expect(version).to_have_value(REV_1)
    expect(version.locator("option")).to_have_count(2)
    assert calls(page, "history") == [["history", GAME_ID]]

    brief_stage(dialog)
    dialog.locator("#local-games-request").fill("Preserve the exact old base")
    develop_stage(dialog)
    dialog.get_by_role("button", name="Build new revision").click()
    call = calls(page, "generate")
    assert len(call) == 1
    assert call[0][1]["game_id"] == GAME_ID
    assert call[0][1]["prior_revision"] == REV_1
    page.evaluate("(revision) => gameDevMock.finish({ok:true,state:'ready', revision})", SECOND)


def test_late_history_does_not_replace_another_open_games_revision_choices(standalone):
    other = {**FIRST, "game_id": "other-game", "title": "Other game", "revision_id": "rev-4444444444444444"}
    page = standalone(initial=[SECOND, other], godot=GODOT)
    page.evaluate("""() => {
        window.pendingHistory = {};
        window.pywebview.api.game_dev_history = game => new Promise(resolve => {
          window.pendingHistory[game] = resolve;
        });
    }""")
    first = open_existing(page, "Skyline II")
    expect(first.locator("#local-games-revision")).to_be_disabled()
    first.locator("#local-games-back").click()
    second = open_existing(page, "Other game")
    expect(second.locator("#local-games-revision")).to_be_disabled()
    page.evaluate("""(other) => pendingHistory[other.game_id]({ok:true,revisions:[other]})""", other)
    expect(second.locator("#local-games-revision")).to_be_enabled()
    page.evaluate("(older) => pendingHistory[older.game_id]({ok:true,revisions:[older]})", FIRST)
    expect(second.locator("#local-games-revision")).to_have_value(other["revision_id"])
    expect(second.locator("#local-games-revision option")).to_have_count(1)
    assert calls(page, "generate") == []


def test_truncated_catalog_does_not_claim_the_library_is_empty(standalone):
    page = standalone()
    page.evaluate("""() => {
      const bootstrap = window.pywebview.api.game_dev_bootstrap;
      window.pywebview.api.game_dev_bootstrap = async compact => ({
        ...await bootstrap(), truncated: compact === true,
      });
    }""")
    library = show_library(page)
    expect(library.locator("#game-library-status")).to_have_text(
        "A very large library may not show every game or version."
    )
    expect(library.locator("#game-library-empty")).to_be_hidden()
    expect(page.locator("#sidebar-game-empty")).to_be_hidden()
    assert calls(page, "generate") == []


def test_game_library_search_filters_title_and_engine_without_fetching(standalone):
    games = [
        {**FIRST, "game_id": "game-one", "title": "Синий полёт"},
        {**FIRST, "game_id": "game-two", "title": "Skyline", "engine": "roblox-studio"},
    ]
    page = standalone(clock=True)
    page.evaluate("(games) => { gameDevMock.revisions = games; }", games)
    library = show_library(page)
    cards = library.locator(".game-library-card")
    expect(cards).to_have_count(2)
    query = library.get_by_role("searchbox", name="Search games")
    query.fill(" ПОЛЕТ   godot ")
    expect(cards).to_have_count(1)
    expect(cards).to_contain_text("Синий полёт")
    expect(page.locator("#sidebar-game-list button")).to_have_count(2)
    query.fill("roblox")
    expect(cards).to_contain_text("Skyline")
    query.fill("not present")
    expect(cards).to_have_count(0)
    expect(library.locator("#game-library-empty")).to_be_hidden()
    expect(library.get_by_role("status").filter(has_text="No matches in the loaded list.")).to_be_visible()
    query.press("Escape")
    expect(query).to_have_value("")
    expect(cards).to_have_count(2)
    query.fill("future")
    assert len(calls(page, "bootstrap")) == 1
    assert calls(page, "catalog") == []
    assert calls(page, "generate") == []
    page.evaluate("(game) => gameDevMock.revisions.push(game)", {**FIRST, "game_id": "game-new", "title": "Future"})
    page.clock.fast_forward(12_001)
    expect(cards).to_contain_text("Future")
    expect(query).to_be_focused()
    library.get_by_role("button", name="Clear search").click()
    expect(query).to_be_focused()
    expect(cards).to_have_count(3)
    query.fill("roblox")
    page.evaluate("showWorkspace(false); showWorkspace(true)")
    show_library(page)
    expect(query).to_have_value("")
    expect(cards).to_have_count(3)


def test_project_library_search_is_independent_of_sidebar_and_selected_project(desktop):
    app = desktop()
    page = app.page
    page.add_init_script(native_bridge())
    app.start()
    snapshot = [{"id": n, "name": name, "status": "ready_to_plan", "team_editable": False}
                for n, name in enumerate(("JavaScript", "Loomis", "Ёлка"), 1)]
    loads = []

    def catalogue(route):
        loads.append(route.request.url)
        route.fulfill(json=snapshot)

    page.route("**/api/projects", catalogue)
    page.locator("#workspace-projects").click()
    library = page.locator("#project-library")
    cards = library.locator(".project-item")
    expect(cards).to_have_count(3)
    query = library.locator("#project-library-query")
    before = len(loads)
    query.fill(" елка ")
    expect(cards).to_have_count(1)
    expect(cards).to_contain_text("Ёлка")
    expect(page.locator("#project-list .project-item")).to_have_count(3)
    query.fill("none")
    expect(cards).to_have_count(0)
    expect(library.locator("#project-library-no-matches")).to_be_visible()
    expect(library.locator("#project-library-empty")).to_be_hidden()
    assert len(loads) == before
    query.fill("LOOMIS")
    cards.click()
    expect(page.locator("#current-project-name")).to_have_text("Loomis")
    page.locator("#workspace-projects").click()
    expect(query).to_have_value("LOOMIS")
    expect(cards).to_have_count(1)
    cards.focus()
    snapshot[:] = [item for item in snapshot if item["id"] != 2]
    page.evaluate("window.dispatchEvent(new Event('online'))")
    expect(cards).to_have_count(0)
    expect(query).to_be_focused()
    query.press("Escape")
    expect(cards).to_have_count(2)


def test_closing_revision_dialog_returns_focus_to_replaced_filtered_card(standalone):
    page = standalone(initial=[FIRST], godot=GODOT)
    library = show_library(page)
    query = library.get_by_role("searchbox", name="Search games")
    query.fill("skyline")
    dialog = open_existing(page, "Skyline")
    original_card = library.locator(".game-library-card").element_handle()
    brief_stage(dialog)
    dialog.locator("#local-games-request").fill("Add another platform")
    develop_stage(dialog)
    dialog.get_by_role("button", name="Build new revision").click()
    page.evaluate("(revision) => gameDevMock.finish({ok:true,state:'ready', revision})", SECOND)
    replacement = library.locator(".game-library-card")
    expect(replacement).to_contain_text("Skyline II")
    assert original_card.evaluate("node => !node.isConnected")
    dialog.locator("#local-games-back").click()
    expect(replacement).to_be_focused()
    expect(query).to_have_value("skyline")


def test_godot_launch_failure_offers_editor_settings_and_keeps_old_base(standalone):
    page = standalone(initial=[SECOND, FIRST], godot=GODOT)
    dialog = open_existing(page, "Skyline II")
    version = dialog.locator("#local-games-revision")
    version.select_option(REV_1)
    brief = dialog.locator("#local-games-request")
    brief_stage(dialog)
    brief.fill("Keep my pending edits")
    develop_stage(dialog)
    page.evaluate("""() => {
      const open = pywebview.api.game_dev_open;
      pywebview.api.game_dev_open = async (...args) => {
        await open(...args);
        return {ok:false, code:'editor_launch_failed'};
      };
      window.originalGameOpen = open;
    }""")
    launch = dialog.get_by_role("button", name="Open in Godot", exact=True)
    launch.click()
    status = dialog.locator("#local-games-status")
    expect(status).to_contain_text("Could not start the editor. Your build is unchanged.")
    expect(dialog.locator("#local-games-godot")).to_be_focused()
    expect(version).to_have_value(REV_1)
    expect(brief).to_have_value("Keep my pending edits")
    assert calls(page, "open") == [["open", GAME_ID, REV_1]]
    assert calls(page, "generate") == []
    page.evaluate("() => { pywebview.api.game_dev_open = originalGameOpen; }")
    launch.click()
    expect(status).to_contain_text("When the editor opens, press F5.")
    expect(dialog.locator("#local-games-playtest")).to_have_text("Playtest not run.")
    assert calls(page, "open") == [["open", GAME_ID, REV_1], ["open", GAME_ID, REV_1]]


def test_removed_studio_can_be_reselected_without_a_new_build(standalone):
    place = {**FIRST, "engine": "roblox-studio", "project_path": ROOT + r"\parkour.rbxlx"}
    page = standalone(initial=[place], windows=True, studio=r"C:\Old\RobloxStudioBeta.exe")
    dialog = open_existing(page, "Skyline")
    page.evaluate("""() => {
      const open = pywebview.api.game_dev_open_studio;
      pywebview.api.game_dev_open_studio = async (...args) => {
        await open(...args);
        return {ok:false, code:'no_studio'};
      };
      window.originalStudioOpen = open;
    }""")
    launch = dialog.get_by_role("button", name="Open in Roblox Studio", exact=True)
    launch.click()
    status = dialog.locator("#local-games-status")
    expect(status).to_contain_text("Select the Roblox Studio executable first.")
    expect(launch).to_be_disabled()
    expect(dialog.locator("#local-games-studio-path")).to_be_hidden()
    settings = dialog.get_by_role("button", name="Set up Roblox Studio", exact=True)
    expect(settings).to_be_visible()
    settings.click()
    pick = dialog.locator("#local-games-studio")
    expect(pick).to_be_focused()
    pick.click()
    expect(launch).to_be_enabled()
    expect(settings).to_be_hidden()
    page.evaluate("() => { pywebview.api.game_dev_open_studio = originalStudioOpen; }")
    launch.click()
    expect(status).to_have_text("Requested to open this revision in Roblox Studio.")
    expect(dialog.locator("#local-games-revision")).to_have_value(REV_1)
    assert calls(page, "open-studio") == [["open-studio", GAME_ID, REV_1], ["open-studio", GAME_ID, REV_1]]
    assert calls(page, "generate") == []


def test_unconfirmed_editor_request_does_not_retry_or_claim_game_generation(standalone):
    page = standalone(initial=[FIRST], godot=GODOT)
    dialog = open_existing(page, "Skyline")
    page.evaluate("""() => {
      pywebview.api.game_dev_open = (game, revision) => {
        gameDevMock.calls.push(["open", game, revision]);
        return Promise.reject(new Error("bridge disconnected"));
      };
    }""")
    launch = dialog.get_by_role("button", name="Open in Godot", exact=True)
    launch.click()
    expect(dialog.locator("#local-games-status")).to_have_text(
        "The editor launch could not be confirmed. Check whether its window opened."
    )
    expect(launch).to_be_enabled()
    expect(dialog.locator("#local-games-revision")).to_have_value(REV_1)
    assert calls(page, "open") == [["open", GAME_ID, REV_1]]
    assert calls(page, "generate") == []
    assert calls(page, "resume") == []


def test_saved_build_opens_while_model_list_is_hung_and_retry_ignores_late_reply(standalone):
    page = standalone(initial=[SECOND, FIRST], godot=GODOT, clock=True)
    page.evaluate("""() => {
      pywebview.api.game_dev_models = () => {
        gameDevMock.calls.push(["models"]);
        return new Promise(resolve => { window.completeOldModels = resolve; });
      };
    }""")
    library = show_library(page)
    expect(library.locator(".game-library-card")).to_contain_text("Skyline II")
    dialog = open_existing(page, "Skyline II")
    expect(dialog.locator("#local-games-model-hint")).to_have_text("Loading the model list…")
    version = dialog.locator("#local-games-revision")
    version.select_option(REV_1)
    brief = dialog.locator("#local-games-request")
    brief_stage(dialog)
    brief.fill("Keep the exact first build")
    develop_stage(dialog)
    build = dialog.get_by_role("button", name="Build new revision")
    expect(build).to_be_disabled()
    dialog.get_by_role("button", name="Open in Godot").click()
    expect(dialog.locator("#local-games-status")).to_contain_text("Requested to open this revision in Godot.")
    assert calls(page, "open") == [["open", GAME_ID, REV_1]]
    page.clock.fast_forward(7_001)
    expect(dialog.locator("#local-games-model-hint")).to_contain_text("You can still open saved games.")
    expect(build).to_be_disabled()
    page.evaluate("""() => {
      pywebview.api.game_dev_models = async () => ({ok:true, models:[{id:8,name:"Current preset"}]});
    }""")
    dialog.get_by_role("button", name="Retry loading models").click()
    model = dialog.locator("#local-games-model")
    choose_models(page, dialog.locator("#local-games-workspace-models"), (8,))
    expect(model).to_have_value("8")
    page.evaluate("""() => completeOldModels({ok:true, models:[{id:99,name:"Stale preset"}]})""")
    expect(model.locator("option")).to_have_text(["Current preset"])
    expect(version).to_have_value(REV_1)
    expect(brief).to_have_value("Keep the exact first build")
    expect(build).to_be_disabled()  # A working model is not yet an approved plan.
    develop_stage(dialog)
    expect(build).to_be_enabled()
    assert calls(page, "generate") == []
    assert calls(page, "resume") == []


def test_model_response_after_workspace_lock_cannot_cross_accounts(standalone):
    page = standalone(initial=[FIRST], godot=GODOT)
    page.evaluate("""() => {
      pywebview.api.game_dev_models = () => new Promise(resolve => { window.previousAccountModels = resolve; });
    }""")
    dialog = open_existing(page, "Skyline")
    expect(dialog.locator("#local-games-model-hint")).to_have_text("Loading the model list…")
    page.evaluate("""() => {
      showWorkspace(false);
      pywebview.api.game_dev_models = async () => ({ok:true, models:[{id:42,name:"New account model"}]});
      showWorkspace(true);
    }""")
    dialog = open_existing(page, "Skyline")
    model = dialog.locator("#local-games-model")
    expect(model).to_have_value("")
    page.evaluate("""() => previousAccountModels({ok:true, models:[{id:99,name:"Previous account model"}]})""")
    expect(model.locator("option")).to_have_text(["New account model"])
    assert calls(page, "generate") == []


def test_game_library_profile_timeout_can_retry_without_mutations(standalone):
    page = standalone(clock=True, initial=[FIRST])
    page.evaluate("""() => {
      window.originalGameProfile = pywebview.api.game_dev_bootstrap;
      pywebview.api.game_dev_bootstrap = () => new Promise(resolve => { window.lateGameProfile = resolve; });
    }""")
    library = show_library(page)
    status = library.locator("#game-library-status")
    expect(status).to_have_text("Loading games…")
    page.clock.fast_forward(9_001)
    expect(status).to_have_text("Games could not be refreshed. Retrying automatically.")
    expect(library.locator("#game-library-empty")).to_be_hidden()
    page.evaluate("""() => { pywebview.api.game_dev_bootstrap = originalGameProfile; }""")
    page.clock.fast_forward(12_001)
    expect(library.locator(".game-library-card")).to_contain_text("Skyline")
    page.evaluate("""() => lateGameProfile({ok:true,revisions:[]})""")
    expect(library.locator(".game-library-card")).to_contain_text("Skyline")
    assert calls(page, "generate") == []
    assert calls(page, "resume") == []


def test_game_team_picker_submits_distinct_advisors_and_displays_confirmed_progress(standalone):
    page = standalone()
    page.evaluate("""() => {
      pywebview.api.game_dev_models = async () => ({ok:true, models:[
        {id:7,name:"Lead fixture"}, {id:8,name:"Level designer"}, {id:9,name:"Playtest advisor"}, {id:10,name:"Spare"}
      ]});
    }""")
    dialog = open_games(page, "roblox-studio")
    lead = dialog.locator("#local-games-model")
    expect(lead).to_have_value("7")
    dialog.locator("#local-games-request").fill("A collaborative obby")
    develop_stage(dialog)
    dialog.locator("#local-games-workspace-models [data-model-mode=group]").click()
    picker = page.locator("#project-model-dialog")
    expect(picker.get_by_role("button", name="Unsupported", exact=False)).to_have_count(0)
    picker.get_by_role("button", name="Fixture team", exact=False).click()
    expect(picker).not_to_be_visible()
    expect(dialog.locator("#local-games-workspace-models [data-model-badges]")).to_contain_text("Playtest advisor")
    brief_stage(dialog)
    dialog.locator("#local-games-request").fill("A collaborative obby")
    develop_stage(dialog)
    dialog.get_by_role("button", name="Build game", exact=True).click()
    assert calls(page, "generate")[0][1]["reviewer_ids"] == [8, 9]
    page.evaluate("""() => gameDevMock.finish({
      ok:true, state:'running', request_id:'team-run', known_tokens:13, team_size:3, team_completed:1
    })""")
    expect(dialog.locator("#local-games-team-count")).to_have_text("1 / 3")
    expect(dialog.locator("#local-games-known-tokens")).to_have_text("13")
    assert len(calls(page, "generate")) == 1


def test_saved_revision_restores_its_team_when_presets_are_available(standalone):
    revision = {**FIRST, "team": {"preset_id": 8, "reviewer_ids": [7]}}
    page = standalone(initial=[revision])
    page.evaluate("""() => {
      pywebview.api.game_dev_models = async () => ({ok:true, models:[
        {id:7,name:"Advisor fixture"}, {id:8,name:"Lead fixture"},
      ]});
    }""")
    dialog = open_existing(page, "Skyline")
    expect(dialog.locator("#local-games-model")).to_have_value("8")
    expect(dialog.locator("#local-games-workspace-models [data-model-badges]")).to_contain_text("Advisor fixture")
    assert calls(page, "generate") == []


def test_create_without_models_then_open_saved_brief_and_materials(standalone):
    page = standalone(language="ru")
    dialog = start_creation(page)
    dialog.locator("#local-games-creation-models [data-model-mode=manual]").click()
    dialog.locator("#local-games-name").fill("Станция")
    dialog.locator("#local-games-create-submit").click()
    dialog = game_workspace(page)
    picker = page.locator("#agent-modal")
    expect(picker.locator("#agent-form")).to_be_visible()
    picker.locator(".close-modal").click()
    expect(dialog.get_by_role("heading", name="Станция")).to_be_visible()
    expect(dialog.locator("#local-games-build")).to_be_disabled()
    expect(dialog.locator("#local-games-request")).to_be_visible()
    brief_stage(dialog)
    dialog.locator("#local-games-request").fill("ТЗ для будущей сборки")
    brief_stage(dialog)
    open_game_materials(dialog)
    dialog.locator("#local-games-material-add").click()
    expect(dialog.get_by_text(SOUND_NAME, exact=True)).to_be_visible()
    expect(dialog.locator("#local-games-draft-status")).to_have_text("ТЗ сохранено")
    expect(dialog.get_by_role("button", name="Сохранить ТЗ")).to_have_count(0)
    dialog.locator("#local-games-back").click()
    expect(page.locator("#game-library-list")).to_contain_text("Станция")
    dialog = open_existing(page, "Станция")
    expect(dialog.locator("#local-games-request")).to_have_value("ТЗ для будущей сборки")
    expect(dialog.locator("#local-games-build")).to_be_disabled()
    assert calls(page, "create") == [["create", "Станция", "godot4", []]]
    assert not calls(page, "generate")


@pytest.mark.parametrize("engine", ("unity", "unreal"))
def test_detected_native_editor_can_be_changed(standalone, engine):
    page = standalone(windows=True)
    page.evaluate("""() => {
        pywebview.api.game_dev_editor_environment = async () =>
            ({ok:true, found:true, editor_path:window.newPath || 'C:/Old/Editor.exe'});
        pywebview.api.game_dev_select_additional_editor = async () => {
            window.newPath = 'C:/New/Editor.exe';
            return {ok:true, cancelled:false};
        };
    }""")
    dialog = start_creation(page, engine)
    status = dialog.locator("#local-games-environment-state")
    expect(status).to_contain_text("C:/Old/Editor.exe")
    dialog.locator("#local-games-environment-pick").click()
    expect(status).to_contain_text("C:/New/Editor.exe")


@pytest.mark.parametrize("engine", ("unity", "unreal"))
def test_native_engines_keep_drafts_before_approval(standalone, engine):
    page = standalone()
    dialog = start_creation(page, engine)
    expect(dialog.locator("#local-games-name")).to_be_visible()
    expect(page.locator("#local-games-request")).to_be_hidden()
    assert dialog.locator("#local-games-creation-models [data-model-mode]").count() == 3
    dialog.locator("#local-games-name").fill("My own idea")
    choose_manual_game_models(dialog)
    dialog.locator("#local-games-create-submit").click()
    dialog = game_workspace(page)
    close_game_model_recovery(page)
    expect(dialog.locator("#local-games-request")).to_be_visible()
    expect(page.locator("#local-games-build")).to_be_hidden()
    expect(dialog.locator("#local-games-native-help")).to_contain_text("Attachments stay on this PC")
    brief_stage(dialog)
    dialog.locator("#local-games-request").fill("An atmospheric non-linear quest")
    expect(dialog.locator("#local-games-draft-status")).to_have_text("Brief saved")
    assert calls(page, "create")[0][2] == engine
    assert not calls(page, "generate")


def test_unsupported_idea_reports_no_substitute_and_keeps_brief_editable(standalone):
    page = standalone()
    dialog = open_games(page)
    brief = dialog.locator("#local-games-request")
    brief_stage(dialog)
    brief.fill("A turn-based strategy game")
    develop_stage(dialog)
    dialog.locator("#local-games-build").click()
    page.evaluate("""() => gameDevMock.finish({
        ok:true, state:'unsupported', known_tokens:12, request_id:'planned'
    })""")
    expect(dialog.locator("#local-games-status")).to_contain_text("no substitute game was built")
    expect(brief).to_have_value("A turn-based strategy game")
    brief_stage(dialog)
    expect(brief).to_be_editable()
    assert calls(page, "generate")[0][1]["source_project"] is True
    assert not calls(page, "resume")


def test_godot_collection_opens_normally_but_cannot_be_exported_as_obby(standalone):
    page = standalone(initial=[{**FIRST, "kind": "collection"}], godot=GODOT)
    dialog = open_existing(page, "Skyline")
    expect(dialog.locator("#local-games-open-godot")).to_be_enabled()
    expect(dialog.locator("#local-games-export-roblox")).to_be_hidden()


@pytest.mark.parametrize("motion", ["no-preference", "reduce"])
def test_creation_navigation_animates_in_both_directions_only_when_requested(standalone, motion):
    page = standalone(motion=motion)
    page.evaluate("""() => {
      const animate = Element.prototype.animate;
      window.editorMotion = [];
      Element.prototype.animate = function(frames, options) {
        if (["local-games-create", "local-games-picker"].includes(this.id))
          window.editorMotion.push([this.id, frames[0].transform, options.duration]);
        return animate.call(this, frames, options);
      };
    }""")
    show_library(page).locator("#game-library-create").click()
    dialog = page.locator("#local-games-dialog")
    dialog.locator('[data-engine="godot4"]').click()
    expect(dialog.locator("#local-games-name")).to_be_focused()
    expect(dialog.get_by_role("button", name="Back to engines")).to_be_visible()
    dialog.get_by_role("button", name="Back to engines").click()
    expect(dialog.locator('[data-engine="godot4"]')).to_be_focused()
    assert page.evaluate("window.editorMotion") == ([] if motion == "reduce" else [
        ["local-games-create", "translateX(8px)", 185],
        ["local-games-picker", "translateX(-8px)", 185],
    ])


def test_project_creation_adapts_to_viewport_without_losing_fields(desktop):
    app = desktop()
    app.start()
    p = app.page
    reply = {"requirements": [], "missing_slots": []}
    requests = []

    def preflight(route):
        requests.append(route.request.url)
        route.fulfill(json=reply)

    p.route("**/api/projects/check-environment", preflight)
    p.set_viewport_size({"width": 1160, "height": 780})
    p.locator("#new-project-button").click()
    modal = p.get_by_role("dialog", name="Create project")
    expect(modal).to_be_visible()
    recheck = modal.get_by_role("button", name="Recheck")
    expect(recheck).to_be_enabled()
    expect(recheck).to_have_attribute("title", "Recheck")
    expect(recheck).to_have_text("")
    expect(recheck.locator("svg use")).to_have_attribute("href", "#icon-recheck")
    recheck.click()
    expect(recheck).to_be_enabled()
    assert len(requests) == 2
    a, b = [modal.locator(selector).bounding_box() for selector in ("#project-name", "#project-workspace")]
    assert abs(a["y"] - b["y"]) <= 2 and a["x"] < b["x"]
    assert modal.bounding_box()["width"] > 700
    p.set_viewport_size({"width": 410, "height": 630})
    a, b = [modal.locator(selector).bounding_box() for selector in ("#project-name", "#project-workspace")]
    assert abs(a["x"] - b["x"]) <= 2 and a["y"] < b["y"]
    assert modal.evaluate("(el) => el.scrollWidth <= el.clientWidth + 1")
    submit = modal.get_by_role("button", name="Create project", exact=True)
    expect(submit).to_be_enabled()
    submit.click()
    expect(modal.locator("#project-name")).to_have_attribute("aria-invalid", "true")
    expect(modal.locator(".project-model-tabs")).to_have_attribute("aria-invalid", "true")
    modal.locator("#project-manual-tab").click()
    expect(modal.locator(".project-model-tabs")).not_to_have_attribute("aria-invalid", "true")
    expect(submit).to_be_enabled()
    assert modal.locator("#project-models-label").is_visible()


def test_engine_picker_displays_four_full_size_svg_illustrations(standalone):
    page = standalone()
    page.set_viewport_size({"width": 1160, "height": 780})
    show_library(page).locator("#game-library-create").click()
    dialog = page.locator("#local-games-dialog")
    tiles = dialog.locator(".engine-grid .engine-tile")
    expect(tiles).to_have_count(4)
    for i, engine in enumerate(("godot", "roblox", "unity", "unreal")):
        tile = tiles.nth(i)
        img = tile.locator("img")
        expect(tile).to_be_enabled()
        expect(img).to_have_attribute("src", f"/static/engines/{engine}.svg")
        expect(img).to_be_visible()
        assert img.evaluate("(image) => image.decode().then(() => image.naturalWidth)") > 0
        assert img.bounding_box()["width"] == pytest.approx(90, abs=1)
        assert img.evaluate("image => getComputedStyle(image).filter").startswith("drop-shadow(")


def test_unreal_long_path_warning_tracks_folder_and_engine(standalone):
    page = standalone(windows=True)
    dialog = start_creation(page, "unreal")
    name = dialog.locator("#local-games-name")
    warning = dialog.locator("#local-games-path-warning")
    name.fill("Тест: мир")
    expect(dialog.locator("#local-games-location")).to_have_value(ROOT + r"\UE-17d9382a")
    expect(warning).to_be_visible()
    expect(warning).to_contain_text("Unreal Engine")
    name.fill("X" * 92)
    expect(warning).to_be_visible()
    name.fill("Course")
    expect(warning).to_be_hidden()
    page.evaluate("""() => {
      pywebview.api.game_dev_choose_location = async () => ({ok:true,key:"key",path:"D:/"+"a".repeat(120)});
    }""")
    dialog.locator("#local-games-location-pick").click()
    expect(warning).to_contain_text("choose a short ASCII path")
    dialog.locator("#local-games-location-reset").click()
    expect(warning).to_be_hidden()
    name.fill("Тест: мир")
    dialog.locator("#local-games-create-back").click()
    dialog.locator("[data-engine=unity]").click()
    expect(warning).to_be_hidden()


def test_game_creation_location_editor_check_and_full_workspace(standalone):
    page = standalone(godot=GODOT, windows=True)
    create = start_creation(page)
    expect(create.locator("#local-games-environment-state")).to_have_text("Editor found.")
    recheck = create.get_by_role("button", name="Recheck")
    expect(recheck).to_have_attribute("title", "Recheck")
    expect(recheck).to_have_text("")
    expect(recheck.locator("svg use")).to_have_attribute("href", "#icon-recheck")
    recheck.click()
    expect(create.locator("#local-games-environment-state")).to_have_text("Editor found.")
    assert calls(page, "environment") == [["environment", "godot4"], ["environment", "godot4"]]
    expect(create.locator("#local-games-location")).to_have_value("")
    create.locator("#local-games-name").fill("Neon Orchard")
    expect(create.locator("#local-games-location")).to_have_value(ROOT + r"\Neon Orchard")
    create.locator("#local-games-location-pick").click()
    expect(create.locator("#local-games-location")).to_have_value("C:/My Games/Neon Orchard")
    choose_models(page, create.locator("#local-games-creation-models"))
    create.locator("#local-games-create-submit").click()

    view = game_workspace(page)
    expect(view.get_by_role("heading", name="Neon Orchard")).to_be_focused()
    expect(view.locator("#local-games-work-folder")).to_contain_text("C:/My Games/Neon Orchard")
    expect(view.locator("#local-games-work-folder")).to_have_attribute("title", "C:/My Games/Neon Orchard")
    expect(view.locator("#local-games-status")).to_be_hidden()
    expect(view.locator('[data-game-stage="brief"]')).to_have_attribute("aria-current", "step")
    expect(view.get_by_text("Launch settings")).to_be_hidden()
    assert calls(page, "location") == [["location", "native-key"]]
    brief = view.locator("#local-games-request")
    brief.fill("Collect fallen stars")
    grip = view.locator("#local-games-request-resize")
    initial = brief.evaluate("e => e.offsetHeight")
    grip.press("ArrowDown")
    assert brief.evaluate("e => e.offsetHeight") == initial + 16
    open_game_materials(view)
    view.locator("#local-games-material-add").click()
    expect(view.get_by_text(SOUND_NAME, exact=True)).to_be_visible()
    expect(view.locator("#local-games-material-mkdir")).to_have_count(0)
    view.locator("#local-games-review").click()
    assert not calls(page, "game-plan-start")
    assert not calls(page, "generate")
    develop_stage(view)
    expect(view.locator('[data-game-stage="develop"]')).to_have_attribute("aria-current", "step")
    expect(view.get_by_role("button", name="Build game", exact=True)).to_be_enabled()
    assert [row for row in calls(page, "save-draft") if row[2] is not None] == [
        ["save-draft", GAME_ID, "Collect fallen stars", None]]
    assert not calls(page, "generate")


def test_game_context_actions_update_both_lists_without_permanent_delete(standalone):
    page = standalone(windows=True)
    view = open_games(page)
    view.locator("#local-games-back").click()
    card = page.locator("#game-library-list .game-library-card")
    recent = page.locator("#sidebar-game-list [data-game-id]")
    menu = page.locator("#game-context-menu")
    card.click(button="right")
    expect(menu).to_be_visible()
    menu.get_by_role("menuitem", name="Open in File Explorer").click()
    expect(menu).to_be_hidden()
    recent.click(button="right")
    menu.get_by_role("menuitem", name="Rename", exact=True).click()
    rename = page.locator("#rename-modal")
    rename.locator("#rename-name").fill("Sunrise")
    rename.get_by_role("button", name="Save").click()
    expect(card).to_contain_text("Sunrise")
    expect(recent).to_have_text("Sunrise")
    action = page.locator("#game-action-dialog")
    card.click(button="right")
    menu.get_by_role("menuitem", name="Delete game").click()
    deletion = page.locator("#delete-modal")
    expect(deletion).to_be_visible()
    expect(deletion.locator("#delete-local-path")).to_have_text(ROOT + r"\QA game")
    expect(deletion.locator("#delete-local-folder")).not_to_be_checked()
    deletion.get_by_role("button", name="Cancel").click()
    expect(card).to_have_count(1)
    card.click(button="right")
    menu.get_by_role("menuitem", name="Delete game").click()
    deletion.locator("#confirm-delete").click()
    expect(card).to_have_count(0)
    expect(recent).to_have_count(0)
    assert page.evaluate("id => gameDevMock.folders[id]", GAME_ID) == ROOT + r"\QA game"
    assert calls(page, "workspace-action") == [
        ["workspace-action", GAME_ID, "reveal", None],
        ["workspace-action", GAME_ID, "rename", "Sunrise"],
        ["workspace-action", GAME_ID, "delete", None],
    ]


def test_project_context_menu_only_shows_github_for_linked_repositories(desktop):
    app = desktop()
    app.start()
    button = app.page.locator("#project-list .project-item").first
    button.click(button="right")
    menu = app.page.locator("#project-context-menu")
    expect(menu.get_by_role("menuitem", name="Open in File Explorer")).to_be_visible()
    expect(menu.locator('[data-project-action="github"]')).to_be_hidden()
    button.evaluate("""button => openProjectContextMenu(
      {preventDefault() {}, currentTarget: button, clientX: 120, clientY: 130},
      {id: 1, github_repo_url: "https://github.com/team/project"}
    )""")
    expect(menu.get_by_role("menuitem", name="Open on GitHub")).to_be_visible()


@pytest.mark.parametrize(("width", "scale"), [(320, 125), (820, 125), (1024, 100)])
def test_long_unbroken_game_folder_never_widens_creation_form(standalone, width, scale):
    page = standalone(language="ru", width=width, height=595, scale=scale, windows=True)
    long_path = "C:/Users/Test/AppData/Local/Temp/" + ("loomis-qa-ui-natively-scaled/" * 16)
    page.evaluate("""path => {
        pywebview.api.game_dev_choose_location = async () => ({ok:true, key:'test-dir', path});
    }""", long_path)
    dialog = start_creation(page)
    dialog.locator("#local-games-location-pick").click()
    location = dialog.locator("#local-games-location")
    expect(location).to_have_value(long_path)
    expect(location).to_have_attribute("title", long_path)
    assert dialog.evaluate("el => el.scrollWidth - el.clientWidth <= 1")
    assert dialog.locator("#local-games-create").evaluate("el => el.scrollWidth - el.clientWidth <= 1")
    assert location.evaluate("el => el.scrollWidth > el.clientWidth")  # Ellipsis is inside the field, not the modal.
    submit = dialog.locator("#local-games-create-submit")
    expect(submit).to_be_enabled()
    submit.click()
    expect(dialog.locator("#local-games-name")).to_have_attribute("aria-invalid", "true")
    dialog.locator("#local-games-name").fill("QA game")
    expect(dialog.locator("#local-games-name")).not_to_have_attribute("aria-invalid", "true")
    expect(dialog.locator("#local-games-creation-models .project-model-tabs")).to_have_attribute("aria-invalid", "true")
    choose_manual_game_models(dialog)
    expect(dialog.locator("#local-games-creation-models .project-model-tabs")).not_to_have_attribute("aria-invalid", "true")
    assert calls(page, "create") == []
    expect(location).to_have_value(long_path + "QA game")
    dialog.locator("#local-games-location-reset").click()
    expect(location).to_have_value(ROOT + r"\QA game")
    assert dialog.evaluate("el => el.scrollWidth - el.clientWidth <= 1")


def test_game_brief_is_saved_on_typing_and_quick_switch_never_crosses_games(standalone):
    page = standalone(width=1400, clock=True)
    first = open_games(page)
    first.locator("#local-games-request").fill("First typed draft")
    page.clock.fast_forward(321)
    expect(first.locator("#local-games-draft-status")).to_have_text("Brief saved")
    assert [row for row in calls(page, "save-draft") if row[2] is not None] == [
        ["save-draft", GAME_ID, "First typed draft", None]]
    first.locator("#local-games-back").click()

    second = open_games(page)
    second.locator("#local-games-request").fill("Stay in the second game")
    game2 = "game-other-draft"
    page.locator(f'#sidebar-game-list [data-game-id="{GAME_ID}"]').click()
    expect(first.locator("#local-games-request")).to_have_value("First typed draft")
    first.locator("#local-games-request").fill("")
    page.clock.fast_forward(321)
    expect(first.locator("#local-games-draft-status")).to_have_text("Brief saved")
    assert page.evaluate("id => gameDevMock.workspaces[id].brief", game2) == "Stay in the second game"
    assert page.evaluate("id => gameDevMock.workspaces[id].brief", GAME_ID) == ""
    assert not calls(page, "generate")


def test_autosave_retries_latest_text_and_flushes_on_close(standalone):
    page = standalone(clock=True)
    view = open_games(page)
    page.evaluate("""() => {
      const save = pywebview.api.game_dev_save_workspace;
      window.closeCount = 0;
      pywebview.api.close_window = async () => { closeCount++; };
      let fail = true;
      pywebview.api.game_dev_save_workspace = (...args) => {
        if (fail) { fail = false; return Promise.resolve({ok:false, code:'io_error'}); }
        return save(...args);
      };
    }""")
    text = view.locator("#local-games-request")
    text.fill("Retain after a disk error")
    page.clock.fast_forward(321)
    expect(view.locator("#local-games-draft-status")).to_contain_text("Could not save")
    expect(text).to_be_editable()
    text.fill("The final draft")
    page.evaluate("window.closeLoomisAfterDrafts()")
    assert page.evaluate("window.closeCount") == 1
    assert [row for row in calls(page, "save-draft") if row[2] is not None] == [
        ["save-draft", GAME_ID, "The final draft", None]]
    assert not calls(page, "generate")


def test_existing_nested_materials_are_visible_without_creating_folders(standalone):
    page = standalone()
    page.evaluate("""id => {
      gameDevMock.materialRows[id] = [
        {path: ["assets"], directory: true},
        {path: ["assets", "map.png"], directory: false},
      ];
    }""", GAME_ID)
    view = open_games(page)
    view.locator("#local-games-back").click()
    # Creation reports an empty material list. Reload the persisted tree on re-open.
    sid = start_creation(page)
    sid.locator("#local-games-name").fill("Other game")
    choose_manual_game_models(sid)
    sid.locator("#local-games-create-submit").click()
    game_workspace(page)
    close_game_model_recovery(page)
    page.locator("#local-games-back").click()
    view = open_existing(page, "QA game")
    open_game_materials(view)
    row = view.locator(".spec-attachment-row").filter(has_text="assets / map.png")
    expect(row).to_be_visible()
    row.get_by_role("button").click()
    expect(row).to_have_count(0)
    assert calls(page, "material") == [["material", GAME_ID, ["assets"], "remove", "map.png"]]


@pytest.mark.parametrize(("motion", "animated"), [("no-preference", True), ("reduce", False)])
def test_recent_record_switch_animates_without_collapsing_sidebar(desktop, motion, animated):
    app = desktop(width=1400, motion=motion)
    page = app.page
    second = {**FIRST, "game_id":"other-game", "title":"Second game"}
    page.add_init_script(native_bridge(initial=[FIRST, second], godot=GODOT))
    app.start()
    page.evaluate("""() => {
      window.recordTransitions = [];
      const transition = playPageTransition;
      playPageTransition = (name, duration, ...targets) => {
        transition(name, duration, ...targets);
        if (name === 'workspace-record-switch' && targets[0].classList.contains(name))
          recordTransitions.push([targets[0].id, duration]);
      };
    }""")
    sidebar = page.locator("#sidebar-toggle")
    expect(sidebar).to_have_attribute("aria-expanded", "true")
    page.locator("#project-list .project-item").last.click()
    expect(page.locator("#current-project-name")).to_have_text("Project B")
    expect(sidebar).to_have_attribute("aria-expanded", "true")
    open_existing(page, "Skyline")
    page.locator('#sidebar-game-list [data-game-id="other-game"]').click()
    expect(page.locator("#game-workspace-title")).to_have_text("Second game")
    expect(sidebar).to_have_attribute("aria-expanded", "true")
    assert page.evaluate("recordTransitions") == (
        [["project-page", 155], ["game-workspace-page", 155]] if animated else []
    )


def test_project_note_and_attachment_share_workspace_without_overwriting_main_brief(desktop):
    app = desktop(width=1400)
    page = app.page
    notes = [{"id": 41, "title": "reference.txt", "content": "reference"}]
    project = {"id": 1, "name": "Project A", "status": "draft", "team_editable": True}
    page.route("**/api/projects", lambda route: route.fulfill(json=[project]))
    page.route("**/api/projects/1", lambda route: route.fulfill(json=project))

    def spec_items(route):
        if route.request.method == "POST":
            notes.append({"id": 42, "title": "Текст", "content": route.request.post_data_json["text"]})
            route.fulfill(json=notes[-1])
        else:
            route.fulfill(json=notes)

    page.route("**/api/projects/1/spec-items", spec_items)
    app.start()
    panel = page.locator("#spec-panel")
    expect(panel).to_be_visible()
    expect(panel.locator(".spec-attachment-row")).to_contain_text("reference.txt")
    main = panel.locator("#spec-text")
    main.fill("Main specification must stay here")
    panel.locator("#spec-notes summary").first.click()
    panel.locator("#spec-note-open").click()
    expect(panel.locator("#spec-note-text")).to_be_focused()
    panel.locator("#spec-note-text").fill("Remember compatibility mode")
    panel.locator("#spec-add").click()
    expect(panel.locator("#spec-note-composer")).to_be_hidden()
    expect(panel.locator(".spec-text-item")).to_contain_text("Remember compatibility mode")
    expect(main).to_have_value("Main specification must stay here")
    assert notes[-1]["content"] == "Remember compatibility mode"


@pytest.mark.parametrize("engine", ("godot4", "roblox-studio", "unity", "unreal"))
def test_missing_editor_blocks_create_and_opening_brief(standalone, engine):
    page = standalone(windows=True, environment_ready=False)
    dialog = start_creation(page, engine)
    dialog.locator("#local-games-name").fill("Test without a local editor")
    choose_manual_game_models(dialog)
    expect(dialog.locator("#local-games-environment-state")).to_contain_text("Editor not found.")
    sizes = [dialog.locator("#local-games-environment-" + name).bounding_box()
             for name in ("retry", "pick")]
    assert sizes[0]["height"] == sizes[1]["height"]
    assert sizes[0]["y"] == sizes[1]["y"]
    expect(dialog.locator("#local-games-environment-pick")).to_be_enabled()
    submit = dialog.locator("#local-games-create-submit")
    expect(submit).to_be_enabled()
    dialog.locator("#local-games-create").evaluate("form => form.requestSubmit()")
    expect(dialog.locator("#local-games-editor-check")).to_have_attribute("aria-invalid", "true")
    assert calls(page, "create") == []
    expect(page.locator("#local-games-request")).to_be_hidden()
    page.evaluate("window.gameDevMock.environmentReady = true")
    dialog.locator("#local-games-environment-retry").click()
    expect(dialog.locator("#local-games-editor-check")).not_to_have_attribute("aria-invalid", "true")
    submit.click()
    expect(game_workspace(page).locator("#local-games-request")).to_be_visible()


def test_game_notes_expand_separately_and_persist_without_writing_brief(standalone):
    page = standalone()
    view = open_games(page)
    text = view.locator("#local-games-request")
    text.fill("Main brief")
    notes = view.locator("#local-games-notes")
    expect(notes.locator("#local-games-note-open")).to_be_hidden()
    notes.locator(":scope > summary").click()
    notes.locator("#local-games-note-open").click()
    notes.locator("#local-games-note-text").fill("Keep jumps short")
    notes.locator("#local-games-note-save").click()
    expect(notes.get_by_text("Keep jumps short", exact=True).first).to_be_visible()
    expect(view.locator("#local-games-material-list")).to_be_empty()
    view.locator("#local-games-back").click()
    reopened = open_existing(page, "QA game")
    notes = reopened.locator("#local-games-notes")
    if notes.get_attribute("open") is None:
        notes.locator(":scope > summary").click()
    notes.locator("li summary").click()
    notes.get_by_role("button", name="Edit note").click()
    notes.locator("#local-games-note-text").fill("Keep jumps long")
    notes.locator("#local-games-note-save").click()
    expect(notes.locator("li summary")).to_have_text("Keep jumps long")
    expect(text).to_have_value("Main brief")
    expect(view.locator("#local-games-material-list")).to_be_empty()
    expect(notes.locator("li details")).to_have_attribute("open", "")
    notes.get_by_role("button", name="Delete note", exact=True).click()
    expect(notes.locator("#local-games-notes-empty")).to_be_visible()


def test_project_file_picker_freezes_brief_controls_until_cancel(desktop):
    app = desktop(width=1400)
    page = app.page
    project = {"id": 1, "name": "Project A", "status": "draft", "team_editable": True}
    page.route("**/api/projects", lambda route: route.fulfill(json=[project]))
    page.route("**/api/projects/1", lambda route: route.fulfill(json=project))
    page.route("**/api/projects/1/spec-items", lambda route: route.fulfill(json=[]))
    app.start()
    panel = page.locator("#spec-panel")
    panel.locator("#spec-text").fill("Brief unchanged")
    panel.locator("#spec-notes > summary").click()
    panel.locator("#spec-materials > summary").click()
    attach = panel.locator("#spec-attach")
    with page.expect_file_chooser():
        attach.click()
    expect(attach).to_be_disabled()
    expect(panel.locator("#spec-note-open")).to_be_disabled()
    expect(panel.locator('[data-action="build_spec"]')).to_be_disabled()
    panel.locator("#spec-file").dispatch_event("cancel")
    expect(attach).to_be_enabled()
    expect(panel.locator("#spec-note-open")).to_be_enabled()
    expect(panel.locator('[data-action="build_spec"]')).to_be_enabled()
    expect(panel.locator("#spec-text")).to_have_value("Brief unchanged")


@pytest.mark.parametrize("scale", (100, 125))
def test_game_folder_field_keeps_its_height_until_title_is_entered(standalone, scale):
    dialog = start_creation(standalone(language="ru", width=1040, scale=scale, windows=True))
    field = dialog.locator("#local-games-location")
    expect(field).to_have_value("")
    heights = dialog.evaluate("""dialog => ['location', 'location-pick'].map(
        suffix => dialog.querySelector('#local-games-' + suffix).getBoundingClientRect().height)""")
    dialog.locator("#local-games-name").fill("Лунная станция")
    expect(field).to_have_value(ROOT + r"\Лунная станция")
    assert field.bounding_box()["height"] == pytest.approx(heights[0], abs=1)
    assert heights[0] == pytest.approx(heights[1], abs=4)


@pytest.mark.parametrize("motion", ("no-preference", "reduce"))
def test_game_notes_animate_open_and_closed_and_list_has_no_extra_marker(standalone, motion):
    page = standalone(motion=motion)
    view = open_games(page)
    notes = view.locator("#local-games-notes")
    heights = notes.evaluate("""async el => {
        const summary = el.querySelector(':scope > summary');
        const height = () => el.getBoundingClientRect().height;
        // Sample rendered frames, not a 35 ms timer that can fire before
        // the first frame or after the entire animation on busy Windows PCs.
        const toggle = async () => {
            summary.click();
            const samples = [];
            const start = performance.now();
            do {
                await new Promise(requestAnimationFrame);
                samples.push(height());
            } while (performance.now() - start < 230);
            return samples;
        };
        const start = height();
        const opening = await toggle();
        const full = height();
        const closing = await toggle();
        return {start, opening, full, closing, end: height()};
    }""")
    assert heights["full"] > heights["start"] + 20
    assert heights["start"] == pytest.approx(heights["end"], abs=1)
    if motion == "reduce":
        assert all(value == pytest.approx(heights["full"], abs=1) for value in heights["opening"])
        assert all(value == pytest.approx(heights["start"], abs=1) for value in heights["closing"])
    else:
        for mid in ("opening", "closing"):
            assert any(heights["start"] + 1 < value < heights["full"] - 1 for value in heights[mid]), heights
    notes.locator(":scope > summary").click()
    notes.locator("#local-games-note-open").click()
    notes.locator("#local-games-note-text").fill("Note without a bullet")
    notes.locator("#local-games-note-save").click()
    row = notes.locator("li")
    expect(row.locator("summary")).to_have_text("Note without a bullet")
    assert row.evaluate("row => getComputedStyle(row).listStyleType") == "none"
    note_transition = row.locator("details").evaluate(
        "row => getComputedStyle(row, '::details-content').transitionProperty")
    composer_transition = notes.locator("#local-games-note-composer").evaluate(
        "row => getComputedStyle(row).transitionDuration")
    assert ("content-visibility" in note_transition) == (motion == "no-preference")
    assert ("0.15s" in composer_transition) == (motion == "no-preference")


def test_draft_project_cycle_guides_to_brief_and_shows_environment_inline(desktop):
    app = desktop(width=1400)
    page = app.page
    project = {"id": 1, "name": "Project A", "status": "draft", "team_editable": True}
    requests = []
    page.route("**/api/projects", lambda route: route.fulfill(json=[project]))
    page.route("**/api/projects/1", lambda route: route.fulfill(json=project))
    page.route("**/api/projects/1/spec-items", lambda route: route.fulfill(json=[]))

    def preflight(route):
        requests.append(route.request.url)
        route.fulfill(json={"ready": True, "tools": [{"tool": "git", "installed": True, "status": "Found"}]})

    page.route("**/api/projects/1/check-environment", preflight)
    app.start()
    spec = page.locator("#spec-text")
    expect(spec).to_be_visible()
    spec.fill("Existing brief")
    page.locator("#workspace-cycle-button").click()
    dialog = page.locator("#workspace-cycle-modal")
    expect(dialog.locator("#cycle-draft-title")).to_be_visible()
    expect(dialog.locator("#cycle-empty")).to_be_hidden()
    expect(dialog.locator("#environment-preflight")).to_be_visible()
    expect(dialog.locator("#cycle-draft-preflight")).to_have_count(0)
    expect(dialog.get_by_text("git", exact=True)).to_be_visible()
    assert len(requests) == 1
    expect(dialog.get_by_role("heading", name="Component check")).to_be_visible()
    recheck = dialog.get_by_role("button", name="Recheck")
    expect(recheck).to_have_attribute("title", "Recheck")
    expect(recheck).to_have_text("")
    expect(recheck.locator("svg")).to_be_visible()
    recheck.click()
    expect(recheck).to_be_enabled()
    assert len(requests) == 2
    dialog.locator("#cycle-to-spec").click()
    expect(dialog).to_be_hidden()
    expect(spec).to_be_focused()
    expect(spec).to_have_value("Existing brief")


def test_long_game_path_can_be_read_with_keyboard_and_mouse_without_editing(standalone):
    page = standalone(width=820, windows=True)
    parent = "C:/QA/" + ("wide-folder/" * 22)
    page.evaluate("""path => {
        pywebview.api.game_dev_choose_location = async () => ({ok:true, key:'native-key', path});
    }""", parent)
    dialog = start_creation(page)
    dialog.locator("#local-games-name").fill("QA path")
    dialog.locator("#local-games-location-pick").click()
    path = dialog.get_by_role("textbox", name="Game folder", exact=True)
    expect(path).to_have_value(parent + "QA path")
    expect(path).not_to_be_editable()
    assert dialog.evaluate("box => box.scrollWidth <= box.clientWidth + 1")
    path.focus()
    path.press("End")
    assert path.evaluate("input => input.scrollLeft") > 0
    path.press("Home")
    assert path.evaluate("input => input.scrollLeft") == 0
    path.hover()
    page.mouse.wheel(0, 100)
    page.wait_for_function("document.getElementById('local-games-location').scrollLeft > 0")
    path.press("A")
    expect(path).to_have_value(parent + "QA path")


def test_game_workspace_heading_tracks_selected_folder_and_development_is_top_aligned(standalone):
    page = standalone(width=1080, height=660)
    first = start_creation(page)
    first.locator("#local-games-name").fill("First folder")
    choose_manual_game_models(first)
    first.locator("#local-games-create-submit").click()
    view = game_workspace(page)
    close_game_model_recovery(page)
    folder = view.locator("#local-games-work-folder")
    expect(folder).to_have_attribute("title", ROOT + r"\First folder")
    view.locator("#local-games-back").click()
    second = start_creation(page)
    second.locator("#local-games-name").fill("Second folder")
    second.locator("#local-games-location-pick").click()
    choose_models(page, second.locator("#local-games-creation-models"))
    second.locator("#local-games-create-submit").click()
    expect(folder).to_have_attribute("title", "C:/My Games/Second folder")
    view.locator("#local-games-request").fill("Main brief")
    develop_stage(view)
    expect(view.locator('[data-game-stage="develop"]')).to_have_attribute("aria-current", "step")
    expect(view.locator("#local-games-options")).to_be_hidden()
    assert view.locator("#game-workspace-content").evaluate("panel => panel.scrollTop") == 0
    expect(view.locator("#local-games-status")).to_be_hidden()
    view.locator("#local-games-back").click()
    open_existing(page, "First folder")
    expect(folder).to_have_attribute("title", ROOT + r"\First folder")


def test_project_note_and_attachment_actions_are_visible_icons_and_edit_only_the_note(desktop):
    app = desktop(width=1400)
    page = app.page
    original = {"id": 61, "title": "Текст", "content": "Existing note"}
    attachment = {"id": 62, "title": "reference.txt", "content": "file"}
    project = {"id": 1, "name": "Project A", "status": "draft", "team_editable": True}
    page.route("**/api/projects", lambda route: route.fulfill(json=[project]))
    page.route("**/api/projects/1", lambda route: route.fulfill(json=project))
    page.route("**/api/projects/1/spec-items", lambda route: route.fulfill(json=[original, attachment]))
    operations = []

    def note_request(route):
        operations.append(route.request.method)
        if route.request.method == "PATCH":
            updated = {**original, "content": route.request.post_data_json["text"]}
            route.fulfill(json=updated)
        else:
            route.fulfill(status=204, body="")

    page.route("**/api/projects/1/spec-items/61", note_request)
    app.start()
    panel = page.locator("#spec-panel")
    main = panel.locator("#spec-text")
    main.fill("Untouched brief")
    panel.locator("#spec-materials > summary").click()
    file_action = panel.get_by_role("button", name="Remove attachment", exact=True)
    expect(file_action.locator("svg")).to_be_visible()
    expect(file_action).to_have_text("")
    panel.locator("#spec-notes > summary").click()
    row = panel.locator("#spec-notes-list .spec-text-item")
    expect(row.locator("details")).not_to_have_attribute("open", "")
    edit = row.get_by_role("button", name="Edit note", exact=True)
    expect(edit.locator("svg")).to_be_visible()
    edit.click()
    expect(row.locator("details")).not_to_have_attribute("open", "")
    editor = panel.locator("#spec-note-text")
    expect(editor).to_have_value("Existing note")
    editor.fill("Changed note")
    panel.locator("#spec-add").click()
    expect(row.locator("summary")).to_have_text("Changed note")
    expect(main).to_have_value("Untouched brief")
    row.get_by_role("button", name="Delete note", exact=True).click()
    expect(row).to_have_count(0)
    assert operations == ["PATCH", "DELETE"]
    expect(file_action).to_be_visible()


def open_game_materials(view):
    fold = view.locator("#local-games-materials-fold")
    if fold.get_attribute("open") is None:
        fold.locator(":scope > summary").click()
    return fold


def test_cancel_edit_game_note_immediately_restores_actions(standalone):
    page = standalone()
    view = open_games(page)
    notes = view.locator("#local-games-notes")
    notes.locator(":scope > summary").click()
    notes.locator("#local-games-note-open").click()
    notes.locator("#local-games-note-text").fill("Original note")
    notes.locator("#local-games-note-save").click()
    edit = notes.get_by_role("button", name="Edit note", exact=True)
    remove = notes.get_by_role("button", name="Delete note", exact=True)
    edit.click()
    expect(edit).to_be_disabled()
    expect(remove).to_be_disabled()
    notes.locator("#local-games-note-text").fill("Discard me")
    notes.locator("#local-games-note-cancel").click()
    expect(edit).to_be_enabled()
    expect(edit).to_be_focused()
    expect(remove).to_be_enabled()
    expect(notes.locator("li summary")).to_have_text("Original note")
    assert [row[2] for row in calls(page, "note")] == ["add"]
    remove.click()
    expect(notes.locator("li")).to_have_count(0)


@pytest.mark.parametrize("motion", ["no-preference", "reduce"])
def test_game_material_drawer_and_only_new_attachment_animation(standalone, motion):
    page = standalone(motion=motion)
    view = open_games(page)
    fold = view.locator("#local-games-materials-fold")
    button = fold.get_by_role("button", name="Attach files", exact=True, include_hidden=True)
    expect(button).to_be_hidden()
    open_game_materials(view)
    expect(button.locator("svg")).to_be_visible()
    page.evaluate("""() => {
      gameDevMock.importNumber = 0;
      pywebview.api.game_dev_material = async () => ({
        ok: true, materials: Array.from({length: ++gameDevMock.importNumber},
          (_, n) => ({path: ['item-' + n + '.txt'], directory: false}))
      });
    }""")
    fold.evaluate("""fold => fold.addEventListener('animationstart', e => {
      if (e.animationName === 'attachment-enter') e.target.dataset.animated = 'yes';
    })""")
    button.click()
    row = fold.locator(".spec-attachment-row").first
    expect(row).to_contain_text("item-0.txt")
    if motion == "no-preference":
        expect(row).to_have_attribute("data-animated", "yes")
    else:
        assert row.evaluate("e => getComputedStyle(e).animationName") == "none"
    row.evaluate("e => e.dataset.originalNode = 'yes'")
    button.click()
    expect(fold.locator(".spec-attachment-row")).to_have_count(2)
    expect(row).to_have_attribute("data-original-node", "yes")
    fold.locator(":scope > summary").click()
    expect(button).to_be_hidden()


def test_game_toolbar_team_saves_stats_and_cycle_rollback(standalone):
    page = standalone(initial=[SECOND], godot=GODOT, width=840)
    page.evaluate("""([older, latest]) => {
      gameDevMock.activeSave = latest;
      pywebview.api.game_dev_models = async () => ({ok:true,
        models:[{id:7,name:gameDevMock.model}, {id:8,name:'Level designer'}]});
      pywebview.api.game_dev_history = async () => ({ok:true,
        active_revision_id: gameDevMock.activeSave.revision_id, revisions:[latest, older],
        stats:{builds:2, truncated:false}});
      pywebview.api.game_dev_restore_save = async (id, rev) => {
        gameDevMock.calls.push(['restore-save', id, rev]);
        const revision = rev === older.revision_id ? older : latest;
        gameDevMock.activeSave = revision;
        gameDevMock.revisions = [revision];
        return {ok:true, revision, active_revision_id:rev};
      };
    }""", [FIRST, SECOND])
    view = open_existing(page, "Skyline II")
    expect(view.locator("#local-games-revision option")).to_have_count(2)
    page.locator("#local-games-team-button").click()
    team = page.locator("#workspace-team-modal")
    expect(team).to_be_visible()
    team.locator("#add-agent-button").click()
    connect = page.locator("#agent-modal")
    expect(connect).to_be_visible()
    connect.locator('#agent-presets label:has(input[value="8"])').click()
    connect.locator("#import-submit").click()
    expect(team.locator(".agent-card")).to_have_count(2)
    expect(team.locator("#agent-grid")).to_contain_text("Level designer")
    page.wait_for_function("""() => gameDevMock.calls.some(
        row => row[0] === 'save-draft' && row[3]?.includes(8))""")
    team.locator(".close-modal").click()
    page.locator("#local-games-stats-button").click()
    stats = page.locator("#stats-modal")
    expect(stats.locator(".stats-total strong")).to_have_text("46")
    expect(stats.locator(".stats-table tbody tr")).to_have_count(2)
    expect(stats.locator(".stats-table")).to_contain_text("Level designer")
    expect(stats.locator(".completion-stats-summary")).to_have_count(0)
    stats.locator(".close-modal").click()
    page.locator("#local-games-saves-button").click()
    saves = page.locator("#local-games-saves-modal")
    older = saves.locator("li").filter(has_text=REV_1)
    older.get_by_role("button", name="Restore", exact=True).click()
    confirm = page.locator("#action-confirm")
    confirm.locator('[value="cancel"]').click()
    assert not calls(page, "restore-save")
    older.get_by_role("button", name="Restore", exact=True).click()
    confirm.locator('[value="confirm"]').click()
    expect(older.get_by_role("button", name="Active", exact=True)).to_be_disabled()
    expect(view.locator("#local-games-revision")).to_have_value(REV_1)
    saves.locator(".close-modal").click()
    view.locator("#local-games-back").click()
    view = open_existing(page, "Skyline")
    expect(view.locator("#local-games-revision")).to_have_value(REV_1)
    view.locator("#local-games-cycle-button").click()
    cycle = page.locator("#local-games-cycle-modal")
    expect(cycle.locator("#local-games-cycle-preflight .tool-status")).to_have_text("Found")
    rollback = cycle.locator("#local-games-cycle-rollback")
    rollback.click()
    confirm.locator('[value="confirm"]').click()
    expect(view.locator("#local-games-revision")).to_have_value(REV_2)
    expect(rollback).to_be_disabled()
    assert calls(page, "restore-save") == [["restore-save", GAME_ID, REV_1], ["restore-save", GAME_ID, REV_2]]
    assert not calls(page, "generate")


@pytest.mark.parametrize("width", (420, 820, 1040))
def test_game_toolbar_fits_at_125_percent(standalone, width):
    page = standalone(language="ru", width=width, scale=125, windows=True)
    view = open_games(page)
    expect(view.locator("#local-games-team-button")).to_be_visible()
    layout = view.locator(".topbar").evaluate("""bar => {
      const rail = bar.querySelector(".topbar-actions");
      return {rail:[rail.scrollWidth,rail.clientWidth], bar:[bar.scrollWidth,bar.clientWidth]};
    }""")
    assert layout["rail"][0] <= layout["rail"][1] + 1, layout
    assert layout["bar"][0] <= layout["bar"][1] + 1, layout


def test_game_cycle_matches_project_brief_and_keeps_rollback_in_development(standalone):
    page = standalone(godot=GODOT, windows=True)
    view = open_games(page)
    cycle_button = view.locator("#local-games-cycle-button")
    cycle = page.locator("#local-games-cycle-modal")
    spec = view.locator("#local-games-request")
    expect(view.locator("#local-games-work-engine")).to_have_count(0)
    cycle_button.click()
    expect(cycle.locator("#local-games-cycle-stage")).to_have_text("Step 1 of 4")
    expect(cycle.get_by_role("heading", name="Prepare the brief")).to_be_visible()
    expect(cycle.locator("#local-games-cycle-description")).to_contain_text("add materials")
    preflight = cycle.locator("#local-games-cycle-preflight")
    expect(preflight.locator("li strong")).to_have_text("Godot 4")
    expect(preflight.locator("li .tool-status.installed")).to_have_text("Found")
    path_button = preflight.locator("li button")
    expect(path_button).to_be_enabled()
    page.evaluate("""() => {
      gameDevMock.environmentReady = false;
      gameDevMock.godotPath = "";
    }""")
    expect(preflight.get_by_role("heading", name="Editor check")).to_be_visible()
    recheck = preflight.get_by_role("button", name="Recheck")
    expect(recheck).to_have_attribute("title", "Recheck")
    expect(recheck).to_have_text("")
    expect(recheck.locator("svg")).to_be_visible()
    recheck.click()
    expect(preflight.locator("li .tool-status")).to_have_text("Not found")
    path_button.click()
    expect(preflight.locator("li .tool-status.installed")).to_have_text("Found")
    rollback = cycle.locator("#local-games-cycle-rollback")
    expect(rollback).to_be_hidden()
    expect(cycle.locator("#local-games-cycle-state")).to_be_hidden()
    expect(spec).to_have_value("")
    cycle.get_by_role("button", name="Open specification").click()
    expect(cycle).to_be_hidden()
    expect(spec).to_be_focused()

    spec.fill("Keep the local brief")
    view.locator('[data-game-stage="plan"]').click()
    cycle_button.click()
    expect(cycle.locator("#local-games-cycle-stage")).to_have_text("Step 2 of 4")
    expect(rollback).to_be_hidden()
    cycle.locator(".close-modal").click()
    develop_stage(view)
    expect(cycle).to_be_hidden()
    expect(view.locator('[data-game-stage="develop"]')).to_have_attribute("aria-current", "step")
    cycle_button.click()
    expect(cycle.locator("#local-games-cycle-stage")).to_have_text("Step 3 of 4")
    expect(rollback).to_be_visible()
    expect(rollback).to_be_disabled()
    cycle.get_by_role("button", name="Open specification").click()
    expect(spec).to_be_focused()
    expect(spec).to_have_value("Keep the local brief")


def test_game_creation_declines_unresponsive_models_and_uses_project_connect_dialog(standalone):
    page = standalone()
    page.evaluate("""() => {
      pywebview.api.game_dev_check_team = async ({preset_ids}) => {
        gameDevMock.calls.push(['team-check', preset_ids]);
        return {ok:true, state:'failed', models:preset_ids.map(id => ({
          id, name:'Fixture unavailable', state:'credentials'
        }))};
      };
    }""")
    create = start_creation(page)
    choose_models(page, create.locator("#local-games-creation-models"))
    create.locator("#local-games-name").fill("Recovery game")
    create.locator("#local-games-create-submit").click()
    view = game_workspace(page)
    picker = page.locator("#agent-modal")
    expect(picker).to_be_visible()
    expect(picker.locator('input[value="7"]')).to_be_checked()
    assert calls(page, "create") == [["create", "Recovery game", "godot4", []]]
    assert calls(page, "team-check") == [["team-check", [7]]]
    expect(view.locator("#local-games-status")).to_be_hidden()
    notice = picker.locator("#agent-creation-notice")
    expect(notice).to_have_text("The draft was created, but the models could not be connected. "
                                "Choose other models or check the connection settings.")
    expect(page.locator("#toasts .toast")).to_have_count(0)
    expect(view.locator("#local-games-model")).to_have_value("")
    picker.locator("#import-submit").click()
    expect(notice).to_have_text("The selected models still could not be connected. "
                                "Choose other models or check the connection settings.")
    expect(picker.locator("#agent-presets-status")).to_be_hidden()
    expect(page.locator("#toasts .toast")).to_have_count(0)
    assert not calls(page, "save-draft")
    assert not calls(page, "generate")
    picker.locator(".close-modal").click()
    expect(view.locator("#local-games-connect-ai")).to_have_count(0)
    view.locator("#local-games-request").fill("Keep this brief")
    page.evaluate("""() => {
      pywebview.api.game_dev_check_team = async () => ({ok:true,state:'ready',models:[{id:7,state:'ready'}]});
    }""")
    view.locator("#local-games-team-button").click()
    team = page.locator("#workspace-team-modal")
    team.locator("#add-agent-button").click()
    expect(notice).to_be_hidden()
    expect(picker).not_to_have_attribute("aria-describedby", "agent-creation-notice")
    picker.locator("#agent-hub-tab").click()
    picker.locator('#agent-presets label:has(input[value="7"])').click()
    picker.locator("#import-submit").click()
    expect(picker).to_be_hidden()
    expect(team).to_be_visible()
    team.locator(".close-modal").click()
    expect(view.locator("#local-games-model")).to_have_value("7")
    expect(view.locator("#local-games-request")).to_have_value("Keep this brief")
    page.wait_for_function("""() => gameDevMock.calls.some(
        row => row[0] === 'save-draft' && row[2] === null && row[3]?.includes(7))""")


def test_game_manual_connect_uses_shared_form_and_attaches_only_after_check(standalone):
    page = standalone()
    create = start_creation(page)
    create.locator("#local-games-name").fill("Manual game")
    choose_manual_game_models(create)
    create.locator("#local-games-create-submit").click()
    view = game_workspace(page)
    picker = page.locator("#agent-modal")
    expect(picker.locator("#agent-form")).to_be_visible()
    assert calls(page, "team-check") == []
    picker.locator("#agent-name").fill("Manual fixture")
    picker.locator("#agent-model").fill("safe-fixture")
    picker.locator("#agent-base-url").fill("https://example.invalid/v1")
    picker.locator("#agent-api-key").fill("test-key-only")
    picker.locator("#agent-submit").click()
    expect(picker).to_be_hidden()
    expect(view.locator("#local-games-model")).to_have_value("33")
    view.locator("#local-games-team-button").click()
    team = page.locator("#workspace-team-modal")
    expect(team.locator(".agent-card")).to_contain_text("Manual fixture")
    expect(team.locator(".agent-card")).not_to_contain_text("Lead model")
    expect(team.get_by_role("button", name="Recheck model")).to_have_count(0)
    team.locator(".agent-card").click(button="right")
    page.locator("#context-delete").click()
    expect(page.locator("#delete-modal")).to_be_visible()
    page.locator("#confirm-delete").click()
    expect(team.locator(".agent-card")).to_have_count(0)
    expect(team.locator("#agent-grid")).to_have_text("This project has no agents yet.")
    expect(view.locator("#local-games-model")).to_have_value("")
    assert not calls(page, "generate")

def assert_workspace_stepper_capsule(view, stage_count):
    stepper = view.locator(".project-stepper")
    expect(stepper).to_be_visible()
    expect(stepper.locator("li")).to_have_count(stage_count)
    expect(stepper.locator("li.active")).to_have_count(1)
    geometry = stepper.evaluate("""rail => {
      const railStyle = getComputedStyle(rail);
      const activeStyle = getComputedStyle(rail.querySelector('.active'));
      const header = rail.parentElement.querySelector('.topbar');
      const box = rail.getBoundingClientRect();
      const headerBox = header.getBoundingClientRect();
      const itemsFit = [...rail.children].every(item => {
        const rect = item.getBoundingClientRect();
        return item.scrollWidth <= item.clientWidth + 1
          && rect.x >= box.x && rect.right <= box.right
          && rect.y >= box.y && rect.bottom <= box.bottom;
      });
      return {
        bordered: ['Top', 'Right', 'Bottom', 'Left'].every(side =>
          parseFloat(railStyle['border' + side + 'Width']) > 0),
        capsule: parseFloat(railStyle.borderRadius) >= box.height / 2,
        active: activeStyle.borderRadius === railStyle.borderRadius
          && activeStyle.backgroundColor !== 'rgba(0, 0, 0, 0)',
        isolated: box.x > headerBox.x && box.right < headerBox.right && box.y > headerBox.bottom,
        headerLine: parseFloat(getComputedStyle(header).borderBottomWidth) > 0,
        itemsFit,
        font: activeStyle.fontSize,
      };
    }""")
    assert geometry == {
        "bordered": True, "capsule": True, "active": True, "isolated": True,
        "headerLine": True, "itemsFit": True, "font": "12px",
    }


@pytest.mark.parametrize("width", (420, 1040))
def test_game_stepper_uses_an_inset_capsule_and_keeps_stage_buttons(standalone, width):
    page = standalone(language="ru", width=width, scale=125, windows=True)
    view = open_games(page)
    assert_workspace_stepper_capsule(view, 4)
    view.locator("#local-games-request").fill("Локальная игра")
    view.locator('[data-game-stage="plan"]').click()
    expect(view.locator('.project-stepper .active button')).to_have_attribute("data-game-stage", "plan")


@pytest.mark.parametrize("width", (420, 1040))
def test_project_stepper_uses_an_inset_capsule(desktop, width):
    app = desktop(width=width)
    app.start()
    assert_workspace_stepper_capsule(app.page.locator("#project-page"), 4)

def test_game_creation_requires_committed_model_mode_and_accepts_real_preset(standalone):
    page = standalone()
    page.evaluate("""() => pywebview.api.game_dev_models = async () => ({ok:true, models:[
      {id: 7, name: "Lead"}, {id: 8, name: "Designer"}, {id: 9, name: "Tester"}
    ]})""")
    dialog = start_creation(page)
    dialog.locator("#local-games-name").fill("Needs a model choice")
    submit = dialog.locator("#local-games-create-submit")
    expect(submit).to_be_enabled()
    dialog.locator("#local-games-create").evaluate("form => form.requestSubmit()")
    group = dialog.locator("#local-games-creation-models .project-model-tabs")
    expect(group).to_have_attribute("aria-invalid", "true")
    dialog.locator("#local-games-creation-models [data-model-mode=hub]").click()
    picker = page.locator("#project-model-dialog")
    picker.locator("#project-picker-done").click()
    expect(group).to_have_attribute("aria-invalid", "true")
    assert calls(page, "create") == []
    dialog.locator("#local-games-creation-models [data-model-mode=group]").click()
    picker.locator("#project-picker-close").click()
    expect(group).to_have_attribute("aria-invalid", "true")
    dialog.locator("#local-games-creation-models [data-model-mode=group]").click()
    picker.get_by_role("button", name="Fixture team", exact=False).click()
    expect(submit).to_be_enabled()
    expect(group).not_to_have_attribute("aria-invalid", "true")
    submit.click()
    game_workspace(page)
    assert calls(page, "create") == [["create", "Needs a model choice", "godot4", []]]
    assert calls(page, "save-draft") == [["save-draft", GAME_ID, None, ids]
                                        for ids in ([7], [7, 8], [7, 8, 9])]


def test_project_creation_requires_intent_not_just_opened_picker(desktop):
    app = desktop()
    app.start()
    p = app.page
    p.route("**/api/projects/check-environment", lambda route: route.fulfill(json={"requirements": [], "missing_slots": []}))
    p.route("**/api/hub/models", lambda route: route.fulfill(json=[{
        "id": 7, "name": "Fixture", "adapter_type": "openai", "config_json": {"model": "fixture"},
    }]))
    posts = []
    p.on("request", lambda request: posts.append(request) if request.method == "POST"
         and urlsplit(request.url).path == "/api/projects" else None)
    p.locator("#new-project-button").click()
    project_form = p.locator("#project-form")
    submit = project_form.locator("#project-create-submit")
    project_form.locator("#project-name").fill("Needs a model choice")
    expect(submit).to_be_enabled()
    group = project_form.locator(".project-model-tabs")
    project_form.evaluate("form => form.requestSubmit()")
    expect(group).to_have_attribute("aria-invalid", "true")
    picker = p.locator("#project-model-dialog")
    project_form.locator("#project-hub-tab").click()
    expect(picker.locator('input[value="7"]')).to_have_count(1)
    picker.locator("#project-picker-close").click()
    expect(group).to_have_attribute("aria-invalid", "true")
    project_form.locator("#project-hub-tab").click()
    picker.locator('label:has(input[value="7"])').click()
    picker.locator("#project-picker-done").click()
    expect(submit).to_be_enabled()
    project_form.locator("#project-hub-tab").click()
    picker.locator('label:has(input[value="7"])').click()
    picker.locator("#project-picker-done").click()
    submit.click()
    expect(group).to_have_attribute("aria-invalid", "true")
    assert posts == []
    project_form.locator("#project-manual-tab").click()
    expect(group).not_to_have_attribute("aria-invalid", "true")
    expect(submit).to_be_enabled()


def test_game_creation_rechecks_preset_membership_before_opening_a_draft(standalone):
    page = standalone()
    page.evaluate("""() => pywebview.api.game_dev_models = async () => ({ok:true, models:[
      {id: 7, name: "Lead"}, {id: 8, name: "Designer"}, {id: 9, name: "Tester"}
    ]})""")
    lookups = []

    def presets(route):
        lookups.append(True)
        groups = [{"id": 1, "name": "Fixture team", "models": [{"id": n} for n in (7, 8, 9)]}] if len(lookups) == 1 else []
        route.fulfill(json=groups)

    page.route("**/api/hub/presets", presets)
    dialog = start_creation(page)
    dialog.locator("#local-games-name").fill("Preset went away")
    dialog.locator("#local-games-creation-models [data-model-mode=group]").click()
    page.locator("#project-model-dialog").get_by_role("button", name="Fixture team", exact=False).click()
    dialog.locator("#local-games-create-submit").click()
    expect(dialog.locator("#local-games-creation-models .project-model-tabs")).to_have_attribute("aria-invalid", "true")
    assert len(lookups) == 2
    assert not calls(page, "create")
    assert not calls(page, "team-check")


def test_game_invalid_folder_never_bills_or_tests_a_selected_model(standalone):
    page = standalone()
    page.evaluate("""() => {
      pywebview.api.game_dev_create_workspace = async () => ({ok:false, code:'workspace_exists'});
    }""")
    dialog = start_creation(page)
    dialog.locator("#local-games-name").fill("Existing folder")
    choose_models(page, dialog.locator("#local-games-creation-models"))
    dialog.locator("#local-games-create-submit").click()
    expect(dialog.locator("#local-games-location")).to_have_attribute("aria-invalid", "true")
    assert not calls(page, "team-check")
    expect(page.locator("#agent-modal")).to_be_hidden()

@pytest.mark.parametrize("action", ["accept", "retry", "stop", "lost", "change", "cancel"])
def test_game_team_partial_receipts(standalone, action):
    page = standalone()
    page.evaluate("""action => {
      pywebview.api.game_dev_models = async () => ({ok:true, models:[
        {id:7,name:'Lead'}, {id:8,name:'Designer'}, {id:9,name:'Tester'}]});
      let rejected = false;
      pywebview.api.game_dev_check_team = async ({preset_ids}) => {
        gameDevMock.calls.push(['team-check', preset_ids]);
        const id = preset_ids[0];
        if (action === 'stop' && id === 7) await new Promise(resolve => window.finishLead = resolve);
        if (id === 8 && action === 'lost') throw Error('lost reply');
        if (id === 8 && !rejected) {
          rejected = true;
          return {ok:true, state:'failed', models:[{id, state:'limited'}]};
        }
        return {ok:true, state:'ready', models:[{id,state:'ready'}]};
      };
    }""", action)
    editing = action in {"change", "cancel"}
    if editing:
        view = open_games(page, "godot4")
        view.locator("#local-games-request").fill("Keep my draft")
        develop_stage(view)
        view.locator("#local-games-workspace-models [data-model-mode=group]").click()
    else:
        dialog = start_creation(page)
        dialog.locator("#local-games-name").fill("Team test")
        dialog.locator("#local-games-creation-models [data-model-mode=group]").click()
    page.locator("#project-model-dialog").get_by_role("button", name="Fixture team", exact=False).click()
    if not editing:
        dialog.locator("#local-games-create-submit").click()
    panel = page.locator("#game-team-check")
    if action == "stop":
        panel.get_by_role("button", name="Stop after this one").click()
        page.evaluate("() => window.finishLead()")
    expect(panel.locator("#game-team-accept")).to_be_visible()
    if editing:
        assert [x[-1] for x in calls(page, "save-draft") if x[-1]][-1] == [7]
    if action == "retry":
        panel.locator('[data-probe-id="8"]').click()
    elif action == "cancel":
        panel.get_by_role("button", name="Keep current team").click()
    else:
        panel.locator("#game-team-accept").click()
    expect(panel).to_be_hidden()
    expected = [7] if action in {"stop", "lost", "cancel"} else [7, 8, 9] if action == "retry" else [7, 9]
    page.wait_for_function("""expected => JSON.stringify(gameDevMock.calls.filter(
      x => x[0] === "save-draft" && x[3]).at(-1)?.[3]) === JSON.stringify(expected)""", arg=expected)
    probes = [7] if action == "stop" else [7, 8] if action == "lost" else [7, 8, 9]
    if action == "retry":
        probes.append(8)
    assert [x[1] for x in calls(page, "team-check")] == [[i] for i in probes]

@pytest.mark.parametrize("engine", ("unity", "unreal"))
def test_native_engine_approved_build_and_revision(standalone, engine):
    page = standalone(windows=True)
    view = open_games(page, engine)
    brief_stage(view)
    view.locator("#local-games-request").fill("A parkour course")
    develop_stage(view)
    view.get_by_role("button", name="Build game", exact=True).click()
    submitted = calls(page, "generate")[-1][1]
    assert submitted["engine"] == engine and submitted["source_project"] and submitted["approved_plan"]
    page.evaluate("""() => { pywebview.api.game_dev_open = async (id, rev) => {
        window.nativeLaunch = [id, rev]; return {ok:true};
    }}""")
    built = {**FIRST, "project_path": "C:/QA/native", "engine":engine}
    page.evaluate("item => gameDevMock.finish({ok:true,state:'ready',revision:item})", built)
    launch = view.locator("#local-games-open-native")
    expect(launch).to_be_enabled()
    launch.click()
    page.locator('#action-confirm [value="cancel"]').click()
    assert not page.evaluate("window.nativeLaunch")
    page.evaluate("""() => {
        pywebview.api.game_dev_editor_environment = async () => ({ok:true,found:false});
        pywebview.api.game_dev_select_additional_editor = async engine => {
            window.chosenEngine = engine;
            return {ok:true,cancelled:true};
        };
    }""")
    launch.click()
    page.locator('#action-confirm [value="confirm"]').click()
    expect(view.get_by_role("status")).to_contain_text("Editor selection cancelled.")
    assert page.evaluate("window.chosenEngine") == engine
    assert not page.evaluate("window.nativeLaunch")
    page.evaluate("""() => {
        pywebview.api.game_dev_select_additional_editor = async () => ({ok:true,cancelled:false});
    }""")
    launch.click()
    page.locator('#action-confirm [value="confirm"]').click()
    page.wait_for_function("() => !!window.nativeLaunch",timeout=3000)
    assert page.evaluate("window.nativeLaunch") == [GAME_ID,REV_1]
    expect(view.get_by_role("status")).to_contain_text("LoomisGame module" if engine == "unreal" else "Loomis.unity")
    expect(view.locator("#local-games-open-godot")).to_be_hidden()
    expect(view.locator("#local-games-export-roblox")).to_be_hidden()
    brief_stage(view)
    view.locator("#local-games-request").fill("Move the finish higher")
    develop_stage(view)
    view.get_by_role("button",name="Build new revision").click()
    second = calls(page, "generate")[-1][1]
    assert second["engine"] == engine and second["prior_revision"] == REV_1
    page.evaluate("item => gameDevMock.finish({ok:true,state:'ready',revision:item})", {**built,"revision_id":REV_2})


@pytest.mark.parametrize("engine", ["godot4", "roblox-studio", "unity", "unreal"])
def test_game_excerpt_requires_review_and_only_sends_selected_text(standalone, engine):
    page = standalone(windows=True)
    view = open_games(page, engine)
    text = view.locator("#local-games-request")
    text.fill("Start here")
    notes = view.locator("#local-games-notes")
    notes.locator(":scope > summary").click()
    for note in ("Keep jumps short\nPrivate memo", "Do not send"):
        notes.locator("#local-games-note-open").click()
        notes.locator("#local-games-note-text").fill(note)
        notes.locator("#local-games-note-save").click()
        expect(notes.locator("li summary").last).to_have_text(note.splitlines()[0])
    action = notes.locator("li").first.locator(".game-excerpt-button")
    dialog = page.locator("#local-games-excerpt")
    partial = page.locator("#local-games-excerpt-text")
    confirm = page.locator("#local-games-excerpt-add")
    action.click()
    expect(partial).to_have_value("Keep jumps short\nPrivate memo")
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(partial).to_have_value("")
    expect(text).to_have_value("Start here")
    action.click()
    partial.fill("X"*4000)
    expect(confirm).to_be_disabled()
    partial.fill("Start here")
    expect(confirm).to_be_disabled()
    partial.fill("Keep jumps short")
    confirm.click()
    expected = "Start here\n\nKeep jumps short"
    expect(text).to_have_value(expected)
    assert not calls(page,"game-plan-start") and not calls(page,"generate")
    assert [r[2] for r in calls(page, "note")] == ["add","add"]
    develop_stage(view)
    assert calls(page,"game-plan-start")[-1][2]["brief"] == expected
    view.get_by_role("button", name="Build game", exact=True).click()
    assert calls(page,"generate")[-1][1]["request"] == expected


def test_game_file_preview_revises_plan_and_preserves_original(standalone):
    page = standalone(windows=True)
    view = open_games(page, "unity")
    text = view.locator("#local-games-request")
    text.fill("Build a maze")
    develop_stage(view)
    brief_stage(view)
    page.evaluate("""() => {
      pywebview.api.game_dev_material = async (id,parent,action,name) => {
        if (action === 'import') return {ok:true, materials:[
            {path:['art.png'],directory:false}, {path:['docs','Plan.MD'],directory:false}]};
        window.previewed = [id,parent,action,name];
        return {ok:true,text:"Collect five items\\nDo not send the rest"};
      };
    }""")
    fold = open_game_materials(view)
    fold.locator("#local-games-material-add").click()
    actions = fold.locator(".game-excerpt-button")
    expect(actions).to_have_count(1)
    assert not page.evaluate("window.previewed")
    actions.click()
    partial = page.locator("#local-games-excerpt-text")
    expect(partial).to_have_value("Collect five items\nDo not send the rest")
    assert page.evaluate("window.previewed") == [GAME_ID, ["docs"], "preview", "Plan.MD"]
    partial.fill("Collect five items")
    page.locator("#local-games-excerpt-add").click()
    expected = "Build a maze\n\nCollect five items"
    expect(text).to_have_value(expected)
    expect(fold.locator("li")).to_have_count(2)
    expect(view.locator('[data-game-stage="develop"]')).to_be_disabled()
    develop_stage(view)
    assert [r[2]["brief"] for r in calls(page,"game-plan-start")] == ["Build a maze",expected]
    view.locator("#local-games-back").click()
    again = open_existing(page,"QA game")
    brief_stage(again)
    expect(again.locator("#local-games-request")).to_have_value(expected)


def test_late_material_preview_cannot_follow_user_to_another_game(standalone):
    other = {**FIRST, "game_id": "other-game", "title": "Another game"}
    page = standalone(initial=[SECOND, other], godot=GODOT)
    view = open_existing(page, "Skyline II")
    brief_stage(view)
    page.evaluate("""() => {
      pywebview.api.game_dev_material = async (id, parent, action) => {
        if (action === 'import') return {ok:true, materials:[{path:['secret.md'],directory:false}]};
        return new Promise(resolve => {
          window.finishPreview = () => resolve({ok:true, text:'Private file'});
        });
      };
    }""")
    fold = open_game_materials(view)
    fold.locator("#local-games-material-add").click()
    action = fold.locator(".game-excerpt-button")
    action.click()
    expect(action).to_be_disabled()
    view.locator("#local-games-back").click()
    second = open_existing(page, "Another game")
    brief_stage(second)
    page.evaluate("() => { finishPreview(); return new Promise(requestAnimationFrame); }")
    expect(page.locator("#local-games-excerpt")).to_be_hidden()
    expect(page.locator("#local-games-excerpt-text")).to_have_value("")
    expect(second.locator("#local-games-request")).not_to_have_value("Private file")
    assert not calls(page, "game-plan-start")


@pytest.mark.parametrize("engine,lang,width", [
    ("unity", "ru", 1040), ("unreal", "en", 520), ("godot4", "en", 1040), ("roblox-studio", "ru", 480),
])
def test_game_dimension_switch(standalone, engine, lang, width):
    page = standalone(language=lang, width=width, windows=True, motion="no-preference")
    dialog = start_creation(page, engine)
    group = dialog.get_by_role("radiogroup", name="Формат игры" if lang == "ru" else "Game format")
    before, after = ("3D", "2D") if engine == "roblox-studio" else ("2D", "3D")
    selected = group.get_by_role("radio", name=before)
    expect(selected).to_be_checked()
    selected.press("ArrowLeft" if before == "3D" else "ArrowRight")
    expect(group.get_by_role("radio", name=after)).to_be_checked()
    expect(group).to_have_css("display", "grid")
    page.wait_for_timeout(350)
    assert group.evaluate("e => e.scrollWidth <= e.clientWidth")
    assert dialog.evaluate("e => e.scrollWidth <= e.clientWidth")
    dialog.locator("#local-games-name").fill("Skyline")
    choose_manual_game_models(dialog)
    dialog.locator("#local-games-create-submit").click()
    view = game_workspace(page)
    close_game_model_recovery(page)
    expect(view.locator("#local-games-work-dimension")).to_have_text(after)
    view.locator("#local-games-back").click()
    expect(page.locator(".game-library-card")).to_contain_text(after)
    expect(open_existing(page, "Skyline").locator("#local-games-work-dimension")).to_have_text(after)


def test_game_dimension_reduced_motion_and_back_navigation(standalone):
    page = standalone(motion="reduce", windows=True)
    dialog = start_creation(page, "godot4")
    group = dialog.locator(".game-dimension")
    group.get_by_role("radio", name="3D").click()
    assert group.evaluate("e => getComputedStyle(e, '::before').transitionDuration") == "0s"
    dialog.locator("#local-games-create-back").click()
    dialog.locator("[data-engine=unity]").click()
    expect(group.get_by_role("radio", name="3D")).to_be_checked()
    dialog.locator("#local-games-close").click()
    start_creation(page, "unity")
    expect(group.get_by_role("radio", name="2D")).to_be_checked()


def test_source_preview_is_plain_text_and_launch_requires_confirmation(standalone):
    page = standalone(initial=[{**FIRST, "kind": "source", "request_id": "example"}], godot=GODOT)
    page.evaluate("""() => {
      pywebview.api.game_dev_source_preview = async () => ({ok:true, files:{
        "Main.gd": "extends Node2D", "Tactics.gd": "<img src=x onerror=alert(1)>"
      }});
    }""")
    view = open_existing(page, "Skyline")
    view.locator("#local-games-source summary").click()
    expect(view.locator("#local-games-source-text")).to_have_text("extends Node2D")
    view.locator("#local-games-source-file").select_option("Tactics.gd")
    expect(view.locator("#local-games-source-text")).to_have_text("<img src=x onerror=alert(1)>")
    expect(view.locator("#local-games-source-text img")).to_have_count(0)
    expect(view.locator("#local-games-export-roblox")).to_be_hidden()
    view.locator("#local-games-open-godot").click()
    page.locator('#action-confirm [value="cancel"]').click()
    assert not calls(page, "open")
    view.locator("#local-games-open-godot").click()
    page.locator('#action-confirm [value="confirm"]').click()
    expect(view.get_by_role("status")).to_contain_text("Requested to open")
    assert len(calls(page, "open")) == 1


def test_manual_source_review_requires_consent_and_handles_cancellation(standalone):
    page = standalone(initial=[{**FIRST, "kind": "source", "request_id": "example"}], godot=GODOT)
    page.evaluate("""() => {
      pywebview.api.game_dev_source_changes = async () => ({ok:true, digest:"abc", skipped:["Gone.gd"],
        changes:{"Main.gd":{before:"extends Node",after:"<img src=x>"}, "Skip.gd":{before:"a",after:"b"}}});
    }""")
    view = open_existing(page, "Skyline")
    brief_stage(view)
    view.locator("#local-games-request").fill("Make the ship faster")
    develop_stage(view)
    build = view.locator("#local-games-build")
    build.click()
    dialog = page.locator("#local-games-edit-review")
    expect(dialog).to_be_visible(timeout=3000)
    expect(dialog.locator("input:checked")).to_have_count(0)
    expect(dialog.locator("#local-games-edit-skipped")).to_contain_text("Gone.gd")
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    assert not calls(page, "generate")
    build.click()
    dialog.locator("summary").first.click()
    expect(dialog.locator("pre").nth(1)).to_have_text("<img src=x>")
    expect(dialog.locator("img")).to_have_count(0)
    dialog.locator("input").first.check()
    dialog.locator("#local-games-edit-submit").click()
    expect(dialog).to_be_hidden()
    page.wait_for_function("() => gameDevMock.calls.some(c => c[0] === 'generate')", timeout=2500)
    assert calls(page, "generate")[0][1]["review_edits"] == {"names": ["Main.gd"], "digest": "abc"}


def test_script_warning_distinguishes_gameplay_from_compilation(standalone):
    page = standalone(initial=[{**FIRST, "kind": "source", "request_id": "example"}], godot=GODOT)
    page.evaluate("""() => {
      pywebview.api.game_dev_check_scripts = async () => ({ok:true, status:"passed", checked:1, total:1,
        warnings:["Main.server.luau:2: ServerLocalPlayer", "Main.server.luau:3: BrickColorType"]});
    }""")
    view = open_existing(page, "Skyline")
    view.locator("#local-games-script-check").click()
    page.locator('#action-confirm [value="confirm"]').click()
    report = view.locator("#local-games-script-report")
    expect(report).to_contain_text("Studio Play")
    expect(report).to_contain_text("LocalPlayer")
    expect(report).to_contain_text("Color3")
    expect(view.locator("#local-games-repair")).to_be_hidden()


def test_script_checks_and_repair_each_require_confirmation(standalone):
    page = standalone(initial=[{**FIRST, "kind": "source", "request_id": "example"}], godot=GODOT)
    page.evaluate("""() => {
      pywebview.api.game_dev_check_scripts = async (...args) => {
        gameDevMock.calls.push(["compile", ...args]);
        return {ok:true, status:"failed", issues:["Main.gd:3: Parse Error"], ticket:"one"};
      };
      pywebview.api.game_dev_repair_scripts = async (...args) => {
        gameDevMock.calls.push(["repair", ...args]);
        return {ok:true, state:"running", request_id:"fix-1", preset_id:7};
      };
    }""")
    view = open_existing(page, "Skyline")
    check = view.locator("#local-games-script-check")
    repair = view.locator("#local-games-repair")
    check.click()
    page.locator('#action-confirm [value="cancel"]').click()
    assert not calls(page, "compile")
    check.click()
    page.locator('#action-confirm [value="confirm"]').click()
    expect(view.locator("#local-games-script-report")).to_contain_text("Main.gd:3")
    repair.click()
    page.locator('#action-confirm [value="cancel"]').click()
    assert not calls(page, "repair")
    repair.click()
    page.locator('#action-confirm [value="confirm"]').click()
    expect(repair).to_be_hidden()
    assert calls(page, "repair") == [["repair", GAME_ID, REV_1, "one"]]


@pytest.mark.parametrize("engine", ["unity", "unreal"])
def test_native_compilation_requires_consent_and_extended_output_is_one_shot(standalone, engine):
    page = standalone(windows=True)
    view = open_games(page, engine)
    view.locator("#local-games-request").fill("A space game")
    develop_stage(view)
    extended = view.locator("#local-games-extended-output")
    expect(extended).not_to_be_checked()
    extended.check()
    view.locator("#local-games-build").click()
    assert calls(page, "generate")[-1][1]["extended_output"] is True
    expect(extended).not_to_be_checked()
    built = {**FIRST, "project_path": "C:/QA/native", "engine":engine, "kind":"source", "request_id":"fixture"}
    page.evaluate("""item => {
      pywebview.api.game_dev_check_scripts = async (...args) => {
        gameDevMock.calls.push(["compile", ...args]);
        return {ok:true, status:"incomplete"};
      };
      gameDevMock.finish({ok:true,state:'ready',revision:item});
    }""", built)
    check = view.locator("#local-games-script-check")
    expect(check).to_be_visible()
    check.click()
    page.locator('#action-confirm [value="cancel"]').click()
    assert not calls(page, "compile")
    check.click()
    page.locator('#action-confirm [value="confirm"]').click()
    expect(view.locator("#local-games-script-report")).to_contain_text("Check incomplete")
    expect(view.locator("#local-games-repair")).to_be_hidden()
    assert len(calls(page, "compile")) == 1

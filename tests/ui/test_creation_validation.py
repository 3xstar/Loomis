"""Creation feedback with enabled, safe-to-repeat controls."""
import pytest
from playwright.sync_api import expect
import re

from test_desktop import browser, desktop
from test_gamedev_desktop import (
    GAME_ID, ROOT, calls, choose_manual_game_models, game_workspace, standalone, start_creation,
)


@pytest.fixture
def isolated_database():
    pass


def open_project_creation(desktop, motion="reduce"):
    app = desktop(width=1040, height=800, motion=motion)
    app.start()
    p = app.page
    p.route("**/api/projects/check-environment", lambda route: route.fulfill(json={"requirements": [], "missing_slots": []}))
    p.locator("#new-project-button").click()
    return p, p.locator("#project-form")


@pytest.mark.parametrize("kind", ["project", "game"])
@pytest.mark.parametrize("motion", ["no-preference", "reduce"])
def test_click_marks_missing_name_and_models_without_disabling_creation(desktop, standalone, kind, motion):
    if kind == "project":
        page, form = open_project_creation(desktop, motion)
        for_name = "#project-name"
        action = "#project-create-submit"
        manual = "#project-manual-tab"
    else:
        page = standalone(motion=motion)
        dialog = start_creation(page)
        form = dialog.locator("#local-games-create")
        expect(dialog.locator("#local-games-environment-state")).to_have_text("Editor found.")
        for_name = "#local-games-name"
        action = "#local-games-create-submit"
        manual = "#local-games-manual-tab"
    attempts = []
    page.on("request", lambda request: attempts.append(request)
            if request.method == "POST" and request.url.endswith("/api/projects") else None)
    button, name, modes = (form.locator(selector) for selector in (action, for_name, ".project-model-tabs"))
    expect(button).to_be_enabled()
    button.click()
    expect(name).to_have_attribute("aria-invalid", "true")
    expect(modes).to_have_attribute("aria-invalid", "true")
    expect(name).to_be_focused()
    expect(button).to_be_enabled()
    for target in (name, modes):
        expect(target).to_have_class(re.compile(r"\bcreation-invalid\b"))
        names = target.evaluate("el => el.getAnimations().map(a => a.animationName)")
        assert "creation-invalid-glow" in names
        assert ("creation-invalid-shake" in names) == (motion == "no-preference")
    frames = modes.evaluate("""el => {
      const glow = el.getAnimations().find(a => a.animationName === "creation-invalid-glow");
      const frames = glow.effect.getKeyframes();
      const dot = document.querySelector(".integration-alert");
      return {duration:glow.effect.getTiming().duration, frames:frames.map(f => f.boxShadow),
        offsets:frames.map(f => f.offset), warning:getComputedStyle(dot, "::after").backgroundColor};
    }""")
    assert frames["duration"] == 2000
    assert frames["offsets"] == [0, .08, .9, 1]
    assert frames["frames"][0] == frames["frames"][-1]
    assert frames["frames"][1] == frames["frames"][2]
    assert frames["warning"] == "rgb(239, 68, 68)"
    assert frames["warning"] in frames["frames"][1]
    expect(modes).not_to_have_class(re.compile(r"\bcreation-invalid\b"), timeout=3500)
    expect(modes).to_have_attribute("aria-invalid", "true")
    assert "239, 68, 68" not in modes.evaluate("el => getComputedStyle(el).boxShadow")
    expect(form.locator("[data-create-feedback]")).to_contain_text("Choose models")
    name.fill("Corrected name")
    expect(name).not_to_have_attribute("aria-invalid", "true")
    expect(modes).to_have_attribute("aria-invalid", "true")
    name.press("Enter")
    expect(modes).to_have_attribute("aria-invalid", "true")
    form.locator(manual).click()
    expect(modes).not_to_have_attribute("aria-invalid", "true")
    expect(button).to_be_enabled()
    assert not attempts
    if kind == "game":
        assert not calls(page, "create")


def test_project_recheck_matches_tool_picker_height(desktop):
    page, form = open_project_creation(desktop)
    page.route("**/api/projects/check-environment", lambda route: route.fulfill(json={
        "tools": [{"tool": "git", "installed": False, "status": "Not found"}],
    }))
    panel = form.locator("#create-environment-preflight")
    panel.locator("[data-recheck]").click()
    pick = panel.locator(".component-path-button")
    expect(pick).to_be_visible()
    assert panel.locator("[data-recheck]").bounding_box()["height"] == pick.bounding_box()["height"]


def test_project_range_validation_marks_the_actual_input(desktop):
    page, form = open_project_creation(desktop)
    form.locator("#project-name").fill("Deadline check")
    form.locator("#project-manual-tab").click()
    deadline = form.locator("#project-deadline")
    deadline.fill("1441")
    button = form.locator("#project-create-submit")
    expect(button).to_be_enabled()
    form.evaluate("el => el.requestSubmit()")
    expect(deadline).to_have_attribute("aria-invalid", "true")
    expect(deadline).to_be_focused()
    deadline.fill("60")
    expect(deadline).not_to_have_attribute("aria-invalid", "true")


def test_game_create_twice_while_pending_creates_only_once(standalone):
    page = standalone()
    page.evaluate("""([id, root]) => {
      pywebview.api.game_dev_create_workspace = (title, engine, ids) => {
        gameDevMock.calls.push(["create", title, engine, ids]);
        return new Promise(resolve => {
          gameDevMock.finishCreation = () => resolve({ok:true,
            workspace:{game_id:id, title, engine, model_ids:ids, brief:""},
            folder_path:root + String.fromCharCode(92) + title, materials:[]});
        });
      };
    }""", [GAME_ID, ROOT])
    dialog = start_creation(page)
    dialog.locator("#local-games-name").fill("One draft only")
    choose_manual_game_models(dialog)
    expect(dialog.locator("#local-games-environment-state")).to_have_text("Editor found.")
    submit = dialog.locator("#local-games-create-submit")
    submit.click()
    expect(dialog.locator("#local-games-create")).to_have_attribute("aria-busy", "true")
    expect(submit).to_be_enabled()
    submit.click()
    dialog.locator("#local-games-create").evaluate("el => el.requestSubmit()")
    assert calls(page, "create") == [["create", "One draft only", "godot4", []]]
    page.evaluate("() => gameDevMock.finishCreation()")
    game_workspace(page)


def test_native_rejected_location_highlights_path_until_it_is_changed(standalone):
    page = standalone()
    page.evaluate("""() => {
      pywebview.api.game_dev_create_workspace = async () => ({ok:false, code:'workspace_exists'});
    }""")
    dialog = start_creation(page)
    dialog.locator("#local-games-name").fill("Existing folder")
    choose_manual_game_models(dialog)
    expect(dialog.locator("#local-games-environment-state")).to_have_text("Editor found.")
    dialog.locator("#local-games-create-submit").click()
    location = dialog.locator("#local-games-location")
    expect(location).to_have_attribute("aria-invalid", "true")
    dialog.locator("#local-games-location-pick").click()
    expect(location).not_to_have_attribute("aria-invalid", "true")
    expect(dialog.locator("#local-games-create-submit")).to_be_enabled()


def test_project_create_twice_while_pending_posts_only_once(desktop):
    page, form = open_project_creation(desktop)
    posts = []

    def hold_create(route):
        if route.request.method != "POST":
            route.fallback()
            return
        posts.append(route)

    page.route("**/api/projects", hold_create)
    form.locator("#project-name").fill("One project only")
    form.locator("#project-manual-tab").click()
    submit = form.locator("#project-create-submit")
    with page.expect_request(lambda request: request.method == "POST" and request.url.endswith("/api/projects")):
        submit.click()
    expect(form).to_have_attribute("aria-busy", "true")
    expect(submit).to_be_enabled()
    submit.click()
    form.evaluate("el => el.requestSubmit()")
    assert len(posts) == 1
    posts[0].fulfill(status=409, json={"detail": "Эта папка уже используется. Выберите другую папку проекта."})
    expect(form.locator("#project-workspace")).to_have_attribute("aria-invalid", "true")
    expect(form).not_to_have_attribute("aria-busy", "true")


@pytest.mark.parametrize("language", ["ru", "en"])
@pytest.mark.parametrize("width,height,scale", [(1280, 820, 100), (820, 620, 130)])
def test_compact_commit_target(desktop, language, width, height, scale):
    app = desktop(width, height, language, scale)
    app.start()
    page = app.page
    page.route("**/api/projects/check-environment", lambda route: route.fulfill(json={"requirements": [], "missing_slots": []}))
    page.locator("#new-project-button").click()
    mode = page.locator("#project-commit-mode")
    count = page.locator("#project-target-commit-count")
    expect(count).to_be_disabled()
    mode.select_option("exact_count")
    expect(count).to_be_enabled()
    for value, valid in (("0", False), ("1", True), ("51", False), ("50", True)):
        count.fill(value)
        assert count.evaluate("el => el.validity.valid") == valid
    count.blur()
    row = page.locator("#project-target-commit-count-field")
    row.scroll_into_view_if_needed()
    label = row.locator("label").bounding_box()
    box = count.bounding_box()
    assert label["height"] < box["height"]
    gap = (box["x"] - label["x"] - label["width"]) / (scale / 100)
    assert 5 <= gap <= 11
    expect(count).to_have_css("text-align", "center")
    expect(count).to_have_css("appearance", "textfield")
    # Inspect rendered glyphs as WebView may reserve space for native steppers.
    from io import BytesIO
    from PIL import Image
    for value in ("9", "50"):
        count.fill(value)
        count.blur()
        pixels = Image.open(BytesIO(count.screenshot())).convert("L")
        columns = [x for x in range(2, pixels.width - 2)
                   if any(pixels.getpixel((x, y)) > 145 for y in range(3, pixels.height - 3))]
        assert columns and abs((columns[0] + columns[-1] + 1 - pixels.width) / 2) <= 2
    count.focus()
    count.press("ArrowDown")
    expect(count).to_have_value("49")
    assert abs(box["y"] + box["height"] / 2 - label["y"] - label["height"] / 2) < 2
    assert box["width"] <= row.bounding_box()["width"] / 3
    assert row.evaluate("el => el.scrollWidth <= el.clientWidth")
    mode.select_option("sequential")
    expect(count).to_be_disabled()
    expect(row).to_be_hidden()

"""Both creation forms render and edit a committed selection from the same panel."""
import pytest
from playwright.sync_api import expect

from test_desktop import browser, desktop  # noqa: F401
from test_gamedev_desktop import MODEL, standalone, start_creation  # noqa: F401


@pytest.fixture
def isolated_database():
    pass


@pytest.mark.parametrize(("width", "motion"), [(1040, "no-preference"), (420, "reduce")])
def test_shared_creation_model_summary_help_pencil_and_cancel(desktop, standalone, width, motion):
    app = desktop(width=width, height=690, language="ru", scale=125, motion=motion)
    app.start()
    project = app.page
    project.route("**/api/projects/check-environment",
                  lambda route: route.fulfill(json={"requirements": [], "missing_slots": []}))
    project.route("**/api/hub/models", lambda route: route.fulfill(json=[{
        "id": 7, "name": MODEL, "adapter_type": "openai", "config_json": {"model": "fixture"},
    }]))
    project.locator("#new-project-button").click()
    game = standalone(width=width, language="ru", scale=125, motion=motion)
    start_creation(game)

    observed = []
    for page, prefix, host in ((project, "project", "#project-creation-models"),
                              (game, "local-games", "#local-games-creation-models")):
        panel = page.locator(host)
        summary = panel.locator(".project-model-summary")
        tooltip = panel.locator(".setting-tooltip")
        help_button = panel.get_by_role("button", name="Справка: Модели проекта")
        expect(help_button).to_have_attribute("aria-describedby", f"{prefix}-models-help")
        help_button.hover()
        expect(tooltip).to_have_css("opacity", "1")
        expect(tooltip).to_contain_text("готовый набор из пресета")
        expect(tooltip).to_contain_text("после создания")
        expect(summary).to_have_attribute("inert", "")

        panel.locator("[data-model-mode=hub]").click()
        picker = page.locator("#project-model-dialog")
        picker.locator('label:has(input[value="7"])').click()
        expect(summary).to_have_attribute("inert", "")
        picker.locator("#project-picker-done").click()
        expect(summary).not_to_have_attribute("inert", "")
        expect(summary.locator(".project-model-badge")).to_have_text(MODEL)
        pencil = summary.get_by_role("button", name="Изменить выбор")
        expect(pencil.locator("svg")).to_have_count(1)
        expect(pencil).to_have_text("")
        transition = summary.evaluate("""el => {
          const s = getComputedStyle(el);
          return [s.transitionProperty, s.transitionDuration, s.transitionTimingFunction];
        }""")
        observed.append((tooltip.inner_text(), transition, pencil.evaluate("el => getComputedStyle(el).width")))
        pencil.click()
        expect(picker.locator('input[value="7"]')).to_be_checked()
        picker.locator('label:has(input[value="7"])').click()
        picker.locator("#project-picker-close").click()
        expect(summary.locator(".project-model-badge")).to_have_text(MODEL)
        pencil.click()
        expect(picker.locator('input[value="7"]')).to_be_checked()
        picker.locator('label:has(input[value="7"])').click()
        picker.locator("#project-picker-done").click()
        expect(summary).to_have_attribute("inert", "")
    assert observed[0] == observed[1]
    expected_transition = ("grid-template-rows, opacity, transform", "0.18s, 0.18s, 0.18s", "ease-out, ease-out, ease-out")
    assert tuple(observed[0][1]) == (expected_transition if motion == "no-preference" else ("none", "0s", "ease"))

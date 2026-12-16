"""Exercise the actual project context-menu action and native dispatch."""

import pytest
from playwright.sync_api import expect

from test_desktop import browser, desktop  # noqa: F401


@pytest.fixture
def isolated_database():
    pass


@pytest.mark.parametrize("native_code", ["ok", "not_windows", "unavailable"])
def test_project_context_menu_prefers_native_and_does_not_repeat_an_uncertain_launch(desktop, native_code):
    shell = desktop()
    page = shell.page
    fixture = f"""
      window.openedProjects = [];
      window.pywebview = {{api: {{
        load_session: async () => null,
        load_preferences: async () => ({{}}),
        save_session: async () => true,
        project_open_local_folder: async id => {{
          openedProjects.push(id);
          return {{ok: {str(native_code == "ok").lower()}, code: "{native_code}", error: "Simulated shell error"}};
        }}
      }}}};
    """
    if native_code != "ok":
        page.add_init_script(fixture)
    fallback = []

    def open_folder(route):
        fallback.append(route.request.method)
        route.fulfill(status=204)

    page.route("**/api/projects/2/open-folder", open_folder)
    shell.start()
    if native_code == "ok":
        # The GameDev bridge can appear after the startup-session promise.
        page.evaluate(fixture)
    page.get_by_role("button", name="Project B", exact=True).click(button="right")
    context = page.locator("#project-context-menu")
    expect(context).to_be_visible()
    control = context.locator('[data-project-action="folder"]')
    if native_code == "not_windows":
        with page.expect_response("**/api/projects/2/open-folder"):
            control.click()
    else:
        control.click()
    page.wait_for_function("openedProjects.length === 1")
    assert page.evaluate("openedProjects") == [2]
    if native_code == "not_windows":
        assert fallback == ["POST"]
    elif native_code == "unavailable":
        expect(page.locator("#toasts")).to_contain_text("Simulated shell error")
    if native_code != "not_windows":
        assert fallback == []

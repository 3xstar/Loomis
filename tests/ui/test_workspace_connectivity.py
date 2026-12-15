"""Settings do not expose or trigger the old manual connection probe."""
from playwright.sync_api import expect

from test_desktop import ORIGIN, browser, desktop, isolated_database


def test_desktop_settings_no_longer_expose_or_run_probe(desktop):
    app = desktop()
    page = app.page
    checks = []
    page.route("**/api/desktop/connection", lambda route: (checks.append(route.request.url), route.abort()))
    page.goto(ORIGIN + "?desktop=1")
    project = page.get_by_role("button", name="Project A", exact=True)
    expect(project).to_have_attribute("aria-current", "true")
    page.get_by_role("button", name="Settings", exact=True).click()
    expect(page.get_by_role("button", name="Check connection", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="Continue offline", exact=True)).to_have_count(0)
    assert checks == []
    assert not app.requests["auth/refresh"]

"""Connectivity checks run only by request and never change the workspace mode."""
from playwright.sync_api import expect

from test_desktop import ORIGIN, browser, desktop, isolated_database


def test_desktop_diagnostic_reports_failure_and_recovery_without_replaying_requests(desktop):
    app = desktop()
    page = app.page
    checks = []
    statuses = iter(["service_unavailable", "authentication_required", "connected"])

    def probe(route):
        assert route.request.method == "GET"
        assert route.request.headers.get("authorization") == "Bearer test-access"
        checks.append(route.request.url)
        route.fulfill(status=200, json={"status": next(statuses)})

    page.route("**/api/desktop/connection", probe)
    page.goto(ORIGIN + "?desktop=1")
    project = page.get_by_role("button", name="Project A", exact=True)
    expect(project).to_have_attribute("aria-current", "true")
    page.get_by_role("button", name="Settings", exact=True).click()
    button = page.get_by_role("button", name="Check connection", exact=True)
    detail = page.locator("#workspace-connection-detail")
    expect(button).to_be_visible()
    assert checks == []
    button.click()
    expect(detail).to_have_text("The Loomis service did not respond. Your internet connection may still be working.")
    button.click()
    expect(detail).to_have_text("Loomis could not verify your current sign-in. Check your account and try again.")
    button.click()
    expect(detail).to_have_text("Loomis is reachable.")
    assert len(checks) == 3
    assert not app.requests["auth/refresh"]
    assert page.get_by_role("button", name="Continue offline", exact=True).count() == 0


def test_decision_is_conservative_about_network_signals_and_offline_eligibility(desktop):
    app = desktop()
    app.start()
    result = app.page.evaluate("""() => {
      const {classify, offer} = LoomisConnectivity;
      const decision = (connection, mode, offlineReady, busy=false) => offer({connection, mode, offlineReady, busy});
      return [
        classify("service_unavailable", false),
        classify("service_unavailable", true),
        classify("connected", false),
        classify("authentication_required", false),
        classify("local_unreachable", true),
        decision("service_unavailable", "online", false),
        decision("authentication_required", "online", true),
        decision("service_unavailable", "online", true, true),
        decision("service_unavailable", "online", true),
        decision("connected", "offline", true),
        decision("connected", "online", true),
      ];
    }""")
    assert result == [
        "network_unavailable", "service_unavailable", "connected",
        "authentication_required", "local_unreachable", None, None, None,
        "continue_offline", "return_online", None,
    ]
    app.page.get_by_role("button", name="Settings", exact=True).click()
    expect(app.page.get_by_role("button", name="Check connection", exact=True)).not_to_be_visible()


def test_locking_workspace_discards_in_flight_connection_check(desktop):
    app = desktop()
    page = app.page
    delayed = []
    page.route("**/api/desktop/connection", lambda route: delayed.append(route))
    page.goto(ORIGIN + "?desktop=1")
    page.get_by_role("button", name="Settings", exact=True).click()
    with page.expect_request("**/api/desktop/connection"):
        page.get_by_role("button", name="Check connection", exact=True).click()
    detail = page.locator("#workspace-connection-detail")
    expect(detail).to_have_text("Checking the Loomis connection…")
    page.evaluate("showWorkspace(false)")
    expect(detail).to_have_text("")

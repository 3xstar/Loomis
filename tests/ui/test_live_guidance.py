"""A guidance retry reuses its receipt, not the normal chat transport."""
from uuid import uuid4

from playwright.sync_api import expect

from test_desktop import browser, desktop, isolated_database


def test_guidance_preserves_text_and_reuses_receipt_after_disconnect(desktop):
    app = desktop()
    page = app.page
    scope = str(uuid4())
    sent = []
    items = []

    def guidance_routes(route):
        if route.request.method == "GET":
            route.fulfill(json={"scope": scope, "items": items})
            return
        sent.append(route.request.post_data_json)
        if len(sent) == 1:
            route.abort("internetdisconnected")
            return
        items.append({"request_id": sent[-1]["request_id"], "state": "queued", "text": sent[-1]["text"], "step": None})
        route.fulfill(json=items[-1])

    page.route("**/api/projects/1/guidance", guidance_routes)
    app.start()
    app.sockets[1][-1].send('{"type":"status","status":"running"}')
    page.get_by_text("Guidance during work", exact=True).click()
    editor = page.locator("#guidance-input")
    editor.fill("Keep player controls unchanged")
    page.get_by_role("button", name="Send guidance", exact=True).click()
    expect(page.locator("#guidance-feedback")).to_have_text("Delivery was not confirmed. Check the message status first.")
    expect(editor).to_have_value("Keep player controls unchanged")
    page.evaluate("window.dispatchEvent(new Event('online'))")
    assert len(sent) == 1
    page.get_by_role("button", name="Check delivery", exact=True).click()
    expect(page.locator("#guidance-history")).to_contain_text("Saved, waiting for the next request")
    expect(editor).to_have_value("")
    assert len(sent) == 2 and sent[0] == sent[1]
    assert app.requests["projects/1/chat"] == 0
    items[0]["state"] = "delivered"
    app.sockets[1][-1].send('{"type":"guidance_changed"}')
    expect(page.locator("#guidance-history")).to_contain_text("Included in a request")

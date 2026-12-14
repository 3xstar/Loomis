"""Deferring an accepted request unlocks composition without a second model call."""
import pytest
from playwright.sync_api import expect

from test_desktop import browser, desktop, isolated_database


@pytest.mark.parametrize("lose_defer_ack", [False, True])
def test_defer_can_be_reopened_and_checked_without_model_replay(desktop, lose_defer_ack):
    app = desktop()
    page = app.page
    root = "/api/projects/1/chat"
    original = "The original request"
    next_draft = "My next draft, do not overwrite"
    sent, requests = [], []
    saved = {}
    deferred = False

    def send(route):
        sent.append(route.request.post_data_json)
        route.abort("internetdisconnected")

    def get_receipt(route):
        requests.append(("status", route.request.method))
        assert route.request.url.endswith(sent[0]["request_id"])
        route.fulfill(json={"receipt_state": "pending", **({"deferred": True} if deferred else {})})

    def defer(route):
        nonlocal deferred
        old = app.chat_drafts[1]
        assert old["delivery"]["request_id"] == sent[0]["request_id"]
        assert old["text"] == next_draft
        assert route.request.post_data_json == {"version": old["version"]}
        requests.append(("defer", route.request.method))
        app.chat_drafts[1] = {
            "version": old["version"] + 1, "text": next_draft, "delivery": None, "has_deferred": True,
        }
        deferred = True
        if lose_defer_ack:
            route.abort("internetdisconnected")
        else:
            route.fulfill(json={"deferred": True, "draft": app.chat_drafts[1]})

    def review(route):
        requests.append(("list", route.request.method))
        route.fulfill(json={"items": [{
            "request_id": sent[0]["request_id"], "question": original, "filename": None,
            "state": saved.get("state", "pending"), "created_at": "2026-01-03T00:00:00Z",
        }], "next_before_id": None})

    page.route("**" + root, send)
    page.route("**" + root + "/receipts/*", get_receipt)
    page.route("**" + root + "/receipts/*/defer", defer)
    page.route("**" + root + "/deferred", review)
    app.start()
    composer = page.locator("#message-input")
    send_button = page.locator("#send-button")
    composer.fill(original)
    send_button.click()
    expect(page.locator("#chat-delivery-status")).to_have_text("Delivery was not confirmed. Check the message status first.")
    page.get_by_role("button", name="Check delivery").click()
    later = page.get_by_role("button", name="Check later")
    expect(later).to_be_enabled()
    expect(send_button).to_be_disabled()
    composer.fill(next_draft)
    later.click()

    expect(page.locator("#chat-delivery")).to_be_hidden()
    expect(send_button).to_be_enabled()
    expect(composer).to_have_value(next_draft)
    panel = page.locator("#chat-deferred")
    expect(panel).to_be_visible()
    expect(panel.get_by_text(original, exact=True)).to_be_visible()
    expect(panel.get_by_text("The request was received. Its outcome and usage are not confirmed yet.")).to_be_visible()
    assert len(sent) == 1
    assert requests[:2] == [("status", "GET"), ("defer", "POST")]

    page.reload()
    expect(composer).to_have_value(next_draft)
    expect(panel).to_be_visible()
    saved["state"] = "completed"
    panel.locator("summary").click()
    expect(panel.get_by_text("Delivery was processed. Check the project history for progress.")).to_be_visible()
    expect(send_button).to_be_enabled()
    assert len(sent) == 1
    assert all(method == "GET" for kind, method in requests if kind != "defer")

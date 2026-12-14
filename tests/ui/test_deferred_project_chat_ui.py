"""Deferring an accepted request unlocks composition without a second model call."""
import pytest
from playwright.sync_api import expect

from test_desktop import browser, desktop, isolated_database


@pytest.mark.parametrize("lose_defer_ack,slow_send", [(False, False), (True, False), (False, True)])
def test_defer_can_be_reopened_and_checked_without_model_replay(desktop, lose_defer_ack, slow_send):
    app = desktop()
    page = app.page
    root = "/api/projects/1/chat"
    original = "The original request"
    next_draft = "My next draft, do not overwrite"
    sent, requests = [], []
    saved = {}
    deferred = False
    awaiting_send = []

    def send(route):
        sent.append(route.request.post_data_json)
        if slow_send:
            awaiting_send.append(route)
        else:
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
    if slow_send:
        page.clock.install()
        with page.expect_request("**" + root):
            send_button.click()
        page.clock.fast_forward(15_001)
        expect(page.locator("#chat-delivery-status")).to_have_text(
            "The server has not responded yet. Check delivery before retrying."
        )
    else:
        send_button.click()
        expect(page.locator("#chat-delivery-status")).to_have_text(
            "Delivery was not confirmed. Check the message status first."
        )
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

    if slow_send:
        with page.expect_response("**" + root) as old:
            awaiting_send.pop().fulfill(json={"receipt_state": "completed", "status": "running"})
        assert old.value.finished() is None
        expect(composer).to_have_value(next_draft)
        expect(send_button).to_be_enabled()
        expect(panel).to_be_visible()

    page.reload()
    expect(composer).to_have_value(next_draft)
    expect(panel).to_be_visible()
    saved["state"] = "completed"
    panel.locator("summary").click()
    expect(panel.get_by_text("Delivery was processed. Check the project history for progress.")).to_be_visible()
    expect(send_button).to_be_enabled()
    assert len(sent) == 1
    assert all(method == "GET" for kind, method in requests if kind != "defer")


def test_slow_deferred_list_does_not_replace_a_fresh_snapshot(desktop):
    app = desktop()
    page = app.page
    path = "projects/1/chat/deferred"
    app.chat_drafts[1] = {
        "version": 1, "text": "Still my draft", "delivery": None, "has_deferred": True,
    }
    app.start()
    panel = page.locator("#chat-deferred")
    expect(panel).to_be_visible()
    page.clock.install()
    app.hold.add(path)
    with page.expect_request(f"**/api/{path}"):
        panel.locator("summary").click()
    refresh = page.locator("#chat-deferred-refresh")
    expect(refresh).to_be_disabled()
    page.clock.fast_forward(15_001)
    expect(refresh).to_be_enabled()
    expect(page.locator("#chat-deferred-message")).to_be_visible()
    rid = "38a0b0ed-6fd5-49e1-9ae3-e0dbe9687f00"
    item = {
        "request_id": rid, "question": "Stored request", "filename": None,
        "state": "completed", "created_at": "2026-01-03T00:00:00Z",
    }
    app.immediate[path] = {"items": [item], "next_before_id": None}
    refresh.click()
    status = panel.get_by_text("Delivery was processed. Check the project history for progress.")
    expect(status).to_be_visible()
    with page.expect_response(f"**/api/{path}") as stale:
        app.release(path, {"items": [{**item, "state": "pending"}], "next_before_id": None})
    assert stale.value.finished() is None
    expect(status).to_be_visible()
    expect(page.locator("#message-input")).to_have_value("Still my draft")
    assert app.requests["projects/1/chat"] == 0


def test_slow_defer_and_reconciliation_unblock_status_checks_without_replaying(desktop):
    app = desktop()
    page = app.page
    path = "/api/projects/1/chat"
    original = "Already received by the project"
    new_text = "My newer unsent draft"
    sent, action, drafts, reads = [], [], [], []

    def send(route):
        sent.append(route.request.post_data_json)
        route.fulfill(json={"receipt_state": "pending"})

    def receipt(route):
        assert route.request.method == "GET"
        reads.append(route.request.url)
        route.fulfill(json={"receipt_state": "pending", "deferred": True})

    def defer(route):
        assert route.request.method == "POST"
        action.append(route)
        old = app.chat_drafts[1]
        assert old["text"] == new_text
        assert old["delivery"]["request_id"] == sent[0]["request_id"]
        assert route.request.post_data_json == {"version": old["version"]}
        app.chat_drafts[1] = {"version": old["version"] + 1, "text": new_text, "delivery": None, "has_deferred": True}

    def draft_probe(route):
        if route.request.method == "GET" and action and not drafts:
            drafts.append(route)
        else:
            route.fallback()

    page.route("**" + path, send)
    page.route("**" + path + "/receipts/*", receipt)
    page.route("**" + path + "/receipts/*/defer", defer)
    page.route("**" + path + "/draft", draft_probe)
    page.route("**" + path + "/deferred", lambda route: route.fulfill(json={"items": [{
        "request_id": sent[0]["request_id"], "question": original, "filename": None,
        "state": "pending", "created_at": "2026-01-03T00:00:00Z",
    }], "next_before_id": None}))

    app.start()
    page.clock.install()
    composer = page.locator("#message-input")
    composer.fill(original)
    send_button = page.locator("#send-button")
    send_button.click()
    later = page.get_by_role("button", name="Check later")
    expect(later).to_be_enabled()
    composer.fill(new_text)
    with page.expect_request("**" + path + "/receipts/*/defer"):
        later.click()
    expect(later).to_be_disabled()
    with page.expect_request(lambda request: request.method == "GET" and request.url.endswith(path + "/draft")):
        page.clock.fast_forward(15_001)
    page.clock.fast_forward(15_001)
    expect(page.locator("#chat-delivery-status")).to_have_text(
        "The server has not confirmed that the request was set aside yet. Check its status."
    )
    expect(send_button).to_be_disabled()
    verify = page.get_by_role("button", name="Check delivery")
    expect(verify).to_be_enabled()
    verify.click()
    expect(page.locator("#chat-deferred").get_by_text(original, exact=True)).to_be_visible()
    expect(composer).to_have_value(new_text)
    expect(send_button).to_be_enabled()
    composer.fill("An even newer draft")
    with page.expect_response("**" + path + "/receipts/*/defer") as late:
        action[0].fulfill(json={"deferred": True, "draft": {"version": 1, "text": original, "delivery": None}})
    assert late.value.finished() is None
    with page.expect_response("**" + path + "/draft") as late_draft:
        drafts[0].fulfill(json={"version": 2, "text": original, "delivery": None})
    assert late_draft.value.finished() is None
    expect(composer).to_have_value("An even newer draft")
    expect(page.locator("#chat-delivery")).to_be_hidden()
    assert len(action) == len(sent) == 1
    assert len(reads) == 2

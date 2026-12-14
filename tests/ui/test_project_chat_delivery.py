"""A missing HTTP response must not silently replay a project chat message."""
from playwright.sync_api import expect

from test_desktop import browser, desktop, isolated_database


def test_disconnected_chat_keeps_draft_and_checks_receipt_without_reposting(desktop):
    app = desktop()
    page = app.page
    sent = []
    checks = []

    def lost_response(route):
        sent.append(route.request.post_data_json)
        route.abort("internetdisconnected")

    def get_receipt(route):
        checks.append(route.request.url)
        route.fulfill(json={"receipt_state": "completed", "responses": []})

    page.route("**/api/projects/1/chat", lost_response)
    page.route("**/api/projects/1/chat/receipts/*", get_receipt)
    app.start()
    composer = page.locator("#message-input")
    send = page.locator("#send-button")
    composer.fill("Do not lose this draft")
    send.click()
    status = page.locator("#chat-delivery-status")
    expect(status).to_have_text("Delivery was not confirmed. Check the message status first.")
    expect(composer).to_have_value("Do not lose this draft")
    expect(send).to_be_disabled()
    page.evaluate("window.dispatchEvent(new Event('online'))")
    assert len(sent) == 1
    expect(status).not_to_be_visible()
    expect(composer).to_have_value("")
    assert checks == [page.url + f'api/projects/1/chat/receipts/{sent[0]["request_id"]}']
    assert len(sent) == 1


def test_explicit_retry_reuses_original_id_and_retains_new_draft(desktop):
    app = desktop()
    page = app.page
    sent = []

    def chat(route):
        sent.append(route.request.post_data_json)
        if len(sent) == 1:
            route.abort("internetdisconnected")
        else:
            route.fulfill(json={"receipt_state": "completed", "responses": []})

    page.route("**/api/projects/1/chat", chat)
    page.route("**/api/projects/1/chat/receipts/*", lambda route: route.fulfill(json={"receipt_state": "not_found"}))
    app.start()
    composer = page.locator("#message-input")
    composer.fill("Original prompt")
    page.locator("#send-button").click()
    page.evaluate("window.dispatchEvent(new Event('online'))")
    expect(page.get_by_role("button", name="Retry delivery")).to_be_enabled()
    assert len(sent) == 1
    composer.fill("New unsent draft")
    page.get_by_role("button", name="Retry delivery").click()
    expect(page.locator("#chat-delivery")).not_to_be_visible()
    expect(composer).to_have_value("New unsent draft")
    assert len(sent) == 2 and sent[0] == sent[1]

"""A missing HTTP response must not silently replay a project chat message."""
import pytest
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


def test_saved_draft_and_original_request_id_survive_reload(desktop):
    app = desktop()
    page = app.page
    sent = []

    def lost_response(route):
        message = route.request.post_data_json
        saved = app.chat_drafts[1]["delivery"]
        assert saved["request_id"] == message["request_id"]
        assert saved["question"] == message["question"]
        sent.append(message)
        if len(sent) == 1:
            route.abort("internetdisconnected")
        else:
            route.fulfill(json={"receipt_state": "completed", "responses": []})

    page.route("**/api/projects/1/chat", lost_response)
    page.route("**/api/projects/1/chat/receipts/*",
               lambda route: route.fulfill(json={"receipt_state": "not_found"}))
    app.start()
    original = "Text saved before sending"
    composer = page.locator("#message-input")
    composer.fill(original)
    expect(page.locator("#chat-draft-state")).to_have_text("Draft saved.")
    page.reload()
    expect(composer).to_have_value(original)
    with page.expect_event("requestfailed", predicate=lambda req: req.url.endswith("/api/projects/1/chat")):
        page.locator("#send-button").click()
    expect(page.locator("#chat-delivery-status")).to_have_text("Delivery was not confirmed. Check the message status first.")
    assert len(sent) == 1
    page.reload()
    expect(composer).to_have_value(original)
    retry = page.get_by_role("button", name="Retry delivery")
    expect(retry).to_be_enabled()
    assert len(sent) == 1
    composer.fill("A new unsent draft")
    retry.click()
    expect(page.locator("#chat-delivery")).not_to_be_visible()
    expect(composer).to_have_value("A new unsent draft")
    expect(page.locator("#chat-draft-state")).to_have_text("Draft saved.")
    assert len(sent) == 2 and sent[0] == sent[1]
    page.reload()
    expect(composer).to_have_value("A new unsent draft")
    assert len(sent) == 2


def test_failed_draft_save_never_starts_a_paid_text_request(desktop):
    app = desktop()
    page = app.page
    posted = []

    def draft(route):
        if route.request.method == "PUT":
            route.abort("internetdisconnected")
        else:
            route.fulfill(json={"version": 0, "text": "", "delivery": None})

    def chat(route):
        posted.append(route.request.post_data_json)
        route.fulfill(json={"receipt_state": "completed", "responses": []})

    page.route("**/api/projects/1/chat/draft", draft)
    page.route("**/api/projects/1/chat", chat)
    app.start()
    composer = page.locator("#message-input")
    composer.fill("Do not charge if this cannot be saved")
    page.locator("#send-button").click()
    expect(page.locator("#chat-draft-state")).to_have_text("The draft could not be saved. The text is still in this window.")
    expect(composer).to_have_value("Do not charge if this cannot be saved")
    assert posted == []


def test_reload_checks_already_accepted_request_without_restarting_it(desktop):
    app = desktop()
    page = app.page
    sent = []
    checked = []

    def lost_response(route):
        sent.append(route.request.post_data_json)
        route.abort("internetdisconnected")

    def get_existing(route):
        checked.append(route.request.url)
        route.fulfill(json={"receipt_state": "completed", "responses": []})

    page.route("**/api/projects/1/chat", lost_response)
    page.route("**/api/projects/1/chat/receipts/*", get_existing)
    app.start()
    composer = page.locator("#message-input")
    composer.fill("Server accepted this request already")
    with page.expect_event("requestfailed", predicate=lambda req: req.url.endswith("/api/projects/1/chat")):
        page.locator("#send-button").click()
    expect(page.locator("#chat-delivery-status")).to_have_text("Delivery was not confirmed. Check the message status first.")
    assert len(sent) == 1
    with page.expect_response("**/api/projects/1/chat/receipts/*"):
        page.reload()
    expect(composer).to_have_value("")
    expect(page.locator("#chat-delivery")).not_to_be_visible()
    assert checked == [page.url + f'api/projects/1/chat/receipts/{sent[0]["request_id"]}']
    assert len(sent) == 1


def hold_chat_and_expire(app, path):
    page = app.page
    page.clock.install()
    app.hold.add(path)
    with page.expect_request(f"**/api/{path}"):
        page.locator("#send-button").click()
    expect(page.get_by_role("button", name="Check delivery")).to_be_disabled()
    page.clock.fast_forward(15_001)
    expect(page.get_by_role("button", name="Check delivery")).to_be_enabled()
    expect(page.locator("#chat-delivery-status")).to_have_text(
        "The server has not responded yet. Check delivery before retrying."
    )
    return app.chat_drafts[1]["delivery"]["request_id"]


@pytest.mark.parametrize("attachment", [False, True])
def test_slow_chat_can_be_checked_and_late_reply_does_not_replace_project_or_draft(desktop, attachment):
    app = desktop()
    page = app.page
    app.start()
    composer = page.locator("#message-input")
    composer.fill("The original message")
    if attachment:
        page.locator("#chat-file").set_input_files({
            "name": "sample.png", "mimeType": "image/png", "buffer": b"\x89PNG\r\n\x1a\nexample",
        })
    path = "projects/1/" + ("media" if attachment else "chat")
    receipt_id = hold_chat_and_expire(app, path)
    assert app.requests[path] == 1
    composer.fill("New unsent draft in the first project")

    receipt = f"projects/1/chat/receipts/{receipt_id}"
    app.immediate[receipt] = {"receipt_state": "pending"}
    page.get_by_role("button", name="Check delivery").click()
    expect(page.get_by_role("button", name="Check later")).to_be_enabled()
    expect(page.locator("#send-button")).to_be_disabled()

    app.select("B")
    composer.fill("Unrelated second project draft")
    with page.expect_response(f"**/api/{path}") as reply:
        app.release(path, {"receipt_state": "completed", "status": "running", "responses": []})
    assert reply.value.finished() is None
    expect(composer).to_have_value("Unrelated second project draft")
    expect(page.locator("#send-button")).to_be_enabled()
    app.immediate[receipt] = {"receipt_state": "pending"}
    app.select("A")
    expect(composer).to_have_value("New unsent draft in the first project")
    expect(page.get_by_role("button", name="Check later")).to_be_enabled()
    # An obsolete response must not complete the first receipt either.
    assert page.evaluate("teamComposer.receipt.id") == receipt_id
    app.immediate[receipt] = {"receipt_state": "completed", "responses": []}
    page.get_by_role("button", name="Check delivery").click()
    expect(page.locator("#chat-delivery")).to_be_hidden()
    expect(composer).to_have_value("New unsent draft in the first project")
    assert app.requests[path] == 1


def test_slow_delivery_check_can_be_repeated_without_treating_stale_not_found_as_retry(desktop):
    app = desktop()
    page = app.page
    app.start()
    page.locator("#message-input").fill("Wait for a reliable receipt")
    path = "projects/1/chat"
    rid = hold_chat_and_expire(app, path)
    receipt = f"{path}/receipts/{rid}"
    app.hold.add(receipt)
    check = page.get_by_role("button", name="Check delivery")
    with page.expect_request(f"**/api/{receipt}") as found:
        check.click()
    assert found.value.method == "GET"
    expect(check).to_be_disabled()
    page.clock.fast_forward(15_001)
    expect(check).to_be_enabled()
    expect(page.get_by_role("button", name="Retry delivery")).to_be_hidden()
    app.immediate[receipt] = {"receipt_state": "uncertain"}
    check.click()
    expect(page.get_by_role("button", name="Check later")).to_be_enabled()
    with page.expect_response(f"**/api/{receipt}") as status:
        app.release(receipt, {"receipt_state": "not_found"})
    assert status.value.finished() is None
    expect(page.get_by_role("button", name="Check later")).to_be_enabled()
    expect(page.get_by_role("button", name="Retry delivery")).to_be_hidden()
    assert app.requests[path] == 1
    assert app.requests[receipt] == 2


def test_late_unauthorized_after_foreground_wait_cannot_start_a_refresh_or_replay(desktop):
    app = desktop()
    page = app.page
    app.start()
    page.locator("#message-input").fill("Keep this request tied to the original session")
    path = "projects/1/chat"
    rid = hold_chat_and_expire(app, path)
    with page.expect_response(f"**/api/{path}") as reply:
        app.release(path, {"detail": "Old access token"}, status=401)
    assert reply.value.finished() is None
    # Observe the awaited HTTP body being consumed before testing the inactive branch.
    page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => resolve()))")
    assert app.requests["auth/refresh"] == 0
    assert app.requests[path] == 1
    assert page.evaluate("teamComposer.receipt.id") == rid
    expect(page.get_by_role("button", name="Check delivery")).to_be_enabled()


def test_slow_chat_cannot_write_after_user_signs_out(desktop):
    app = desktop()
    page = app.page
    app.start()
    original = "A draft from the signed-in account"
    page.locator("#message-input").fill(original)
    path = "projects/1/chat"
    rid = hold_chat_and_expire(app, path)
    page.locator("#logout-button").click()
    page.locator("#logout-confirm").click()
    expect(page.locator("#auth-screen")).to_be_visible()
    with page.expect_response(f"**/api/{path}") as reply:
        app.release(path, {"receipt_state": "completed", "status": "running"})
    assert reply.value.finished() is None
    expect(page.locator("#auth-screen")).to_be_visible()
    assert app.chat_drafts[1]["delivery"]["request_id"] == rid
    assert app.chat_drafts[1]["text"] == original
    assert app.requests[path] == 1


def test_slow_save_keeps_serialized_draft_but_never_dispatches_after_wait_expired(desktop):
    app = desktop()
    page = app.page
    app.start()
    page.clock.install()
    composer = page.locator("#message-input")
    composer.fill("Original message awaiting draft storage")
    draft_path = "projects/1/chat/draft"
    chat_path = "projects/1/chat"
    held = []

    def store_draft(route):
        if route.request.method != "PUT" or held:
            route.fallback()
            return
        payload = route.request.post_data_json
        if not payload.get("delivery"):
            route.fallback()
            return
        held.append(route)

    page.route(f"**/api/{draft_path}", store_draft)
    with page.expect_request(lambda req: req.url.endswith(draft_path) and req.method == "PUT"):
        page.locator("#send-button").click()
    expect(page.get_by_role("button", name="Check delivery")).to_be_disabled()
    page.clock.fast_forward(15_001)
    expect(page.locator("#chat-delivery-status")).to_have_text(
        "The draft save took too long to confirm. Loomis did not start this send."
    )
    expect(page.get_by_role("button", name="Check delivery")).to_be_enabled()
    assert app.requests[chat_path] == 0
    composer.fill("Newer text kept while the old save is outstanding")
    payload = held[0].request.post_data_json
    rid = payload["delivery"]["request_id"]
    app.chat_drafts[1] = {**payload, "version": payload["version"] + 1}
    with page.expect_response(f"**/api/{draft_path}") as ack:
        held[0].fulfill(json=app.chat_drafts[1])
    assert ack.value.finished() is None
    expect(page.locator("#chat-draft-state")).to_have_text("Draft saved.")
    assert app.chat_drafts[1]["version"] == payload["version"] + 2
    assert app.chat_drafts[1]["text"] == "Newer text kept while the old save is outstanding"
    assert app.requests[chat_path] == 0

    app.immediate[f"{chat_path}/receipts/{rid}"] = {"receipt_state": "not_found"}
    page.get_by_role("button", name="Check delivery").click()
    retry = page.get_by_role("button", name="Retry delivery")
    expect(retry).to_be_enabled()
    assert app.requests[chat_path] == 0
    app.immediate[chat_path] = {"receipt_state": "completed", "responses": []}
    with page.expect_request(f"**/api/{chat_path}") as outgoing:
        retry.click()
    assert outgoing.value.post_data_json == {"request_id": rid, "question": payload["delivery"]["question"]}
    expect(composer).to_have_value("Newer text kept while the old save is outstanding")
    expect(page.locator("#chat-delivery")).to_be_hidden()
    assert app.requests[chat_path] == 1


def test_close_saves_latest_project_draft_before_debounce_without_posting(desktop):
    app = desktop()
    page = app.page
    app.start()
    expect(page.locator("#message-input")).to_be_editable()
    page.evaluate("""async () => {
        window.closedAfterSave = false;
        window.pywebview = {api:{close_window: () => {
            window.closedAfterSave = teamComposer.draftSaved === JSON.stringify(teamDraftPayload(teamComposer));
        }}};
        const field = document.querySelector("#message-input");
        field.value = "Last changes";
        field.dispatchEvent(new Event("input"));
        await window.closeLoomisAfterDrafts();
    }""")
    assert page.evaluate("window.closedAfterSave")
    assert app.chat_drafts[1]["text"] == "Last changes"
    assert not app.chat_drafts[1]["delivery"]


def test_close_does_not_discard_project_text_after_failed_save(desktop):
    app = desktop()
    page = app.page
    app.start()
    expect(page.locator("#message-input")).to_be_editable()
    page.route("**/api/projects/1/chat/draft", lambda route: route.abort("internetdisconnected"))
    page.locator("#message-input").fill("Keep the draft")
    page.evaluate("""() => {
        window.closedDespiteFailure = false;
        window.pywebview = {api:{close_window: () => { window.closedDespiteFailure = true; }}};
        void window.closeLoomisAfterDrafts();
    }""")
    expect(page.locator("#action-confirm-message")).to_contain_text("Some drafts could not be saved")
    page.locator('#action-confirm [value="cancel"]').click()
    expect(page.locator("#message-input")).to_have_value("Keep the draft")
    assert not page.evaluate("window.closedDespiteFailure")

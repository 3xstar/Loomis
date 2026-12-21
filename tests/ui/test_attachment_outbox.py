"""Packaged desktop origin recovers staged bytes but does not replay a model request."""
from email import policy
from hashlib import sha256
from email.parser import BytesParser
import json

import pytest
from playwright.sync_api import expect

from test_desktop import ORIGIN, browser, desktop, isolated_database


def multipart(request):
    headers = ("Content-Type: " + request.headers["content-type"] + "\r\n\r\n").encode()
    message = BytesParser(policy=policy.default).parsebytes(headers + request.post_data_buffer)
    return {entry.get_param("name", header="content-disposition"): entry.get_payload(decode=True)
            for entry in message.iter_parts()}


@pytest.mark.parametrize("stage_failure", [False, True])
def test_native_outbox_saves_bytes_first_and_requires_explicit_retry(desktop, stage_failure):
    app = desktop()
    app.local_attachment_outbox = True
    page = app.page
    page.add_init_script("window.pywebview = {api: {load_session: async () => null}}")
    path = "/api/projects/1"
    contents = b"\x89PNG\r\n\x1a\nexample"
    events = []
    stage = {}

    def stage_file(route):
        assert route.request.method == "PUT"
        events.append("stage")
        if stage_failure:
            route.abort("internetdisconnected")
            return
        data = multipart(route.request)
        assert data["file"] == contents
        payload = json.loads(data["draft"])
        stage.update({"payload": payload, "file": contents})
        app.chat_drafts[1] = {**payload, "version": payload["version"] + 1}
        route.fulfill(json=app.chat_drafts[1])

    def read_file(route):
        events.append("read-file")
        request_id = stage["payload"]["delivery"]["request_id"]
        assert route.request.url.endswith("/attachment/" + request_id)
        route.fulfill(body=stage["file"], content_type="application/octet-stream")

    def get_receipt(route):
        events.append("receipt")
        route.fulfill(json={"receipt_state": "not_found"})

    def upload(route):
        events.append("dispatch")
        assert "stage" in events
        data = multipart(route.request)
        assert data["file"] == contents
        assert data["request_id"].decode() == stage["payload"]["delivery"]["request_id"]
        if events.count("dispatch") == 1:
            route.abort("internetdisconnected")
        else:
            route.fulfill(status=201, json={"receipt_state": "completed", "responses": []})

    page.route("**" + path + "/chat/draft/attachment", stage_file)
    page.route("**" + path + "/chat/draft/attachment/*", read_file)
    page.route("**" + path + "/chat/receipts/*", get_receipt)
    page.route("**" + path + "/media", upload)
    page.goto(ORIGIN + "/?desktop=1")
    expect(page.locator("#chat-attach")).to_be_enabled()
    page.locator("#chat-file").set_input_files({"name": "sample.png", "mimeType": "image/png", "buffer": contents})
    page.locator("#message-input").fill("Keep this caption")
    page.locator("#send-button").click()
    if stage_failure:
        expect(page.locator("#chat-draft-state")).to_have_text("The file could not be saved. No model request was sent.")
        expect(page.locator("#message-input")).to_have_value("Keep this caption")
        assert events == ["stage"]
        return

    expect(page.locator("#chat-delivery-status")).to_have_text("Delivery was not confirmed. Check the message status first.")
    assert events == ["stage", "dispatch"]
    page.reload()
    retry = page.get_by_role("button", name="Retry delivery")
    expect(retry).to_be_enabled()
    expect(page.locator("#chat-delivery-status")).to_have_text(
        "The file was recovered on this PC. You can retry with the same request ID.",
    )
    assert events == ["stage", "dispatch", "receipt", "read-file"]
    assert page.locator("#chat-attachment .attachment-chip").count() == 0
    retry.click()
    expect(page.locator("#chat-delivery")).to_be_hidden()
    expect(page.locator("#message-input")).to_have_value("")
    assert events == ["stage", "dispatch", "receipt", "read-file", "dispatch"]


def test_slow_staged_file_falls_back_to_reselection_without_late_replay(desktop):
    app = desktop()
    app.local_attachment_outbox = True
    page = app.page
    page.add_init_script("window.pywebview = {api: {load_session: async () => null}}")
    rid = "38a0b0ed-6fd5-49e1-9ae3-e0dbe9687f00"
    contents = b"\x89PNG\r\n\x1a\nexample"
    app.chat_drafts[1] = {
        "version": 1, "text": "My caption", "delivery": {
            "request_id": rid, "question": "My caption", "clear_on_complete": True,
            "attachment": {"name": "sample.png", "size": len(contents), "sha256": sha256(contents).hexdigest()},
        },
    }
    receipt = f"projects/1/chat/receipts/{rid}"
    stash = f"projects/1/chat/draft/attachment/{rid}"
    app.immediate[receipt] = {"receipt_state": "not_found"}
    app.hold.add(stash)
    page.clock.install()
    with page.expect_request(f"**/api/{stash}") as fetched:
        page.goto(ORIGIN + "/?desktop=1")
    assert fetched.value.method == "GET"
    expect(page.locator("#chat-delivery-check")).to_be_disabled()
    page.clock.fast_forward(15_001)
    reselect = page.get_by_role("button", name="Select the same file")
    expect(reselect).to_be_enabled()
    with page.expect_response(f"**/api/{stash}") as response:
        app.pending.pop(stash).fulfill(body=contents, content_type="application/octet-stream")
    assert response.value.finished() is None
    expect(reselect).to_be_enabled()
    expect(page.locator("#message-input")).to_have_value("My caption")
    assert app.requests["projects/1/media"] == 0


def test_slow_attachment_staging_can_recover_after_reload_without_automatic_upload(desktop):
    app = desktop()
    app.local_attachment_outbox = True
    page = app.page
    page.add_init_script("window.pywebview = {api: {load_session: async () => null}}")
    path = "/api/projects/1"
    contents = b"\x89PNG\r\n\x1a\nlate-stage"
    staging, uploads = [], []

    def store_file(route):
        assert route.request.method == "PUT"
        staging.append(route)

    def upload(route):
        uploads.append(multipart(route.request))
        route.fulfill(status=201, json={"receipt_state": "completed", "responses": []})

    page.route("**" + path + "/chat/draft/attachment", store_file)
    page.route("**" + path + "/media", upload)
    page.goto(ORIGIN + "/?desktop=1")
    expect(page.locator("#chat-attach")).to_be_enabled()
    page.clock.install()
    page.locator("#chat-file").set_input_files({"name": "sample.png", "mimeType": "image/png", "buffer": contents})
    page.locator("#message-input").fill("Local attachment draft")
    with page.expect_request("**" + path + "/chat/draft/attachment"):
        page.locator("#send-button").click()
    expect(page.locator("#chat-delivery-check")).to_be_disabled()
    page.clock.fast_forward(15_001)
    expect(page.locator("#chat-delivery-status")).to_have_text(
        "The draft save took too long to confirm. Loomis did not start this send."
    )
    assert uploads == []
    data = multipart(staging[0].request)
    assert data["file"] == contents
    payload = json.loads(data["draft"])
    rid = payload["delivery"]["request_id"]
    app.chat_drafts[1] = {**payload, "version": payload["version"] + 1}
    with page.expect_response("**" + path + "/chat/draft/attachment") as late:
        staging[0].fulfill(json=app.chat_drafts[1])
    assert late.value.finished() is None
    expect(page.locator("#chat-draft-state")).to_have_text("Draft saved.")
    assert uploads == []

    app.immediate[f"projects/1/chat/receipts/{rid}"] = {"receipt_state": "not_found"}
    page.route("**" + path + "/chat/draft/attachment/" + rid,
               lambda route: route.fulfill(body=contents, content_type="application/octet-stream"))
    page.reload()
    retry = page.get_by_role("button", name="Retry delivery")
    expect(retry).to_be_enabled()
    expect(page.locator("#chat-delivery-status")).to_have_text(
        "The file was recovered on this PC. You can retry with the same request ID."
    )
    assert uploads == []
    retry.click()
    expect(page.locator("#chat-delivery")).to_be_hidden()
    assert len(staging) == len(uploads) == 1
    assert uploads[0]["request_id"].decode() == rid
    assert uploads[0]["file"] == contents


@pytest.mark.parametrize("earlier_upload_accepted", [False, True])
def test_unconfirmed_skip_survives_reload_without_offering_to_send_file(desktop, earlier_upload_accepted):
    app = desktop()
    page = app.page
    rid = "38a0b0ed-6fd5-49e1-9ae3-e0dbe9687f00"
    app.chat_drafts[1] = {
        "version": 1, "text": "Original caption", "delivery": {
            "request_id": rid, "question": "Original caption", "clear_on_complete": True,
            "attachment": {"name": "sample.png", "size": 20, "sha256": "a" * 64},
        },
    }
    receipt = f"/api/projects/1/chat/receipts/{rid}"
    outcomes = {"receipt_state": "not_found"}
    sent, checked = [], []

    def get_receipt(route):
        checked.append(route.request.method)
        route.fulfill(json=outcomes)

    def skip(route):
        assert route.request.method == "POST"
        assert route.request.url.endswith(receipt + "/skip")
        assert app.chat_drafts[1]["delivery"]["skip_requested"] is True
        sent.append(route)
        if len(sent) > 1:
            outcomes.update({"receipt_state": "completed", "skipped": True})
            route.fulfill(json=outcomes)

    page.route("**" + receipt, get_receipt)
    page.route("**" + receipt + "/skip", skip)
    app.start()
    page.clock.install()
    with page.expect_request("**" + receipt + "/skip"):
        page.get_by_role("button", name="Skip this file").click()
    expect(page.locator("#chat-delivery-skip")).to_be_disabled()
    page.clock.fast_forward(15_001)
    status = page.locator("#chat-delivery-status")
    expect(status).to_have_text("Skipping is not confirmed yet. Loomis will not resend this file.")
    expect(page.get_by_role("button", name="Retry skip")).to_be_enabled()
    assert len(sent) == 1

    composer = page.locator("#message-input")
    composer.fill("Newer unsent text")
    expect(page.locator("#chat-draft-state")).to_have_text("Draft saved.")
    page.reload()
    retry = page.get_by_role("button", name="Retry skip")
    expect(retry).to_be_enabled()
    expect(page.get_by_role("button", name="Retry delivery")).to_have_count(0)
    expect(page.get_by_role("button", name="Select the same file")).to_have_count(0)
    assert len(sent) == 1

    if earlier_upload_accepted:
        outcomes.update({"receipt_state": "completed"})
        page.get_by_role("button", name="Check skip status").click()
        expect(page.locator("#chat-delivery")).to_be_hidden()
        assert len(sent) == 1
    else:
        retry.click()
        expect(page.locator("#chat-delivery")).to_be_hidden()
        assert len(sent) == 2

    expect(composer).to_have_value("Newer unsent text")
    assert app.requests["projects/1/media"] == 0
    assert len(checked) >= 3 and set(checked) == {"GET"}


def test_unsent_attachment_restored_on_reload_without_dispatch(desktop):
    app = desktop()
    page = app.page
    page.add_init_script("window.pywebview = {api: {load_session: async () => null}}")
    path = "/api/projects/1/chat/draft"
    contents = b"\x89PNG\r\n\x1a\nexample"
    held = {}

    def read(route):
        assert route.request.method == "GET"
        route.fulfill(json={"version": 0, "text": "", "delivery": None,
                            "local_attachment_outbox": True, "composer_files": list(held.values())})

    def media(route):
        method = route.request.method
        rid = route.request.url.rsplit("/", 1)[-1]
        if method == "PUT":
            assert multipart(route.request)["file"] == contents
            held[rid] = {"id": rid, "name": "sample.png", "size": len(contents), "sha256": sha256(contents).hexdigest()}
            route.fulfill(json=held[rid])
        elif method == "GET":
            assert rid in held
            route.fulfill(body=contents, content_type="application/octet-stream")
        else:
            assert method == "DELETE"
            held.pop(rid)
            route.fulfill(status=204)
    page.route("**" + path, read)
    page.route("**" + path + "/files/*", media)
    page.goto(ORIGIN + "/?desktop=1")
    expect(page.locator("#chat-attach")).to_be_enabled()
    with page.expect_response(lambda r: "/draft/files/" in r.url and r.request.method == "PUT"):
        page.locator("#chat-file").set_input_files({"name":"sample.png", "mimeType":"image/png", "buffer":contents})
    page.reload()
    chip = page.locator("#chat-attachment .attachment-chip")
    expect(chip).to_contain_text("sample.png")
    chip.locator("button").click()
    expect(chip).to_have_count(0)
    assert not held

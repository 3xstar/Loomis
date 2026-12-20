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
    editor = page.locator("#message-input")
    editor.fill("Keep player controls unchanged")
    page.locator("#mode-clarify").click()
    editor.fill("Question while running")
    path = "projects/1/chat/clarify"
    app.immediate[path] = {"receipt_state": "completed", "responses": []}
    with page.expect_request("**/api/" + path):
        editor.press("Enter")
    expect(editor).to_have_value("")
    page.locator("#mode-edit").click()
    expect(editor).to_have_value("Keep player controls unchanged")
    assert not sent
    page.locator("#send-button").click()
    expect(page.locator("#guidance-feedback")).to_have_text("Delivery was not confirmed. Check the message status first.")
    expect(editor).to_have_value("Keep player controls unchanged")
    page.evaluate("window.dispatchEvent(new Event('online'))")
    assert len(sent) == 1
    page.locator("#send-button").click()
    expect(page.locator("#guidance-history")).to_contain_text("Saved, waiting for the next request")
    expect(editor).to_have_value("")
    assert len(sent) == 2 and sent[0] == sent[1]
    assert app.requests["projects/1/chat"] == 0
    items[0]["state"] = "delivered"
    app.sockets[1][-1].send('{"type":"guidance_changed"}')
    expect(page.locator("#guidance-history")).to_contain_text("Included in a request")

def test_project_questions_and_edits_have_separate_drafts(desktop):
    for lang in ("ru", "en"):
        app = desktop(language=lang, width=820, height=620, scale=130)
        page = app.page
        app.start()
        field = page.locator("#message-input")
        expect(page.locator("#message-form textarea")).to_have_count(1)
        expect(page.locator("#live-guidance")).to_be_hidden()
        field.fill("edit draft")
        page.locator("#mode-clarify").click()
        expect(field).to_have_value("")
        field.fill("what has changed?")
        page.locator("#mode-edit").click()
        expect(field).to_have_value("edit draft")
        page.locator("#mode-clarify").click()
        expect(field).to_have_value("what has changed?")
        left, right = [page.locator("#"+key).bounding_box() for key in ("mode-clarify","chat-auto-commit")]
        assert left["x"]+left["width"] < right["x"] and abs(left["y"]-right["y"]) < 8
        send = page.locator("#send-button")
        expect(send).to_be_in_viewport(ratio=1)
        assert send.bounding_box()["width"] >= 32 and not send.inner_text()
        path = "projects/1/chat/clarify"
        app.hold.add(path)
        with page.expect_request("**/api/"+path) as req:
            field.press("Enter")
        assert req.value.post_data_json["question"]=="what has changed?"
        assert app.chat_drafts[1]["delivery"]["clarification"] is True
        page.locator("#mode-edit").click()
        app.release(path, {"receipt_state":"completed","responses":[]})
        expect(field).to_be_enabled()
        expect(field).to_have_value("edit draft")
        assert app.requests["projects/1/chat"] == 0


def test_question_receipt_stays_a_question_after_reload(desktop):
    app = desktop()
    page = app.page
    request_id = str(uuid4())
    app.chat_drafts[1] = {"version":1, "text":"unrelated edit", "delivery":{
        "question":"status?", "request_id":request_id, "clarification":True, "clear_on_complete":False}}
    app.immediate["projects/1/chat/receipts/"+request_id]={"receipt_state":"not_found"}
    app.start()
    editor = page.locator("#message-input")
    expect(editor).to_have_value("status?")
    retry = page.locator("#chat-delivery-check")
    expect(retry).to_be_enabled()
    path = "projects/1/chat/clarify"
    app.immediate[path]={"receipt_state":"completed","responses":[]}
    with page.expect_request("**/api/"+path) as req:
        retry.click()
    assert req.value.post_data_json == {"question":"status?", "request_id":request_id}
    expect(editor).to_have_value("")
    page.locator("#mode-edit").click()
    expect(editor).to_have_value("unrelated edit")
    assert app.requests["projects/1/chat"] == 0


def test_completion_controls_never_overlay_project_chat(desktop):
    app = desktop(width=820, height=620, scale=130)
    app.start()
    page = app.page
    scene = page.locator("#completion-scene")
    for phase in ("completion-closed", "completion-out"):
        scene.evaluate("(el, phase) => el.classList.add(phase)", phase)
        for show in (True, False, True, False):
            page.locator("#project-page").evaluate(
                "(el, show) => el.classList.toggle('is-completed', show)", show)
            for selector in (".completion-status", "#completion-return"):
                expect(scene.locator(selector)).to_have_css("visibility", "visible" if show else "hidden")
        scene.evaluate("(el, phase) => el.classList.remove(phase)", phase)

"""Check the actual desktop scripts with local providers and no installers."""
from datetime import datetime, timezone
from playwright.sync_api import expect

from test_desktop import ORIGIN, PROJECTS, browser, desktop, isolated_database
from test_gamedev_desktop import standalone, calls, start_creation
from test_gamedev_plan import start_plan_discussion


def test_guided_start_can_finish_replay_and_dismiss(desktop):
    app = desktop(language="ru", width=820, height=620, motion="no-preference")
    page = app.page
    app.immediate["auth/me"] = {"id": 1, "username": "New", "language": "ru",
                                "created_at": datetime.now(timezone.utc).isoformat()}
    app.immediate["projects"] = []
    page.goto(ORIGIN)
    guide = page.locator("#starter-guide")
    expect(guide).to_be_visible()
    for _ in range(5):
        guide.locator("[data-next]").click(timeout=3000)
    expect(guide.locator("[data-next]")).to_have_text("Всё понятно")
    guide.locator("[data-next]").click()
    expect(guide).to_be_hidden()
    assert page.evaluate("localStorage.getItem('loomis-project:1:guide')") == "done"
    page.locator("#guide-open").click(timeout=3000)
    expect(guide.locator("h2")).to_have_text("Добавьте модель")
    page.keyboard.press("Escape")
    expect(guide).to_be_hidden()


def test_install_failure_decline_retry_and_resume_once(desktop, monkeypatch):
    app = desktop(language="ru")
    page = app.page
    monkeypatch.setitem(PROJECTS[0], "status", "paused")
    check = {"component_pause": "same-pause", "ready": False,
             "tools": [{"tool": "npm", "installed": False, "ready": False, "status": "Не найден"}]}
    actions = []
    page.route(ORIGIN + "/api/projects/1/check-environment", lambda route: route.fulfill(json=check))

    def action(route):
        actions.append(route.request.post_data_json)
        route.fulfill(json={"status": "running"})

    page.route(ORIGIN + "/api/projects/1/actions", action)
    app.start()
    dialog = page.locator("#component-dialog")
    expect(dialog).to_be_visible()
    dialog.locator("[data-dismiss]").click()
    notice = page.locator("#component-notice")
    expect(notice).to_be_visible()
    expect(page.locator("#resume-notice button")).to_be_disabled()
    page.evaluate("""() => {
        window.installCalls = [];
        window.pywebview = {api:{install_components: async tools => {
          installCalls.push(tools); return {ok:false, code:'failed'};
        }}};
    }""")
    notice.locator("button").first.click()
    dialog.locator("[data-install]").click()
    expect(dialog).to_be_hidden()
    expect(page.locator("#environment-preflight [data-recheck]")).to_be_enabled()
    assert page.evaluate("installCalls") == [["node"]]
    assert not actions
    check.update(ready=True, tools=[])
    notice.locator("button").last.click()
    expect(notice).to_be_hidden()
    expect(page.locator("#project-stage-tag")).to_have_text("В работе")
    assert actions == [{"action": "resume", "component_pause": "same-pause"}]


def test_game_component_pause_does_not_approve_or_generate(standalone):
    page = standalone(godot=r"C:\\Godot.exe")
    view = start_plan_discussion(page)
    page.evaluate("""() => {
        const api = pywebview.api;
        window.toolsMissing = ["cmake"];
        for (const key of ["game_dev_plan_start", "game_dev_plan_approve", "game_dev_plan_get"]) {
          const old = api[key];
          api[key] = async (...args) => ({...await old(...args), missing_components: toolsMissing});
        }
    }""")
    view.locator("#local-games-plan-start").click()
    dialog = page.locator("#component-dialog")
    expect(dialog).to_be_visible()
    page.keyboard.press("Escape")
    notice = view.locator("#local-games-components")
    expect(notice).to_be_visible()
    assert not calls(page, "approve-plan")
    view.locator("#local-games-plan-approve").click()
    view.locator("#local-games-develop").click()
    expect(view.locator("#local-games-build")).to_be_disabled()
    page.evaluate("toolsMissing = []")
    notice.locator("button").last.click()
    expect(notice).to_be_hidden()
    expect(view.locator("#local-games-build")).to_be_enabled()
    assert not calls(page, "generate")


def test_unity_help_remains_available_after_cancel(standalone):
    page = standalone(windows=True, environment_ready=False)
    create = start_creation(page, "unity")
    dialog = page.locator("#component-dialog")
    for _ in range(2):
        create.locator("#local-games-get-editor").click(timeout=3000)
        expect(dialog).to_be_visible()
        expect(dialog.locator("a")).to_have_attribute("href", "https://unity.com/download")
        expect(dialog.locator("input")).to_have_count(0)
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
    assert not calls(page, "create")


def test_interrupted_publication_needs_review_then_manual_resume(desktop, monkeypatch):
    app = desktop(language="ru", width=900, height=690, scale=125, motion="no-preference")
    page = app.page
    monkeypatch.setitem(PROJECTS[0], "status", "paused")
    state = {"publication": "f" * 32, "ready": False, "uncertain": True}
    reviewed, actions = [], []

    def review(route):
        reviewed.append(route.request.post_data_json)
        state.pop("publication")
        state["ready"] = True
        route.fulfill(json={"ok": True})

    def action(route):
        actions.append(route.request.post_data_json)
        route.fulfill(json={"status": "running"})

    page.route(ORIGIN + "/api/projects/1/check-environment", lambda route: route.fulfill(json=state))
    page.route(ORIGIN + "/api/projects/1/publication-reviewed", review)
    page.route(ORIGIN + "/api/projects/1/actions", action)
    app.start()
    notice = page.locator("#pause-details")
    expect(notice).to_contain_text("Запись файлов прервалась")
    assert notice.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    resume = page.locator("#resume-notice button")
    expect(resume).to_be_disabled()
    confirm = page.locator("#action-confirm")
    notice.locator("button").last.click(timeout=4000)
    confirm.locator("[value=cancel]").click(timeout=4000)
    assert not reviewed and not actions
    notice.locator("button").last.click(timeout=4000)
    confirm.locator("[value=confirm]").click(timeout=4000)
    expect(notice).to_contain_text("Результат операции неизвестен")
    assert reviewed == [{"receipt": "f" * 32}]
    expect(resume).to_be_enabled()
    resume.click()
    confirm.locator("[value=cancel]").click(timeout=4000)
    assert not actions
    resume.click()
    confirm.locator("[value=confirm]").click(timeout=4000)
    expect(notice).to_be_hidden()
    assert actions == [{"action": "resume"}]


def test_hub_replays_same_request_then_requires_consent(desktop):
    app = desktop(language="ru")
    page = app.page
    requests = []

    def chat(route):
        if route.request.method == "GET":
            return route.fulfill(json=[])
        requests.append(route.request.post_data_json)
        if len(requests) == 1:
            return route.fulfill(status=502, json={"detail": "Ответ потерян"})
        if len(requests) == 2:
            return route.fulfill(status=409, headers={"X-Loomis-Field": "hub_request"},
                                 json={"detail": "Проверьте расход"})
        route.fulfill(json={"id": 1})

    page.route(ORIGIN + "/api/hub/models/7/chat", chat)
    app.start()
    page.evaluate("openHubChat({id: 7, name: 'Demo'})")
    field = page.locator("#hub-chat-input")
    send = page.locator("#hub-chat-send")
    field.fill("Hello")
    for message in ("Ответ потерян", "Проверьте расход"):
        send.click(timeout=4000)
        expect(page.locator("#hub-chat-status")).to_have_text(message)
    assert requests[0]["request_id"] == requests[1]["request_id"]
    confirm = page.locator("#action-confirm")
    send.click()
    confirm.locator("[value=cancel]").click(timeout=4000)
    assert len(requests) == 2
    expect(field).to_have_value("Hello")
    send.click()
    confirm.locator("[value=confirm]").click(timeout=4000)
    expect(field).to_have_value("")
    assert len(requests) == 3 and requests[-1]["request_id"] != requests[0]["request_id"]


def test_game_plan_check_recovers_on_development_tab(standalone):
    page = standalone(godot=r"C:\Godot.exe")
    view = start_plan_discussion(page)
    page.evaluate("""() => {
        const api = pywebview.api;
        const start = api.game_dev_plan_start;
        const approve = api.game_dev_plan_approve;
        const get = api.game_dev_plan_get;
        api.game_dev_plan_start = async (...a) => ({...await start(...a), missing_components:["cmake"]});
        api.game_dev_plan_approve = async (...a) => ({...await approve(...a), missing_components:["cmake"]});
        api.game_dev_plan_get = async (...a) => {
          api.game_dev_plan_get = get;
          throw Error("temporary");
        };
    }""")
    view.locator("#local-games-plan-start").click()
    expect(page.locator("#component-dialog")).to_be_visible()
    page.keyboard.press("Escape")
    view.locator("#local-games-plan-approve").click()
    view.locator("#local-games-develop").click()
    notice = view.locator("#local-games-components")
    notice.locator("button").last.click()
    expect(notice).to_contain_text("Could not check")
    expect(view.locator("#local-games-build")).to_be_disabled()
    notice.locator("button").last.click()
    expect(notice).to_be_hidden()
    expect(view.locator("#local-games-build")).to_be_enabled()
    assert not calls(page, "generate")


def test_tour_animates_pauses_and_rewinds_without_running_actions(desktop):
    app = desktop(language="ru", motion="no-preference")
    page = app.page
    app.start()
    page.locator("#brand-home").click()
    writes = []
    page.on("request", lambda r: writes.append(r.url) if r.method != "GET" else None)
    page.locator("#guide-open").click()
    guide = page.locator("#starter-guide")
    screen = guide.locator(".tour-screen")
    page.wait_for_function("document.querySelector('.tour-screen').currentTime > 0.6")
    guide.locator("[data-pause]").click()
    expect(guide.locator("[data-pause]")).to_have_attribute("aria-label", "Воспроизвести")
    paused = screen.evaluate("v => v.currentTime")
    page.wait_for_timeout(150)
    assert screen.evaluate("v => v.paused && v.currentTime") == paused
    seek = guide.locator("[data-seek]")
    seek.fill("5")
    page.wait_for_function("document.querySelector('.tour-screen').currentTime >= 4.9")
    guide.locator("[data-replay]").click()
    page.wait_for_function("""() => {const v = document.querySelector('.tour-screen');
        return !v.paused && v.currentTime > .05 && v.currentTime < 2}""")
    width = screen.bounding_box()["width"]
    guide.locator("[data-expand]").click()
    expect(guide.locator("h2")).to_be_hidden()
    page.wait_for_function("width => document.querySelector('.tour-screen').clientWidth > width + 30", arg=width)
    page.keyboard.press("Escape")
    expect(guide.locator("h2")).to_be_visible()
    guide.locator(".guide-track button").nth(4).click()
    expect(screen).to_have_attribute("src", "/static/tour/ru-5.webm")
    guide.locator("[data-prev]").click()
    expect(screen).to_have_attribute("src", "/static/tour/ru-4.webm")
    page.keyboard.press("Escape")
    expect(guide).to_be_hidden()
    expect(screen).to_have_count(0)
    assert not writes


def test_six_tour_scenes_respect_reduced_motion(desktop):
    app = desktop(language="en", width=820, height=620, scale=125)
    page = app.page
    app.start()
    page.locator("#brand-home").click()
    page.locator("#guide-open").click()
    guide = page.locator("#starter-guide")
    icons, titles = set(), set()
    for step in range(1, 7):
        expect(guide.locator("[data-pause]")).to_have_attribute("aria-label", "Play")
        video = guide.locator("video.tour-screen")
        expect(video).to_have_attribute("src", f"/static/tour/en-{step}.webm")
        expect(video).to_have_attribute("poster", f"/static/tour/en-{step}.webp")
        page.wait_for_function("document.querySelector('.tour-screen').readyState >= 1", timeout=5000)
        assert video.evaluate("""v => v.paused && v.currentTime === 0 && v.videoWidth === 1440 &&
            v.videoHeight === 900 && v.duration > 7 && v.getBoundingClientRect().width > 660""")
        assert guide.evaluate("""g => g.scrollHeight <= g.clientHeight + 1 && g.scrollWidth <= g.clientWidth + 1 &&
            Math.abs(g.querySelector('.tour-screen').clientWidth - g.clientWidth) <= 1""")
        icons.add(guide.locator(".guide-art path").get_attribute("d"))
        titles.add(guide.locator("h2").inner_text())
        assert not guide.evaluate(r"el => /[а-яё]/i.test(el.innerText)")
        expect(guide.locator("[data-next]")).to_be_in_viewport()
        guide.locator("[data-next]").click()
    assert len(icons) == len(titles) == 6
    expect(guide).to_be_hidden()


def test_tour_media_error_can_be_retried_or_skipped(desktop):
    app = desktop(language="ru", width=1080, height=720, motion="no-preference")
    page = app.page
    app.start()
    page.locator("#brand-home").click()
    page.route("**/tour/ru-1.webm", lambda r: r.abort(), times=1)
    page.locator("#guide-open").click()
    guide = page.locator("#starter-guide")
    expect(guide.locator(".tour-error")).to_be_visible()
    assert guide.evaluate("g => g.scrollHeight <= g.clientHeight + 1")
    guide.locator("[data-replay]").click()
    page.wait_for_function("document.querySelector('.tour-screen').currentTime > .1", timeout=5000)
    expect(guide.locator(".tour-error")).to_be_hidden()
    page.route("**/tour/ru-2.webm", lambda r: r.abort())
    guide.locator("[data-next]").click()
    expect(guide.locator(".tour-error")).to_be_visible()
    assert guide.evaluate("g => g.scrollHeight <= g.clientHeight + 1")
    guide.locator("[data-next]").click()
    expect(guide.locator(".tour-screen")).to_have_attribute("src", "/static/tour/ru-3.webm")
    expect(guide.locator(".tour-error")).to_be_hidden()


def test_home_shortcuts_use_their_own_project_and_fit_small_window(desktop, monkeypatch):
    monkeypatch.setitem(PROJECTS[1], "status", "paused")
    app = desktop(language="ru", width=820, height=620, scale=125)
    page = app.page
    app.start()
    page.locator("#brand-home").click()
    page.evaluate("""() => {
        window.folders = [];
        window.pywebview = {api:{project_open_local_folder: async id => {folders.push(id);return {ok:true}}}};
        document.querySelector('#lighter-toggle').dispatchEvent(new CustomEvent('lighterrestore',{detail:true}));
    }""")
    expect(page.locator("#home-folder")).to_have_attribute("title", "Project B")
    expect(page.locator("#home-switch")).to_contain_text("Project A")
    for w, h in [(820, 620), (1280, 780), (1600, 900)]:
        page.set_viewport_size({"width": w, "height": h})
        assert page.evaluate("""() => {
            const box = s => document.querySelector(s).getBoundingClientRect();
            return box('#guide-open').bottom <= box('#welcome-title').top &&
                box('#home-shortcuts').bottom <= box('.lighter-dock').top;
        }""")
    page.locator("#home-folder").click()
    assert page.evaluate("window.folders") == [2]
    page.locator("#home-switch").click()
    expect(page.locator("#home-page")).to_be_hidden()
    expect(page.get_by_role("button", name="Project A", exact=True)).to_have_attribute("aria-current", "true")


def test_tour_switches_direct_and_home_routes_and_keeps_game_choice(desktop):
    for language in ("ru", "en"):
        app = desktop(language=language, width=820, height=620, scale=125)
        page = app.page
        app.start()
        page.locator("#brand-home").click()
        guide = page.locator("#starter-guide")
        writes = []
        page.on("request", lambda r: writes.append(r.url) if r.method != "GET" else None)
        page.locator("#guide-open").click()

        def clip(key):
            video = guide.locator("video")
            expect(video).to_have_count(1)
            prefix = f"/static/tour/{language}-{key}"
            expect(video).to_have_attribute("src", prefix + ".webm")
            expect(video).to_have_attribute("poster", prefix + ".webp")
            page.wait_for_function("document.querySelector('.tour-screen').readyState >= 1", timeout=7000)
            assert video.evaluate("v => !v.error && v.paused && v.videoWidth === 1440 && v.duration > 7")
            assert guide.evaluate("g => g.scrollHeight <= g.clientHeight + 1 && g.scrollWidth <= g.clientWidth + 1")
            if language == "en":
                assert not guide.evaluate(r"g => /[а-яё]/i.test(g.innerText)")

        def choose(value):
            option = guide.locator(f'.tour-options [value="{value}"]')
            option.click()
            expect(option).to_have_attribute("aria-pressed", "true")

        next_step = guide.locator("[data-next]")
        clip("1")
        choose("home")
        clip("1-home")
        next_step.click()
        clip("2")
        choose("home")
        clip("2-home")
        choose("game")
        clip("2-game-home")
        choose("direct")
        clip("2-game")
        next_step.click()
        clip("3-game")
        expect(guide.locator("[data-route]")).to_be_hidden()
        choose("project")
        clip("3")
        choose("game")
        guide.locator("[data-prev]").click()
        clip("2-game")
        next_step.click()
        next_step.click()
        clip("4")
        expect(guide.locator(".tour-options")).to_be_hidden()
        next_step.click()
        clip("5-game")
        expect(guide.locator("[data-route]")).to_be_hidden()
        choose("project")
        clip("5")
        choose("game")
        next_step.click()
        clip("6-game")
        expect(guide.locator("[data-route]")).to_be_hidden()
        choose("project")
        clip("6")
        choose("home")
        clip("6-home")
        choose("game")
        clip("6-game")
        expect(guide.locator("[data-route]")).to_be_hidden()
        choose("project")
        clip("6-home")
        page.keyboard.press("Escape")
        expect(guide.locator("video")).to_have_count(0)
        page.locator("#guide-open").click()
        clip("1")
        assert not writes


def test_model_tools_checked_only_after_confirmation(desktop):
    for language in ("ru", "en"):
        app = desktop(language=language, width=820, height=580, scale=130)
        page = app.page
        saved = []

        def models(route):
            if route.request.method == "GET":
                return route.fulfill(json=saved)
            preset = route.request.post_data_json
            saved.append({**preset, "id": 7, "total_tokens_used": 0})
            route.fulfill(json=saved[-1])

        page.route(ORIGIN + "/api/hub/models", models)
        checks = []

        def check(route):
            checks.append(route.request.method)
            saved[0]["config_json"]["tool_check"] = "native"
            route.fulfill(json=saved[0])

        page.route(ORIGIN + "/api/hub/models/7/check-tools", check)
        app.start()
        page.locator("#hub-button").click()
        page.locator("#hub-add").click()
        form = page.locator("#hub-form")
        tools = form.locator("#hub-tools")
        help_button = form.locator("#hub-tools-field .setting-help")
        tip = form.locator("#hub-tools-help")
        expect(tools).to_contain_text("Проверим" if language == "ru" else "Checked when")
        expect(form.locator("[name=supports_tools]")).to_have_count(0)
        expect(help_button).to_have_attribute("aria-describedby", "hub-tools-help")
        help_button.hover()
        expect(tip).to_have_css("opacity", "1")
        expect(tip).to_contain_text("не открывает файлы" if language == "ru" else "never opens files")
        expect(tip).to_be_in_viewport(ratio=1)
        page.mouse.move(0, 0)
        form.locator("[name=model]").focus()
        page.keyboard.press("Tab")
        expect(help_button).to_be_focused()
        page.locator("#hub-modal").evaluate("modal => modal.scrollTop = modal.scrollHeight")
        expect(tip).to_have_css("opacity", "1")
        expect(tip).to_be_in_viewport(ratio=1)
        page.keyboard.press("Enter")
        assert not saved and not checks
        form.locator("#hub-role").select_option("image_gen")
        expect(help_button).to_be_hidden()
        expect(tools).to_be_hidden()
        form.locator("#hub-role").select_option("conversational")
        expect(tools).to_be_visible()
        for name, value in [("name", "Demo"), ("model", "test"), ("base_url", "https://example.invalid"), ("api_key", "demo")]:
            form.locator(f"[name={name}]").fill(value)
        form.locator("[type=submit]").click()
        button = page.locator(".check-tools")
        button.click()
        expect(page.locator("#action-confirm-message")).to_contain_text("токены" if language == "ru" else "tokens")
        page.keyboard.press("Escape")
        assert not checks and len(saved) == 1 and "supports_tools" not in saved[0]["config_json"]
        button.click()
        page.locator("#action-confirm [value=confirm]").click()
        expected = "напрямую" if language == "ru" else "directly"
        expect(page.locator(".tool-status")).to_contain_text(expected)
        assert checks == ["POST"]
        page.locator(".hub-model-actions button").nth(1).click()
        expect(tools).to_contain_text(expected)
        form.locator("[name=model]").fill("other")
        expect(tools).not_to_contain_text(expected)


def test_auto_commit_hint_does_not_change_git_setting(desktop, monkeypatch):
    monkeypatch.setitem(PROJECTS[0], "revision", 2)
    for language in ("ru", "en"):
        app = desktop(language=language, width=820, height=620, scale=125)
        page = app.page
        app.start()
        toggle = page.locator("#chat-auto-commit")
        help_button = page.locator(".commit-setting .setting-help")
        help_text = page.locator("#chat-auto-commit-help")
        writes = []
        page.on("request", lambda r: writes.append(r.url) if r.method == "PATCH" else None)
        expect(help_button).to_have_attribute("aria-describedby", "chat-auto-commit-help")
        expect(help_text).to_have_css("opacity", "0")
        help_button.hover()
        expect(help_text).to_have_css("opacity", "1")
        expect(help_text).to_contain_text("вручную" if language == "ru" else "yourself")
        expect(help_text).to_be_in_viewport(ratio=1)
        page.mouse.move(0, 0)
        toggle.focus()
        page.keyboard.press("Tab")
        expect(help_button).to_be_focused()
        expect(help_text).to_have_css("opacity", "1")
        page.keyboard.press("Enter")
        expect(toggle).to_have_attribute("aria-pressed", "true")
        assert not writes
        page.route(ORIGIN + "/api/projects/1", lambda r: r.fulfill(json={"auto_commit": False, "revision": 3})
                   if r.request.method == "PATCH" else r.fallback())
        with page.expect_request(lambda r: r.method == "PATCH") as patch:
            toggle.click()
        assert patch.value.post_data_json == {"auto_commit": False}
        expect(toggle).to_have_attribute("aria-pressed", "false")
        assert len(writes) == 1


def test_tour_reopen_before_previous_close_event(desktop):
    app = desktop(language="ru", motion="reduce")
    app.start()
    page = app.page
    page.locator("#brand-home").click()
    page.locator("#guide-open").click()
    guide = page.locator("#starter-guide")
    guide.locator("[data-expand]").click()
    # HTMLDialogElement queues 'close'. The next opening may precede delivery.
    state = guide.evaluate("""async g => {
        const previous = g.querySelector('video');
        const closed = new Promise(resolve => g.addEventListener('close', resolve, {once:true}));
        g.querySelector('[data-close]').click();
        document.querySelector('#guide-open').click();
        await closed;
        return [g.open, g.querySelectorAll('video').length, previous.hasAttribute('src')];
    }""")
    assert state == [True, 1, False]
    expect(guide.locator("h2")).to_be_visible()
    guide.locator("[data-pause]").click()
    page.wait_for_function("document.querySelector('.tour-screen').currentTime > .1", timeout=5000)
    page.keyboard.press("Escape")
    expect(guide.locator("video")).to_have_count(0)


def test_tour_rapid_switch_ignores_stale_media_events(desktop):
    app = desktop(language="en", motion="no-preference")
    app.start()
    page = app.page
    page.locator("#brand-home").click()
    page.locator("#guide-open").click()
    guide = page.locator("#starter-guide")
    assert guide.evaluate("""g => {
        const videos = [];
        for (let i=0; i<24; i++) {
            videos.push(g.querySelector('video'));
            g.querySelectorAll('.guide-track button')[(i+1)%6].click();
        }
        for (const v of videos) v.dispatchEvent(new Event('error'));
        return videos.every(v => !v.isConnected && !v.hasAttribute('src'));
    }""")
    expect(guide.locator("video")).to_have_count(1)
    expect(guide.locator("video")).to_have_attribute("src", "/static/tour/en-1.webm")
    page.wait_for_function("document.querySelector('.tour-screen').currentTime > .1", timeout=5000)
    expect(guide.locator(".tour-error")).to_be_hidden()
    page.keyboard.press("Escape")
    expect(guide.locator("video")).to_have_count(0)


def test_tour_keyboard_playback_and_focus(desktop):
    app = desktop(width=820, height=580, scale=130, language="ru", motion="reduce")
    page = app.page
    page.add_init_script("localStorage.setItem('loomis-theme', 'light')")
    app.start()
    page.locator("#brand-home").click()
    opener = page.locator("#guide-open")
    opener.click()
    guide = page.locator("#starter-guide")
    play = guide.locator("[data-pause]")
    video = guide.locator("video")
    expect(play).to_be_focused()
    page.keyboard.press("Space")
    page.wait_for_function("document.querySelector('.tour-screen').currentTime > .1", timeout=5000)
    page.keyboard.press("Space")
    assert video.evaluate("v => v.paused")
    expect(video).to_have_attribute("src", "/static/tour/ru-1.webm")
    guide.locator("[data-next]").press("Space")
    expect(video).to_have_attribute("src", "/static/tour/ru-2.webm")
    guide.locator('[value="game"]').press("Space")
    expect(video).to_have_attribute("src", "/static/tour/ru-2-game.webm")
    guide.locator("[data-prev]").press("Enter")
    expect(guide.locator("[data-next]")).to_be_focused()
    expect(guide.locator("[data-prev]")).to_be_disabled()
    page.keyboard.press("Escape")
    expect(opener).to_be_focused()


def test_tour_keyboard_seek_and_expanded_layout(desktop):
    app = desktop(width=1280, height=820, language="en", motion="reduce")
    page = app.page
    app.start()
    page.locator("#brand-home").click()
    page.locator("#guide-open").click()
    guide = page.locator("#starter-guide")
    seek = guide.locator("[data-seek]")
    video = guide.locator("video")
    expect(seek).to_be_enabled()
    seek.press("ArrowRight")
    assert abs(video.evaluate("v=>v.currentTime") - 1) < .02
    seek.press("Shift+ArrowRight")
    assert abs(video.evaluate("v=>v.currentTime") - 6) < .02
    seek.press("ArrowLeft")
    seek.press("Shift+ArrowLeft")
    seek.press("ArrowLeft")
    assert video.evaluate("v=>v.currentTime===0 && v.paused")
    seek.fill(str(video.evaluate("v => v.duration - .25")))
    seek.press("ArrowRight")
    assert video.evaluate("v=>v.duration===v.currentTime && v.paused")
    seek.press("Home")
    assert video.evaluate("v=>v.currentTime===0")
    page.keyboard.press("Space")
    page.wait_for_function("document.querySelector('.tour-screen').currentTime > .1", timeout=5000)
    page.keyboard.press("Space")
    expect(seek).to_be_focused()
    assert video.evaluate("v => v.paused")
    guide.locator("[data-expand]").press("Enter")
    assert guide.evaluate("g=>g.scrollHeight<=g.clientHeight+1")
    page.keyboard.press("Escape")
    expect(guide.locator("[data-expand]")).to_be_focused()
    expect(guide.locator("h2")).to_be_visible()

def test_hub_reopens_local_draft_without_sending(desktop):
    app = desktop(language="ru")
    page = app.page
    calls = []
    saved = {"version": 2, "text": "Черновик", "files": [{"name": "voice.webm", "size": 3, "id": None}],
             "request_id": None}
    path = ORIGIN + "/api/hub/models/7"

    def history(route):
        calls.append(route.request.method)
        route.fulfill(json=[], headers={"X-Loomis-Local-Draft": "1"})

    def draft(route):
        if route.request.method == "GET":
            return route.fulfill(json=saved)
        calls.append(route.request.method)
        route.fulfill(json={"version": 3})

    page.route(path + "/chat", history)
    page.route(path + "/draft", draft)
    page.route(path + "/draft/2/0", lambda route: route.fulfill(body=b"abc"))
    app.start()
    page.evaluate("openHubChat({id: 7, name: 'Demo'})")
    field = page.locator("#hub-chat-input")
    expect(field).to_have_value("Черновик")
    expect(page.locator("#hub-chat-files")).to_contain_text("voice.webm")
    field.fill("Обновлённый черновик")
    page.wait_for_function("() => hubChat.draftVersion === 3")
    assert calls == ["GET", "PUT"]

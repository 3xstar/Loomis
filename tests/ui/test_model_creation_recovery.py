"""Two real desktop creation paths with the packaged HTTPS model doubles."""

import json
from pathlib import Path
import secrets
import sys
import tempfile
from types import SimpleNamespace
import pytest
from playwright.sync_api import expect

from desktop import app, game_dev
from scripts.check_game_design_transport import _OWNER, _backend, _model_double, _seed
from test_desktop import browser  # noqa: F401


@pytest.fixture
def isolated_database():
    # The embedded child has its own disposable database and profile.
    pass


def test_bad_model_leaves_a_draft_then_connects_a_replacement_in_games_and_projects(browser, monkeypatch):
    with tempfile.TemporaryDirectory(prefix="loomis-qa-recovery-") as directory:
        root = Path(directory)
        profile = root / "profile"
        profile.mkdir()
        (profile / "Loomis").mkdir()
        secret = secrets.token_hex(32)
        checked = []
        with _model_double(profile, check_requests=checked) as (url, cert, calls, probes), _backend(
                [sys.executable, "-m", "backend.main"], root, profile, cert, secret, source=True) as backend:
            _seed(profile / "Loomis/loomis.db", url)
            token = backend.auth(_OWNER)["Authorization"].split()[-1]
            api = app.DesktopAPI(desktop_origin=backend.base)
            api._window = SimpleNamespace(get_current_url=lambda: backend.base + "/?desktop=1")
            monkeypatch.setattr(app, "GAME_DEV_ROOT", profile / "Loomis/game-dev")
            monkeypatch.setattr(app.DesktopAPI, "load_session", lambda _: {"access_token": token})
            # Only editor discovery is simulated; all game and project model APIs are real loopback.
            monkeypatch.setattr(game_dev.DesktopGameDev, "editor_environment",
                                lambda _workspace, _engine: {"ok": True, "found": True})
            methods = [name for name in dir(api) if name.startswith("game_dev_")]
            entered = []

            def call(_source, name, args):
                assert name in methods
                entered.append(name)
                return getattr(api, name)(*args)

            context = browser.new_context(reduced_motion="reduce")
            try:
                page = context.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.expose_binding("nativeFixture", call)
                page.add_init_script(f"""
                    localStorage.setItem('loomis-language','ru');
                    window.pywebview = {{api: {{
                      load_session: async () => ({json.dumps({"access_token": token})}),
                      load_preferences: async () => ({{}}),
                      save_preferences: async () => true,
                      {', '.join(f'{name}: (...args) => window.nativeFixture("{name}", args)' for name in methods)}
                    }}}};
                """)
                page.goto(backend.base + "/?desktop=1")
                expect(page.locator("#workspace-games")).to_be_visible(timeout=10000)
                page.locator("#starter-guide [data-close]").click(timeout=5000)
                expect(page.locator("#starter-guide")).to_be_hidden()
                page.locator("#workspace-games").click()
                page.locator("#game-library-create").click()
                game = page.locator("#local-games-dialog")
                game.locator('[data-engine=godot4]').click()
                game.locator("#local-games-name").fill("Recovery QA game")
                game.locator('[data-model-mode=hub]').click()
                models = page.locator("#project-model-dialog")
                models.get_by_text("QA No reply", exact=True).click()
                models.get_by_text("QA fixture", exact=True).click()
                models.locator("#project-picker-done").click()
                game.locator("#local-games-create-submit").click()

                connect = page.locator("#agent-modal")
                notice = connect.locator("#agent-creation-notice")
                expected_notice = ("Черновик создан, но модели не подключились. "
                                   "Выберите другие модели или проверьте настройки подключения.")
                expected_retry = ("Снова не удалось подключить выбранные модели. "
                                  "Выберите другие модели или проверьте настройки подключения.")

                def expect_recovery(message):
                    expect(connect).to_be_visible(timeout=12000)
                    expect(notice).to_have_text(message)
                    expect(connect).to_have_attribute("aria-describedby", "agent-creation-notice")
                    expect(connect.locator("#agent-presets-status")).to_be_hidden()
                    expect(page.locator("#toasts .toast")).to_have_count(0)
                    expect(page.locator("#local-games-status")).to_be_hidden()

                expect_recovery(expected_notice)
                expect(connect.locator('input[value="4"]')).to_be_checked()
                expect(connect.locator('input[value="1"]')).to_be_checked()
                expect(page.locator("#local-games-model")).to_have_value("")
                games = api.game_dev_catalog()["workspaces"]
                assert len(games) == 1 and api.game_dev_workspace(games[0]["game_id"])["workspace"]["model_ids"] == []
                assert entered.index("game_dev_create_workspace") < entered.index("game_dev_check_team")
                # The broken first selection must not bill or query the next
                # candidate before the user chooses the replacement.
                assert checked == [{"model": "qa-no-reply", "tools": None, "content": "Ответь одним словом: OK"}]
                connect.get_by_text("QA fixture", exact=True).click()
                connect.locator("#import-submit").click()
                expect_recovery(expected_retry)
                connect.get_by_text("QA No reply", exact=True).click()
                connect.get_by_text("QA fixture", exact=True).click()
                connect.locator("#import-submit").click()
                expect(connect).to_be_hidden()
                expect(page.locator("#local-games-model")).to_have_value("1")
                assert api.game_dev_workspace(games[0]["game_id"])["workspace"]["model_ids"] == [1]
                assert checked[-1] == {"model": "qa-fake", "tools": None, "content": "Ответь одним словом: OK"}

                page.locator("#workspace-projects").click()
                page.locator("#project-library-create").click()
                project = page.locator("#project-modal")
                project.locator("#project-name").fill("Recovery QA project")
                project.locator("#project-hub-tab").click()
                models.get_by_text("QA No reply", exact=True).click()
                models.locator("#project-picker-done").click()
                project.locator('#project-form button[type="submit"]').click()
                expect_recovery(expected_notice)
                expect(connect.locator('input[value="4"]')).to_be_checked()
                connect.locator("#import-submit").click()
                expect_recovery(expected_retry)
                projects = backend.json("/api/projects", user=_OWNER)
                id = next(item["id"] for item in projects if item["name"] == "Recovery QA project")
                assert backend.json(f"/api/projects/{id}/agents", user=_OWNER) == []
                connect.get_by_text("QA No reply", exact=True).click()
                connect.get_by_text("QA fixture", exact=True).click()
                connect.locator("#import-submit").click()
                expect(connect).to_be_hidden()
                agents = backend.json(f"/api/projects/{id}/agents", user=_OWNER)
                assert [agent["name"] for agent in agents] == ["QA fixture"]
                assert checked[-1]["tools"][0]["function"]["name"] == "loomis_check"
                assert agents[0]["settings"]["tool_check"] == "unconfirmed"
                expect(page.locator("#toasts")).to_contain_text("Проверьте статус в разделе «Модели»")
                assert [item["model"] for item in checked] == ["qa-no-reply", "qa-no-reply", "qa-fake"] * 2
                # Real project routes and HTTPS fixture. One provider rejects its
                # key. The other requested models must survive in the same draft.
                page.locator("#new-project-button").click()
                project.locator("#project-name").fill("Mixed QA project")
                project.locator("#project-hub-tab").click()
                for name in ("QA fixture", "QA No reply", "QA Playtest"):
                    models.get_by_text(name, exact=True).click()
                models.locator("#project-picker-done").click()
                project.locator("#project-create-submit").click()
                report = connect.locator("#agent-probe-report")
                expect(report).to_contain_text("QA No reply", timeout=12000)
                expect(report).to_contain_text("QA Playtest")
                expect(report).to_contain_text("QA fixture")
                expect(report).to_contain_text("Вызов инструментов не подтверждён")
                expect(page.locator("#toasts .toast")).to_have_count(0)
                expect(connect.locator("#agent-presets input:checked")).to_have_count(1)
                expect(connect.locator('input[value="4"]')).to_be_checked()
                report.get_by_role("button").click()
                expect(connect).to_be_hidden()
                projects = backend.json("/api/projects", user=_OWNER)
                id = next(item["id"] for item in projects if item["name"] == "Mixed QA project")
                agents = backend.json(f"/api/projects/{id}/agents", user=_OWNER)
                assert sorted(agent["name"] for agent in agents) == ["QA Playtest", "QA fixture"]
                assert sorted(item["model"] for item in checked[6:]) == ["qa-advisor-playtest", "qa-fake", "qa-no-reply"]
                assert calls == [] and probes == [] and not errors
            finally:
                context.close()

"""Embedded GameDev validates real text replies before attaching a game team."""
import asyncio
import os
from unittest.mock import AsyncMock

import httpx
import pytest

from backend.api import auth, gamedev
from backend.core import orchestrator as project_orchestration
from backend.database.db import async_session_factory
from backend.database.models import User, UserModelPreset
from backend.main import app
from worker.adapters.base import AgentResult, TokenUsage


def headers(owner):
    return {"Authorization": f"Bearer {auth._access_token(owner)}"}


def test_game_check_keeps_receipts_scoped_and_checks_only_eligible_owned_models(monkeypatch):
    monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")
    messages = {}

    def agent(provider, model, settings, *, max_tokens):
        assert provider == "openai"
        assert settings["base_url"] == "https://model.invalid"
        assert max_tokens == 256
        async def answer(chat, timeout, *, retry):
            assert not retry
            assert timeout == 120
            messages[model] = chat
            return AgentResult("success", "OK" if model == "good" else " ", usage=TokenUsage(6))
        return type("Agent", (), {"complete_chat": staticmethod(answer)})()

    monkeypatch.setattr(project_orchestration, "build_agent", agent)

    async def verify():
        async with async_session_factory() as session:
            session.add_all((User(id=20, central_account_id=111), User(id=21, central_account_id=222),
                             User(id=22)))
            await session.flush()
            session.add_all((
                UserModelPreset(id=1, owner_id=20, name="Good", adapter_type="openai",
                                config_json={"model":"good", "base_url":"https://model.invalid", "api_key":"secret"}),
                UserModelPreset(id=2, owner_id=20, name="Empty", adapter_type="openai",
                                config_json={"model":"empty", "base_url":"https://model.invalid"}),
                UserModelPreset(id=3, owner_id=21, name="Private", adapter_type="openai",
                                config_json={"model":"private", "base_url":"https://model.invalid"}),
            ))
            await session.commit()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            url = "/api/desktop/game-designs/models/check"
            assert (await client.post(url, headers=headers(22), json={"preset_ids":[1]})).status_code == 403
            forbidden = await client.post(url, headers=headers(20), json={"preset_ids":[1,3]})
            assert forbidden.json()["state"] == "unavailable"
            assert "Private" not in forbidden.text
            assert not messages
            failed = await client.post(url, headers=headers(20), json={"preset_ids":[1,2]})
            assert failed.json() == {"state":"failed", "models":[
                {"id":1, "name":"Good", "state":"ready"}, {"id":2, "name":"Empty", "state":"empty"}]}
            assert messages == {value: [{"role":"user", "content":"Ответь одним словом: OK"}] for value in ("good", "empty")}
            assert "secret" not in failed.text
        async with async_session_factory() as session:
            assert (await session.get(UserModelPreset, 1)).total_tokens_used == 6
            assert (await session.get(UserModelPreset, 2)).total_tokens_used == 6
            assert (await session.get(UserModelPreset, 3)).total_tokens_used == 0

    asyncio.run(verify())


@pytest.mark.parametrize("reply_state", ["ready", "credentials"])
def test_game_manual_model_is_saved_only_after_reply(monkeypatch, reply_state):
    monkeypatch.setenv("LOOMIS_DESKTOP_EMBEDDED", "1")
    probe = AsyncMock(return_value=(reply_state, 4))
    monkeypatch.setattr(gamedev, "check_game_model", probe)

    async def verify():
        async with async_session_factory() as session:
            session.add(User(id=20, central_account_id=111))
            await session.commit()
        url = "/api/desktop/game-designs/models/check"
        model = {"name":"Fixture", "provider":"api", "model":"fixture",
                 "base_url":"https://model.invalid/v1", "api_key":"secret"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            refused = await client.post(url, headers=headers(20),
                                        json={"manual":{**model,"base_url":"http://model.invalid"}})
            assert refused.status_code == 422
            probe.assert_not_awaited()
            result = await client.post(url, headers=headers(20), json={"manual":model})
            assert result.json()["state"] == reply_state
            assert "secret" not in result.text
            probe.assert_awaited_once()
            async with async_session_factory() as session:
                preset = await session.get(UserModelPreset, 1)
                if reply_state == "ready":
                    assert preset.name == "Fixture" and preset.total_tokens_used == 4
                else:
                    assert preset is None

    asyncio.run(verify())

@pytest.mark.skipif(os.getenv("LOOMIS_SLOW_PROBE") != "1", reason="Opt-in real time HTTPS game probes")
def test_game_team_real_deadlines_and_single_dispatch(tmp_path):
    import secrets
    import sqlite3
    import sys
    import time
    from contextlib import closing
    from scripts import check_game_design_transport as qa

    observed = []
    profile = tmp_path / "Loomis"
    profile.mkdir()
    secret = secrets.token_hex(32)

    def respond(handler, model):
        action = responses.get(model)
        if action == "drop":
            handler.close_connection = True
            return True
        if action == "limited":
            handler.send_error(429)
            return True
        if action:
            time.sleep(action)
            return action > 120
        return False

    with qa._model_double(tmp_path, check_requests=observed, check_behavior=respond) as (url, cert, _, _):
        with qa._backend([sys.executable, "-m", "backend.main"], tmp_path, tmp_path, cert, secret,
                         source=True) as backend:
            db = profile / "loomis.db"
            qa._seed(db, url)
            names = [row[2] for row in qa._QA_MODELS]
            totals = [0] * len(names)
            with httpx.Client(base_url=backend.base, headers=backend.auth(qa._OWNER),
                              timeout=155, trust_env=False) as client:
                for action, verdict in [(None, "ready"), (16, "ready"), ("all", "ready"),
                                        ("bad", "credentials"), ("limited", "limited"),
                                        ("drop", "unconfirmed"), (62, "ready"), (122, "timeout")]:
                    ids = [1, 4 if action == "bad" else 2, 3]
                    responses = dict.fromkeys(names, 18) if action == "all" else {names[1]: action}
                    observed.clear()
                    started = time.monotonic()
                    result = client.post(qa._ROUTE + "/models/check", json={"preset_ids": ids})
                    elapsed = time.monotonic() - started
                    rows = result.raise_for_status().json()["models"]
                    assert [row["id"] for row in rows] == ids
                    assert [row["state"] for row in rows] == ["ready", verdict, "ready"]
                    assert observed == [{"model": names[i-1], "tools": None, "content": "Ответь одним словом: OK"}
                                        for i in ids]
                    for row in rows:
                        if row["state"] == "ready":
                            totals[row["id"] - 1] += 4
                    with closing(sqlite3.connect(db)) as conn:
                        assert [r[0] for r in conn.execute(
                            "select total_tokens_used from user_model_presets order by id")] == totals
                    print(action, round(elapsed, 1), verdict, totals, flush=True)
                    if action == 122:
                        assert 119 <= elapsed < 135
                    elif action == 62:
                        assert elapsed >= 62
                    elif action == "all":
                        assert elapsed >= 54

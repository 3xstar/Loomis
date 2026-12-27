"""Only in-process completions. No key, workspace or external service is needed."""
import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from openai import APIStatusError
import pytest
from sqlalchemy import select, update

from backend.api import projects
from backend.core import orchestrator
from backend.database.db import async_session_factory
from backend.database.models import AgentConfig, Project, User, UserModelPreset
from worker.adapters.api_adapter import ApiAgent
from worker.adapters.provider_errors import ProviderHTTPError


def provider(monkeypatch, reply):
    requests = []

    async def complete(**args):
        requests.append(args)
        prompt = args["messages"][0]["content"]
        code = prompt.split("with code ")[1].split(".")[0]
        if callable(reply):
            return reply(args)
        if isinstance(reply, int) or (reply == "fallback" and "tools" in args):
            response = httpx.Response(reply if isinstance(reply, int) else 400,
                                      request=httpx.Request("POST", "https://example.invalid"))
            raise APIStatusError("tools unsupported", response=response, body={})
        text, calls = "OK", []
        if reply in ("native", "bad", "other", "multiple"):
            fn = SimpleNamespace(name="run_command" if reply == "other" else "loomis_check",
                                 arguments="{" if reply == "bad" else json.dumps({"code": code}))
            calls = [SimpleNamespace(function=fn)] * (2 if reply == "multiple" else 1)
            text = None
        elif reply in ("json", "fallback", "wrong"):
            text = json.dumps({"tool": "loomis_check", "arguments": {"code": "old" if reply == "wrong" else code}})
        elif reply == "empty":
            text = ""
        message = SimpleNamespace(content=text, tool_calls=calls)
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")], usage={"total_tokens": 9})

    @asynccontextmanager
    async def connection(self, timeout):
        yield complete

    monkeypatch.setattr(ApiAgent, "_completion", connection)
    return requests


@pytest.mark.parametrize("reply,expected", [
    ("native", "native"), ("json", "json"), ("fallback", "json"), ("text", "unconfirmed"),
    ("wrong", "unconfirmed"), ("bad", "unconfirmed"), ("other", "unconfirmed"), ("multiple", "unconfirmed"),
])
def test_probe_requires_exact_call_without_execution(monkeypatch, reply, expected):
    execute = AsyncMock(side_effect=AssertionError)
    monkeypatch.setattr("worker.adapters.api_adapter.execute_tool", execute)
    requests = provider(monkeypatch, reply)
    assert asyncio.run(ApiAgent("test", "https://example.invalid").check_tools()) == (expected, 9)
    assert len(requests) == (2 if reply == "fallback" else 1)
    assert [t["function"]["name"] for t in requests[0]["tools"]] == ["loomis_check"]
    if reply == "fallback":
        assert "tools" not in requests[1]
    execute.assert_not_called()


@pytest.mark.parametrize("response", [
    None, SimpleNamespace(choices=[]), SimpleNamespace(choices=[SimpleNamespace(message=None)]),
    SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=["malformed"]))]),
])
def test_invalid_response_is_reported_without_raw_data(monkeypatch, response):
    provider(monkeypatch, lambda args: response)
    with pytest.raises(ValueError, match="Провайдер вернул пустой ответ|Не удалось проверить инструменты"):
        asyncio.run(ApiAgent("test", "https://example.invalid").check_tools())


@pytest.mark.parametrize("adapter", ["gemini_api", "anthropic_api"])
def test_native_api_transport_without_usage(monkeypatch, adapter):
    async def post(client, url, *, headers, json):
        if adapter == "anthropic_api":
            assert json["tools"][0]["name"] == "loomis_check"
            prompt = json["messages"][0]["content"][0]["text"]
        else:
            assert json["tools"][0]["functionDeclarations"][0]["name"] == "loomis_check"
            prompt = json["contents"][0]["parts"][0]["text"]
        args = {"code": prompt.split("with code ")[1].split(".")[0]}
        if adapter == "anthropic_api":
            data = {"content": [{"type": "tool_use", "id": "test", "name": "loomis_check", "input": args}]}
        else:
            part = {"functionCall": {"name": "loomis_check", "args": args}}
            data = {"candidates": [{"content": {"parts": [part]}}]}
        return httpx.Response(200, json=data)

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    model = ApiAgent("test", "https://example.invalid", api_key="demo", provider=adapter)
    assert asyncio.run(model.check_tools()) == ("native", 0)


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
def test_probe_does_not_retry_provider_failures(monkeypatch, status):
    requests = provider(monkeypatch, status)
    with pytest.raises(ProviderHTTPError) as caught:
        asyncio.run(ApiAgent("test", "https://example.invalid").check_tools())
    if status == 401:
        assert "API-ключ" in str(caught.value) and "HTTP 401" in str(caught.value)
    assert len(requests) == 1


async def library(session):
    user = User(id=13)
    session.add(user)
    preset = await projects.create_preset(projects.PresetCreate(
        name="Model", adapter_type="api",
        config_json={"model": "test", "base_url": "https://example.invalid", "api_key": "demo",
                     "supports_tools": True, "tool_check": "native"},
    ), session, user)
    assert "tool_check" not in preset.config_json and "supports_tools" not in preset.config_json
    return user, preset


def test_saved_probe_is_scoped_accounted_and_invalidated(monkeypatch):
    requests = provider(monkeypatch, "json")

    async def run():
        async with async_session_factory() as session:
            user, preset = await library(session)
            with pytest.raises(projects.HTTPException) as exc:
                await projects.check_preset_tools(preset.id, session, User(id=99))
            assert exc.value.status_code == 404 and not requests
            result = await projects.check_preset_tools(preset.id, session, user)
            public = projects.PresetView.model_validate(result).model_dump()
            assert public["config_json"]["tool_check"] == "json"
            assert public["total_tokens_used"] == 9 and "api_key" not in public["config_json"]
            provider(monkeypatch, 429)
            with pytest.raises(projects.HTTPException):
                await projects.check_preset_tools(preset.id, session, user)
            assert preset.config_json["tool_check"] == "json"
            await projects.edit_preset(preset.id, projects.PresetPatch(name="Updated"), session, user)
            assert preset.config_json["tool_check"] == "json"
            await projects.edit_preset(preset.id, projects.PresetPatch(
                config_json={"api_key": "new", "tool_check": "native", "supports_tools": True}
            ), session, user)
            assert "tool_check" not in preset.config_json and "supports_tools" not in preset.config_json
    asyncio.run(run())


@pytest.mark.parametrize("changed", [False, True])
def test_project_import_checks_the_current_configuration(monkeypatch, changed):
    provider(monkeypatch, "native")
    monkeypatch.setattr(orchestrator.orchestrator, "publish_traffic", AsyncMock())
    monkeypatch.setattr(orchestrator.orchestrator, "plan_invalidated", AsyncMock())
    probe = projects.test_config

    async def run():
        async with async_session_factory() as session:
            user, preset = await library(session)
            row = Project(owner_id=user.id, name="Test")
            session.add(row)
            await session.commit()
            data = projects.HubImport(preset_ids=[preset.id])
            if changed:
                async def edited(project_id, agent):
                    tokens = await probe(project_id, agent)
                    async with async_session_factory() as other:
                        await other.execute(update(UserModelPreset).where(UserModelPreset.id == preset.id)
                                            .values(config_json={**preset.config_json, "model": "changed"}))
                        await other.commit()
                    return tokens

                monkeypatch.setattr(projects, "test_config", edited)
                with pytest.raises(projects.HTTPException) as exc:
                    await projects.import_presets(data, row, session)
                assert exc.value.status_code == 409 and not await session.scalar(select(AgentConfig))
                assert preset.config_json["model"] == "changed" and "tool_check" not in preset.config_json
            else:
                agent, = await projects.import_presets(data, row, session)
                assert agent.settings["tool_check"] == preset.config_json["tool_check"] == "native"
                assert agent.settings["supports_tools"] is True
            assert preset.total_tokens_used == 9
    asyncio.run(run())


@pytest.mark.parametrize("role,adapter", [("image_gen", "api"), ("conversational", "codex")])
def test_no_manual_probe_for_cli_or_images(monkeypatch, role, adapter):
    probe = AsyncMock(side_effect=AssertionError)
    monkeypatch.setattr(projects, "test_config", probe)

    async def run():
        async with async_session_factory() as session:
            user, preset = await library(session)
            preset.agent_role_type, preset.adapter_type = role, adapter
            await session.commit()
            with pytest.raises(projects.HTTPException) as exc:
                await projects.check_preset_tools(preset.id, session, user)
            assert exc.value.status_code == 422
            probe.assert_not_awaited()
    asyncio.run(run())


def test_text_answer_never_fills_a_required_slot(monkeypatch):
    provider(monkeypatch, "text")
    monkeypatch.setattr(orchestrator.orchestrator, "publish_traffic", AsyncMock())

    async def run():
        async with async_session_factory() as session:
            user, preset = await library(session)
            slot = dict(slot=1, category="universal", requires_tools=True, original_name="Dev")
            row = Project(owner_id=user.id, name="Test", status="paused", team_slots=[slot])
            session.add(row)
            await session.commit()
            with pytest.raises(projects.HTTPException) as exc:
                await projects.import_presets(projects.HubImport(preset_ids=[preset.id], slot=1), row, session)
            assert exc.value.status_code == 422
            assert row.team_slots == [slot] and not await session.scalar(select(AgentConfig))
            assert preset.config_json["tool_check"] == "unconfirmed" and preset.total_tokens_used == 9
            assert not (await projects.team_recovery(row, session)).slots[0].models
    asyncio.run(run())


def test_probe_limits_and_timeout_message(monkeypatch):
    agent = AgentConfig(name="Local", agent_role_type="conversational", provider="api", settings={})
    assert orchestrator.probe_timeout(agent) == 60
    assert orchestrator.probe_timeout(agent, plain_text=True) == 120
    probe = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(projects, "probe_agent", probe)
    with pytest.raises(projects.HTTPException) as exc:
        asyncio.run(projects.test_config(None, agent))
    assert exc.value.headers["X-Loomis-Probe-Timeout"] == "60"
    assert "60" in exc.value.detail
    probe.assert_awaited_once()
    agent.provider = "codex"
    assert orchestrator.probe_timeout(agent) == 15
    agent.provider, agent.settings = "api", {"worker": "remote"}
    assert orchestrator.probe_timeout(agent) == 15
    agent.agent_role_type = "image_gen"
    assert orchestrator.probe_timeout(agent) == 90


def test_connection_timeout_is_distinct_from_tool_timeout(monkeypatch):
    def fail(_):
        raise httpx.ConnectTimeout("sensitive address")
    requests = provider(monkeypatch, fail)
    with pytest.raises(RuntimeError, match="подключиться к API") as exc:
        asyncio.run(ApiAgent("test", "https://example.invalid").check_tools())
    assert len(requests) == 1 and "sensitive" not in str(exc.value)

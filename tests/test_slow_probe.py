"""Reproduce the beta.1 15s cutoff without calling a real provider."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.api import projects
from backend.core import orchestrator
from backend.database.db import async_session_factory
from backend.database.models import Project
from test_model_tool_check import library
from worker.adapters.api_adapter import ApiAgent


@pytest.mark.skipif(os.getenv("LOOMIS_SLOW_PROBE") != "1", reason="Opt-in real time 16s regression")
def test_slow_but_valid_tools_after_chat(monkeypatch):
    calls = []

    @asynccontextmanager
    async def connection(self, timeout):
        async def complete(**kwargs):
            checking = "tools" in kwargs
            calls.append(checking)
            text = "Hello"
            if checking:
                await asyncio.sleep(16)
                code = kwargs["messages"][0]["content"].split("with code ")[1].split(".")[0]
                text = json.dumps({"tool": "loomis_check", "arguments": {"code": code}})
            message = SimpleNamespace(content=text, tool_calls=[])
            return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")],
                                   usage={"total_tokens": 9})
        yield complete

    monkeypatch.setattr(ApiAgent, "_completion", connection)
    monkeypatch.setattr(orchestrator.orchestrator, "publish_traffic", AsyncMock())
    monkeypatch.setattr(orchestrator.orchestrator, "plan_invalidated", AsyncMock())

    async def run():
        async with async_session_factory() as session:
            user, preset = await library(session)
            row = Project(owner_id=user.id, name="Test")
            session.add(row)
            await session.commit()
            api = ApiAgent("test", "https://example.invalid", api_key="demo")
            assert (await api.complete_chat([{"role": "user", "content": "Hello"}])).message == "Hello"
            data = projects.HubImport(preset_ids=[preset.id])
            agent, = await projects.import_presets(data, row, session)
            assert agent.settings["tool_check"] == "json"
            assert calls == [False, True]

    asyncio.run(run())

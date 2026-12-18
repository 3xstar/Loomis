"""Client presence, SQL connection and model errors have separate evidence."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from backend.core import orchestrator as core
from worker import processes, tools
from worker.adapters import api_adapter
from worker.adapters.provider_errors import format_provider_error, is_transient_error


def test_missing_clients_are_not_a_server_outage(monkeypatch):
    monkeypatch.setattr(core, "saved_tool_paths", AsyncMock(return_value={}))
    monkeypatch.setattr(core, "resolve_tool_binary", lambda *_: None)
    project = SimpleNamespace(plan_content="REQUIRED_TOOLS: dotnet, sqlcmd")
    with pytest.raises(core.MissingRequiredTools) as error:
        asyncio.run(core.require_environment(project))
    assert "dotnet не найден" in str(error.value)
    assert "sqlcmd не найден" in str(error.value)
    assert "сервис" not in str(error.value)
    assert "SQL Server" not in str(error.value)


def test_probes_are_offline_and_require_sdk(monkeypatch):
    probe = AsyncMock(return_value=(0, "", ""))
    monkeypatch.setattr(processes, "run_process", probe)
    status = tools.tool_status("dotnet", "local-dotnet")
    assert status["installed"] and not status["ready"]
    assert probe.call_args.args[0] == ("local-dotnet", "--list-sdks")
    probe.return_value = (0, "8.0.100 [sdk]", "")
    assert tools.tool_status("dotnet", "local-dotnet")["ready"]
    probe.return_value = (0, "Usage", "")
    client = tools.tool_status("sqlcmd", "local-sqlcmd")
    assert client["ready"] and "не проверялось" in client["status"]
    assert probe.call_args.args[0] == ("local-sqlcmd", "-?")


@pytest.mark.parametrize("detail, expected", [
    ("Sqlcmd: Error: Login timeout expired", "подключиться к SQL Server не удалось"),
    ("[08001] Error opening connection", "подключиться к SQL Server не удалось"),
    ("Login failed for user 'private-name'", "SQL Server отклонил вход"),
    ("Invalid column name", None),
])
def test_sqlcmd_runtime_error(tmp_path, monkeypatch, detail, expected):
    monkeypatch.setattr(api_adapter, "resolve_tool_binary", lambda *args, **kw: tmp_path / "sqlcmd.exe")
    monkeypatch.setattr(api_adapter, "run_process", AsyncMock(return_value=(1, "", detail)))
    invocation = api_adapter.run_agent_command(tmp_path, "sqlcmd -Q SELECT", tool_path_source=AsyncMock(return_value={}))
    if expected:
        with pytest.raises(processes.ToolBlocked, match=expected) as exc:
            asyncio.run(invocation)
        assert "private-name" not in str(exc.value)
    else:
        assert detail in asyncio.run(invocation)


def test_http_524_is_a_provider_error():
    message = format_provider_error(524)
    assert "провайдера" in message and "HTTP 524" in message
    assert is_transient_error(message)
    assert "SQL Server" not in message and "git" not in message

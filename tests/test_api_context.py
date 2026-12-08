import asyncio
from contextlib import asynccontextmanager

import httpx
import pytest
from openai import APIStatusError, BadRequestError
from openai.types.chat import ChatCompletion

from worker.adapters import api_adapter
from worker.adapters.api_adapter import ApiAgent
from worker.adapters.native_api import NativeClient


def completion(calls=(), answer=None):
    return ChatCompletion.model_validate({
        "id": "response", "created": 0, "model": "test", "object": "chat.completion",
        "choices": [{"index": 0, "finish_reason": "tool_calls" if calls else "stop",
                     "message": {"role": "assistant", "content": answer, "tool_calls": list(calls)}}],
    })


@pytest.mark.parametrize("provider", ["openai_api", "anthropic_api", "gemini_api"])
def test_overflow_compacts_tool_results_without_replaying_calls(tmp_path, monkeypatch, provider):
    calls = [
        {"id": f"call_{index}", "type": "function",
         "function": {"name": "read_file", "arguments": '{"path":"example.py"}'}}
        for index in range(5)
    ]
    response = completion(calls)
    if provider == "anthropic_api":
        response.choices[0].message.reasoning_details = [
            {"type": "tool_use", "id": call["id"], "name": "read_file", "input": {"path": "example.py"}}
            for call in calls
        ]
    elif provider == "gemini_api":
        response.choices[0].message.reasoning_details = [
            {"functionCall": {"id": call["id"], "name": "read_file", "args": {"path": "example.py"}},
             "thoughtSignature": "opaque"}
            for call in calls
        ]

    executed = []
    requests = []
    output = "BEGIN" + "x" * 6000 + "END"

    async def execute_tool(*args, **kwargs):
        executed.append(args[2])
        return output

    async def complete(**kwargs):
        requests.append(kwargs)
        if len(requests) == 1:
            return response
        if len(requests) == 2:
            body = {"error": {"code": "context_length_exceeded"}}
            http = httpx.Response(400, request=httpx.Request("POST", "https://example.com"), json=body)
            raise BadRequestError("Invalid request", response=http, body=body)
        return completion(answer="Done")

    @asynccontextmanager
    async def transport():
        yield complete

    agent = ApiAgent("model", "https://example.com", provider=provider)
    monkeypatch.setattr(agent, "_completion", transport)
    monkeypatch.setattr(api_adapter, "execute_tool", execute_tool)
    result = asyncio.run(agent.execute_task("Current step", tmp_path, 10, prefix="Specification and approved plan"))

    assert result.status == "success"
    assert executed == ["read_file"] * 5
    assert len(requests) == 3
    initial, normal, recovered = [request["messages"] for request in requests]
    assert initial == normal[:3] == recovered[:3]
    assert initial[1] == {"role": "user", "content": "Specification and approved plan"}
    assert normal[3] == recovered[3]
    assert normal[4]["content"] == "[output compacted: read_file OK]"
    assert sum(message["content"].startswith("BEGIN") for message in normal[4:]) == 4
    assert sum(message["content"].startswith("BEGIN") for message in recovered[4:]) == 1
    assert recovered[-1]["content"].endswith("END")
    assert len(recovered[-1]["content"]) == 5000
    ids = [call["id"] for call in calls]
    assert [message["tool_call_id"] for message in recovered[4:]] == ids
    if provider != "openai_api":
        payload = NativeClient(None, provider, "https://example.com", "").payload(
            "model", recovered, requests[-1]["tools"], None, None,
        )
        if provider == "anthropic_api":
            assert payload["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}
            assert [part["tool_use_id"] for part in payload["messages"][-1]["content"]] == ids
        else:
            assert [part["functionResponse"]["id"] for part in payload["contents"][-1]["parts"]] == ids
            assert all(part["thoughtSignature"] == "opaque" for part in payload["contents"][-2]["parts"])


@pytest.mark.parametrize("status", [429, 500, 503])
def test_provider_errors_remain_eligible_for_orchestrator_retry(status, monkeypatch):
    @asynccontextmanager
    async def transport():
        async def complete(**kwargs):
            http = httpx.Response(status, request=httpx.Request("POST", "https://example.com"))
            raise APIStatusError("Unavailable", response=http, body=None)

        yield complete

    agent = ApiAgent("model", "https://example.com")
    monkeypatch.setattr(agent, "_completion", transport)
    assert asyncio.run(agent.ask_question("Question", "Context")).status == "transient_error"


def test_tool_schema_fallback_preserves_command_budget_and_continuation(tmp_path, monkeypatch):
    requests = []
    executed = []

    async def execute_tool(*args, **kwargs):
        executed.append(args[3]["command"])
        return "Exit code 0\nOK"

    @asynccontextmanager
    async def transport():
        async def complete(**kwargs):
            requests.append(kwargs)
            if len(requests) == 1:
                http = httpx.Response(400, request=httpx.Request("POST", "https://example.com"))
                raise BadRequestError("Tools unsupported", response=http, body=None)
            if len(requests) == 2:
                return completion(answer="RUN_CMD: node --check app.js\nRUN_CMD: node --check cli.js")
            return completion(answer="STEP_CONTINUE: verify cli.js")

        yield complete

    agent = ApiAgent("model", "https://example.com")
    monkeypatch.setattr(agent, "_completion", transport)
    monkeypatch.setattr(api_adapter, "execute_tool", execute_tool)
    monkeypatch.setattr(api_adapter, "WORKSPACE_ROUND_LIMIT", 1)
    result = asyncio.run(agent.execute_task("Current step", tmp_path, 10, prefix="Approved plan"))

    assert "tools" in requests[0]
    assert all("tools" not in request for request in requests[1:])
    assert executed == ["node --check app.js"]
    assert result.message.startswith(api_adapter.WORKSPACE_ROUND_EXHAUSTED)
    assert "verify cli.js" in result.message

import asyncio
import json
from contextlib import asynccontextmanager

import httpx
import pytest
from openai import APIStatusError, BadRequestError
from openai.types.chat import ChatCompletion

from worker.adapters import api_adapter
from worker.adapters.api_adapter import ApiAgent
from worker.adapters.native_api import NativeClient


@pytest.mark.parametrize("name", ["app_part2.py", "app_part.py", "app_DRAFT.test.js", "app_tmp"])
def test_write_file_rejects_partial_files(tmp_path, name):
    path = "src/" + name
    result = asyncio.run(api_adapter.execute_tool(
        tmp_path, False, "write_file", {"path": path, "content": "initial\n"},
    ))
    assert "Запрещено создавать временные частичные файлы" in result
    assert not (tmp_path / "src").exists()
    assert api_adapter.run_file_tool(tmp_path, "write_file", "app.py", content="initial\n") == "OK"
    assert api_adapter.run_file_tool(
        tmp_path, "edit_file", "app.py", old_text="initial\n", new_text="initial\nmore\n",
    ) == "OK"


@pytest.mark.parametrize("command", [
    'python -c "print(s[12:20])"', 'python3.12 -X dev -Ic "print(s[:20])"',
])
def test_run_command_rejects_python_inline_file_inspection(tmp_path, command):
    result = asyncio.run(api_adapter.execute_tool(tmp_path, False, "run_command", {"command": command}))
    assert "Используй read_file" in result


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
         "function": {"name": "read_file", "arguments": json.dumps({"path": f"example{index}.py"})}}
        for index in range(5)
    ]
    response = completion(calls)
    if provider == "anthropic_api":
        response.choices[0].message.reasoning_details = [
            {"type": "tool_use", "id": call["id"], "name": "read_file",
             "input": json.loads(call["function"]["arguments"])}
            for call in calls
        ]
    elif provider == "gemini_api":
        response.choices[0].message.reasoning_details = [
            {"functionCall": {"id": call["id"], "name": "read_file",
                              "args": json.loads(call["function"]["arguments"])},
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


def tool_call(name, **arguments):
    return {"id": f"call_{name}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)}}


@pytest.mark.parametrize("separator", [";", "&&"])
@pytest.mark.parametrize("reviewing", [False, True])
def test_run_command_rejects_chains(tmp_path, separator, reviewing):
    output = asyncio.run(api_adapter.execute_tool(
        tmp_path, reviewing, "run_command",
        {"command": f"python -m py_compile app.py{separator}python -m py_compile other.py"},
    ))
    assert "Вызывай строго одну команду за один вызов run_command без ';' и '&&'." in output


def test_exploration_stays_soft_and_resets_after_an_edit(tmp_path, monkeypatch):
    for index in range(13):
        (tmp_path / f"file{index}.py").write_bytes(f"value = {index}\n".encode())
    calls = [tool_call("read_file", path=f"file{index}.py") for index in range(12)]
    calls += [
        tool_call("edit_file", path="file0.py", old_text="value = 0", new_text="value = 42"),
        tool_call("read_file", path="file12.py"),
    ]
    responses = iter([*(completion([call]) for call in calls), completion(answer="Done")])
    outputs = []

    @asynccontextmanager
    async def transport():
        async def complete(messages, **kwargs):
            if messages[-1]["role"] == "tool":
                outputs.append(messages[-1]["content"])
            return next(responses)
        yield complete

    agent = ApiAgent("model", "https://example.com")
    monkeypatch.setattr(agent, "_completion", transport)
    result = asyncio.run(agent.execute_task("Update file0.py", tmp_path, 10))

    assert result.message == "Done"
    for index, output in enumerate(outputs[:12]):
        assert output.startswith(f"value = {index}\n")
        assert (api_adapter.EXPLORATION_NOTICE in output) == (index >= 7)
    assert outputs[12:] == ["OK", "value = 12\n"]
    assert len(result.tool_state["inspected"]) == 13


def test_equal_command_errors_trigger_a_warning_across_different_arguments(tmp_path, monkeypatch):
    responses = iter([
        completion([tool_call("run_command", command=f"pytest {path}")])
        for path in ("tests/first", "tests/second", "tests/third")
    ] + [completion(answer="Done")])
    command_outputs = iter(["Exit code 1\nmissing dependency"] * 2 + ["Exit code 0\npassed"])
    observed = []

    async def execute_tool(*args, **kwargs):
        return next(command_outputs)

    @asynccontextmanager
    async def transport():
        async def complete(messages, **kwargs):
            if messages[-1]["role"] == "tool":
                observed.append(messages[-1]["content"])
            return next(responses)
        yield complete

    agent = ApiAgent("model", "https://example.com")
    monkeypatch.setattr(agent, "_completion", transport)
    monkeypatch.setattr(api_adapter, "execute_tool", execute_tool)
    result = asyncio.run(agent.execute_task("Run checks", tmp_path, 10))

    assert result.message == "Done"
    assert observed == [
        "Exit code 1\nmissing dependency", api_adapter.REPEAT_NOTICE, "Exit code 0\npassed",
    ]


def test_duplicate_reads_across_passes_and_after_write(tmp_path, monkeypatch):
    path = tmp_path / "app.py"
    path.write_text("first\nsecond\n", encoding="utf-8")
    reads = []
    read_file = api_adapter.read_project_file

    def record_read(target):
        reads.append(target)
        return read_file(target)

    monkeypatch.setattr(api_adapter, "read_project_file", record_read)
    repeated = tool_call("read_file", path="./app.py", start_line=1)
    responses = iter([
        completion([tool_call("read_file", path="app.py")]),
        completion([repeated]),
        completion(answer="STEP_CONTINUE: add another line"),
        completion([repeated]),
        completion([tool_call("read_file", path="app.py", start_line=2)]),
        completion([tool_call("write_file", path="app.py", content="updated\n")]),
        completion([repeated]),
        completion(answer="Done"),
    ])
    observed = []

    @asynccontextmanager
    async def transport():
        async def complete(messages, **kwargs):
            observed.append(messages[-1]["content"])
            return next(responses)
        yield complete

    agent = ApiAgent("model", "https://example.com")
    monkeypatch.setattr(agent, "_completion", transport)
    first = asyncio.run(agent.execute_task("Update app.py", tmp_path, 10))
    second = asyncio.run(agent.execute_task("Continue", tmp_path, 10, tool_state=first.tool_state))

    assert second.message == "Done"
    assert reads == [path] * 3
    assert observed.count(api_adapter.REPEAT_NOTICE) == 2
    assert observed[-1] == "updated\n"


@pytest.mark.parametrize("write_target", [True, False])
def test_final_continuation_allows_reads_and_requires_a_write(tmp_path, monkeypatch, write_target):
    (tmp_path / "existing.py").write_text("context for final round", encoding="utf-8")
    responses = [
        completion([tool_call("read_file", path="existing.py")]),
        completion(answer="RUN_CMD: python -m py_compile existing.py"),
    ]
    if write_target:
        responses.append(completion([tool_call("write_file", path="app.py", content="ready = True\n")]))
    else:
        responses.append(completion(answer="STEP_CONTINUE: inspect more files"))
    responses.append(completion(answer="Done"))
    pending = iter(responses)
    requests = []

    @asynccontextmanager
    async def transport():
        async def complete(**kwargs):
            requests.append(kwargs)
            return next(pending)
        yield complete

    agent = ApiAgent("model", "https://example.com")
    monkeypatch.setattr(agent, "_completion", transport)
    result = asyncio.run(agent.execute_task("Build app.py", tmp_path, 10, target_path="app.py",
                                           final_continuation=True))

    assert all({tool["function"]["name"] for tool in request["tools"]}
               == {"edit_file", "write_file", "read_file", "list_dir"}
               for request in requests)
    assert api_adapter.FINAL_WRITE_INSTRUCTION in requests[0]["messages"][0]["content"]
    assert requests[1]["messages"][-1]["content"] == "context for final round"
    assert "Tool call skipped" in requests[2]["messages"][-1]["content"]
    if write_target:
        assert result.message == "Done"
        assert (tmp_path / "app.py").read_text(encoding="utf-8") == "ready = True\n"
    else:
        assert requests[-1]["messages"][-1]["content"] == api_adapter.FINAL_WRITE_INSTRUCTION
        assert result.message.startswith(api_adapter.WORKSPACE_ROUND_EXHAUSTED)
        assert not (tmp_path / "app.py").exists()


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

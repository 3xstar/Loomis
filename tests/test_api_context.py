import asyncio
import json
import os
import shutil
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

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


def test_long_file_preview_keeps_omitted_ranges_readable(tmp_path):
    path = tmp_path / "app.py"
    lines = [f"line {number:03}\n" for number in range(1, 261)]
    path.write_bytes("".join(lines).encode())
    state = {}

    def read(**bounds):
        return asyncio.run(api_adapter.execute_tool(
            tmp_path, False, "read_file", {"path": path.name, **bounds}, file_state=state,
        ))

    preview = read()
    assert preview.startswith("".join(lines[:180]))
    assert preview.endswith("".join(lines[-40:]))
    assert "260 total lines" in preview and "start_line/end_line" in preview
    assert lines[180] not in preview and lines[219] not in preview
    assert read(start_line=None, end_line=None) == api_adapter.CACHED_READ.format(path=path.name)
    assert read(start_line=181, end_line=220) == "".join(lines[180:220])
    assert read(start_line=1, end_line=260) == "".join(lines)


@pytest.mark.parametrize("code", [0, 1])
def test_command_observation_filters_lines_at_ingress(tmp_path, monkeypatch, code):
    lines = [f"line {number:03}: {'x' * 30}\n" for number in range(150)]
    lines[-1] = "final diagnostic\n"
    raw = f"Exit code {code}\n" + "".join(lines)

    async def runner(workspace, command):
        return raw

    monkeypatch.setattr(api_adapter, "run_agent_command", runner)
    result = asyncio.run(api_adapter.execute_tool(tmp_path, False, "run_command", {"command": "pytest"}))
    if code == 0:
        assert result == "Exit code 0\n" + "".join(lines[-40:])
    else:
        assert result == "Exit code 1\n" + "".join(lines[:20]) + "[... output truncated ...]\n" + "".join(lines[-80:])


def completion(calls=(), answer=None):
    return ChatCompletion.model_validate({
        "id": "response", "created": 0, "model": "test", "object": "chat.completion",
        "choices": [{"index": 0, "finish_reason": "tool_calls" if calls else "stop",
                     "message": {"role": "assistant", "content": answer, "tool_calls": list(calls)}}],
    })


@pytest.mark.parametrize("provider", ["openai_api", "anthropic_api", "gemini_api"])
def test_overflow_starts_continuation_without_rewriting_history(tmp_path, monkeypatch, provider):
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
        pytest.fail("Context overflow must start a new pass")

    @asynccontextmanager
    async def transport():
        yield complete

    agent = ApiAgent("model", "https://example.com", provider=provider)
    monkeypatch.setattr(agent, "_completion", transport)
    monkeypatch.setattr(api_adapter, "execute_tool", execute_tool)
    result = asyncio.run(agent.execute_task("Current step", tmp_path, 10, prefix="Specification and approved plan"))

    assert result.status == "success"
    assert executed == ["read_file"] * 5
    assert result.message.startswith(api_adapter.WORKSPACE_ROUND_EXHAUSTED)
    assert "Контекст переполнен" in result.message
    assert len(requests) == 2
    initial, normal = [request["messages"] for request in requests]
    assert initial == normal[:3]
    assert initial[1] == {"role": "user", "content": "Specification and approved plan"}
    assert [message["content"] for message in normal[4:9]] == [output] * 5
    ids = [call["id"] for call in calls]
    assert [message["tool_call_id"] for message in normal[4:9]] == ids
    if provider != "openai_api":
        payload = NativeClient(None, provider, "https://example.com", "").payload(
            "model", normal, requests[-1]["tools"], None, None,
        )
        if provider == "anthropic_api":
            assert payload["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}
            assert [part["tool_use_id"] for part in payload["messages"][-1]["content"]
                    if part["type"] == "tool_result"] == ids
        else:
            assert [part["functionResponse"]["id"] for part in payload["contents"][-1]["parts"]
                    if "functionResponse" in part] == ids
            assert all(part["thoughtSignature"] == "opaque" for part in payload["contents"][-2]["parts"])


def tool_call(name, **arguments):
    return {"id": f"call_{name}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)}}


@pytest.mark.parametrize("command", ["git show HEAD:app.py", "cat app.py", "type app.py", "cmd /c type app.py",
                                     'git status && git -C . show "HEAD:app.py"'])
def test_guard_blocks_command_read_in_same_batch(tmp_path, monkeypatch, command):
    (tmp_path / "app.py").write_text("before", encoding="utf-8")
    calls = [tool_call("read_file", path="app.py") for _ in range(5)]
    for index, call in enumerate(calls):
        call["id"] = f"read-{index}"
    calls.append(tool_call("run_command", command=command))
    runner = []

    async def track(workspace, command):
        runner.append(command)
        return "Exit code 0\n"

    @asynccontextmanager
    async def transport():
        async def complete(messages, **kwargs):
            if messages[-1]["content"] == "Update app.py":
                return completion(calls)
            assert any(message["role"] == "tool" and "Перейди к правке файлов" in message["content"]
                       for message in messages)
            return completion(answer="Done")
        yield complete

    agent = ApiAgent("model", "https://example.com")
    monkeypatch.setattr(agent, "_completion", transport)
    monkeypatch.setattr(api_adapter, "run_agent_command", track)
    result = asyncio.run(agent.execute_task("Update app.py", tmp_path, 10))
    assert result.message == "Done"
    assert runner == []


@pytest.mark.parametrize("separator", [";", "&&"])
@pytest.mark.parametrize("reviewing", [False, True])
def test_run_command_executes_chains(tmp_path, separator, reviewing):
    for name in ("app.py", "other.py"):
        (tmp_path / name).write_text("x = 1", encoding="utf-8")
    output = asyncio.run(api_adapter.execute_tool(
        tmp_path, reviewing, "run_command",
        {"command": f"python -m py_compile app.py{separator}python -m py_compile other.py"},
    ))
    assert output.startswith("Exit code 0\n")
    assert output.count("Exit code 0") == 2


def test_command_chain_stops_on_failure_and_preserves_quoted_separators(tmp_path):
    output = asyncio.run(api_adapter.execute_tool(
        tmp_path, False, "run_command",
        {"command": """python -c "print('a;b&&c'); exit(7)" && python -c "print(99999)" """},
    ))
    assert output.startswith("Exit code 7\n")
    assert "a;b&&c" in output
    assert "99999" not in output


def test_command_pipeline_and_redirection(tmp_path):
    output = asyncio.run(api_adapter.execute_tool(
        tmp_path, False, "run_command",
        {"command": 'python -c "print(123)" | python -c "print(int(input()) + 1)" > "out file.txt"'},
    ))
    assert output.startswith("Exit code 0\n")
    assert (tmp_path / "out file.txt").read_text() == "124\n"


def test_guard_allows_rereading_after_edit_mismatch_and_later_checks(tmp_path, monkeypatch):
    (tmp_path / "app.py").write_text("before", encoding="utf-8")
    requests = []
    read = tool_call("read_file", path="app.py")
    responses = iter([
        completion([read, tool_call("list_dir", path=".")]),
        completion([read]), completion([read]), completion([read]), completion([read]),
        completion([tool_call("edit_file", path="app.py", old_text="stale", new_text="after")]),
        completion([read]),
        completion([tool_call("edit_file", path="app.py", old_text="before", new_text="after")]),
        completion([read]),
        completion([tool_call("edit_file", path="app.py", old_text="after", new_text="value = 1")]),
        completion([tool_call("run_command", command="python -m py_compile app.py")]),
        completion(answer="Done"),
    ])

    @asynccontextmanager
    async def transport():
        async def complete(messages, **kwargs):
            requests.append(messages)
            return next(responses)
        yield complete

    agent = ApiAgent("model", "https://example.com")
    monkeypatch.setattr(agent, "_completion", transport)
    result = asyncio.run(agent.execute_task("Update app.py", tmp_path, 10))
    assert {"role": "user", "content": api_adapter.ANTI_STALL} not in requests[3]
    assert requests[4][-1] == {"role": "user", "content": api_adapter.ANTI_STALL}
    assert requests[6].count(requests[4][-1]) == 1
    assert all(after[:len(before)] == before for before, after in zip(requests, requests[1:]))
    assert requests[6][-1]["content"] == "Tool error: old_text must match exactly once"
    assert requests[7][-1]["content"] == "before"
    assert requests[9][-1]["content"] == "after"
    assert requests[11][-1]["content"].startswith("Exit code 0\n")
    assert result.message == "Done"
    assert result.tool_state["read_only_streak"] == 0
    assert (tmp_path / "app.py").read_text() == "value = 1"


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

    agent = ApiAgent("model", "https://example.com", instruction=api_adapter.REVIEW_INSTRUCTION)
    monkeypatch.setattr(agent, "_completion", transport)
    monkeypatch.setattr(api_adapter, "execute_tool", execute_tool)
    result = asyncio.run(agent.execute_task("Run checks", tmp_path, 10))

    assert result.message == "Done"
    assert observed == [
        "Exit code 1\nmissing dependency", api_adapter.REPEAT_NOTICE, "Exit code 0\npassed",
    ]


@pytest.mark.parametrize("removed", [True, False])
def test_stale_writes_wait_for_fresh_input(tmp_path, removed):
    path = tmp_path / "app.py"
    path.write_bytes(b"before\n")
    state = {}
    api_adapter.run_file_tool(tmp_path, "read_file", "app.py", file_state=state)
    if removed:
        path.unlink()
    else:
        path.write_bytes(b"before\nowner\n")
    for tool, kwargs in [("edit_file", dict(old_text="before", new_text="after")),
                         ("write_file", dict(content="after"))]:
        with pytest.raises(ValueError, match="changed after"):
            api_adapter.run_file_tool(tmp_path, tool, "app.py", file_state=state, **kwargs)
    if removed:
        assert not path.exists()
    else:
        assert api_adapter.run_file_tool(tmp_path, "read_file", "app.py", file_state=state) == "before\nowner\n"
        api_adapter.run_file_tool(tmp_path, "edit_file", "app.py", old_text="before", new_text="after",
                                  file_state=state)
        assert path.read_bytes() == b"after\nowner\n"


@pytest.mark.parametrize("tool", ["write_file", "edit_file", "patch_file"])
def test_file_state_hash_and_invalidation(tmp_path, tool):
    path = tmp_path / "app.py"
    path.write_bytes(b"first\nsecond\n")
    state = {}

    def read(**kwargs):
        return api_adapter.run_file_tool(tmp_path, "read_file", "./app.py", file_state=state, **kwargs)

    assert read(start_line=1, end_line=1) == "first\n"
    assert read(start_line=2) == "second\n"
    assert read(start_line=2) == api_adapter.CACHED_READ.format(path="./app.py")
    assert state["file_hashes"]["app.py"] == api_adapter.sha256(path.read_bytes()).hexdigest()
    path.write_bytes(b"third\nsecond\n")
    assert read() == "third\nsecond\n"
    arguments = {"content": "updated"} if tool == "write_file" else {
        "old_text": "third\nsecond\n", "new_text": "updated",
    }
    assert api_adapter.run_file_tool(tmp_path, tool, "app.py", file_state=state, **arguments) == "OK"
    assert state["file_hashes"] == {}
    assert read() == "updated"


@pytest.mark.parametrize("handoff", [False, True])
def test_read_cache_is_isolated_between_context_windows(tmp_path, monkeypatch, handoff):
    (tmp_path / "app.py").write_text("before", encoding="utf-8")
    read = tool_call("read_file", path="app.py")
    responses = iter([
        completion([read, tool_call("write_file", path="other.py", content="file")]),
        completion(answer="STEP_CONTINUE: update app.py"),
        completion([read, tool_call("run_command", command="""python -c "from pathlib import Path; Path('app.py').write_text('after')" """)]),
        completion([read]), completion(answer="Done"),
    ])
    requests = []

    @asynccontextmanager
    async def transport():
        async def complete(messages, **kwargs):
            requests.append(messages)
            return next(responses)
        yield complete

    agent = ApiAgent("model", "https://example.com")
    monkeypatch.setattr(agent, "_completion", transport)
    first = asyncio.run(agent.execute_task("Start", tmp_path, 15))
    next_agent = ApiAgent("other-model", "https://example.com") if handoff else agent
    monkeypatch.setattr(next_agent, "_completion", transport)
    second = asyncio.run(next_agent.execute_task("Continue", tmp_path, 15, tool_state=first.tool_state))
    assert "before" in [item["content"] for item in requests[3] if item["role"] == "tool"]
    assert requests[4][-1]["content"] == "after"
    assert second.message == "Done"


@pytest.mark.parametrize("write_target", [True, False])
def test_final_continuation_allows_reads_and_requires_a_write(tmp_path, monkeypatch, write_target):
    (tmp_path / "existing.py").write_text("context for final round", encoding="utf-8")
    responses = [
        completion([tool_call("read_file", path="existing.py")]),
        completion(answer="RUN_CMD: python -m py_compile existing.py"),
    ]
    if write_target:
        responses.append(completion([tool_call("write_file", path="app.py", content="ready = True\n")]))
        responses.append(completion(answer="RUN_CMD: python -m py_compile app.py"))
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
               == {"edit_file", "patch_file", "write_file", "read_file", "list_dir"}
               for request in requests[:3])
    assert api_adapter.FINAL_WRITE_INSTRUCTION in requests[0]["messages"][0]["content"]
    assert requests[1]["messages"][-1]["content"] == "context for final round"
    assert "Tool call skipped" in requests[2]["messages"][-1]["content"]
    if write_target:
        assert "run_command" in {tool["function"]["name"] for tool in requests[3]["tools"]}
        assert "Exit code 0" in requests[4]["messages"][-1]["content"]
        assert result.message == "Done"
        assert (tmp_path / "app.py").read_text(encoding="utf-8") == "ready = True\n"
    else:
        assert api_adapter.ANTI_STALL not in requests[-1]["messages"][0]["content"]
        assert api_adapter.FINAL_WRITE_INSTRUCTION in result.message
        assert result.message.startswith(api_adapter.WORKSPACE_ROUND_EXHAUSTED)
        assert not (tmp_path / "app.py").exists()


@pytest.mark.parametrize(("status", "expected"), [(429, "transient_error"), (500, "outcome_unknown"), (503, "outcome_unknown")])
def test_provider_rejection_and_uncertain_outcome_are_distinct(status, expected, monkeypatch):
    async def sleep(delay):
        pass

    monkeypatch.setattr(api_adapter.asyncio, "sleep", sleep)
    @asynccontextmanager
    async def transport():
        async def complete(**kwargs):
            http = httpx.Response(status, request=httpx.Request("POST", "https://example.com"))
            raise APIStatusError("Unavailable", response=http, body=None)

        yield complete

    agent = ApiAgent("model", "https://example.com")
    monkeypatch.setattr(agent, "_completion", transport)
    result = asyncio.run(agent.ask_question("Question", "Context"))
    assert result.status == expected
    if expected == "outcome_unknown":
        assert result.accounting().usage_unknown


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


def test_cache_survives_other_tool_calls(tmp_path, monkeypatch):
    for name in ("first.py", "second.py"):
        (tmp_path / name).write_bytes((name + " contents\n").encode())

    batch = tool_call("read_file", paths=["first.py", "missing.py", "second.py"])
    first = tool_call("read_file", path="first.py")
    responses = iter([
        completion([batch]),
        completion([first]),
        completion([tool_call("write_file", path="new.py", content="new")]),
        completion([first]),
        completion(answer="Done"),
    ])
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
    result = asyncio.run(agent.execute_task("Read files", tmp_path, 10))

    assert result.status == "success"
    assert "first.py contents" in outputs[0]
    assert "second.py contents" in outputs[0]
    assert "Tool error:" in outputs[0]
    assert outputs[1] == api_adapter.CACHED_READ.format(path="first.py")
    assert outputs[3] == api_adapter.CACHED_READ.format(path="first.py")


@pytest.mark.parametrize("writes", [False, True])
def test_empty_git_step_prompts_for_write_once(tmp_path, monkeypatch, writes):
    (tmp_path / ".git").mkdir()

    async def clean_status(self, *args):
        assert args == ("status", "--porcelain", "--untracked-files=all")
        return ""

    responses = [completion(answer="STEP_CONTINUE: later")]
    if writes:
        responses.append(completion([tool_call("write_file", path="app.py", content="ready\n")]))
        responses.append(completion(answer="Done"))
    else:
        responses.append(completion(answer="Done"))
    responses = iter(responses)
    prompts = []

    @asynccontextmanager
    async def transport():
        async def complete(messages, **kwargs):
            prompts.append(messages[-1]["content"])
            return next(responses)
        yield complete

    agent = ApiAgent("model", "https://example.com")
    monkeypatch.setattr(agent, "_completion", transport)
    monkeypatch.setattr(api_adapter.GitBridge, "git", clean_status)
    result = asyncio.run(agent.execute_task("Update app.py", tmp_path, 10))

    assert prompts[1] == api_adapter.EMPTY_STEP_INSTRUCTION
    assert prompts.count(api_adapter.EMPTY_STEP_INSTRUCTION) == 1
    if writes:
        assert result.status == "success"
        assert (tmp_path / "app.py").read_text(encoding="utf-8") == "ready\n"
    else:
        assert result.status == "empty_step"
        assert result.message == api_adapter.EMPTY_STEP_ERROR


@pytest.mark.parametrize("attempt", ["text", "read", "no_op", "reverted", "failed", "other_file", "untargeted"])
def test_completion_needs_evidence_of_edit(tmp_path, monkeypatch, attempt):
    (tmp_path / "owner.txt").write_bytes(b"manual")
    (tmp_path / "app.py").write_bytes(b"before")
    actions = {
        "read": [tool_call("read_file", path="app.py")],
        "no_op": [tool_call("write_file", path="app.py", content="before")],
        "reverted": [tool_call("write_file", path="app.py", content=s) for s in ("after", "before")],
        "failed": [tool_call("edit_file", path="app.py", old_text="absent", new_text="after")],
        "other_file": [tool_call("write_file", path="extra.py", content="keep")],
    }
    replies = [completion([action]) for action in actions.get(attempt, [])]
    replies.extend([completion(answer="Done"), completion(answer="Done")])

    @asynccontextmanager
    async def transport():
        async def complete(**options):
            return replies.pop(0)
        yield complete

    agent = ApiAgent("model", "https://example.com")
    monkeypatch.setattr(agent, "_completion", transport)
    target = None if attempt == "untargeted" else "app.py"
    result = asyncio.run(agent.execute_task("Update app.py", tmp_path, 10, target_path=target))
    assert result.status == "empty_step"
    assert not replies
    assert (tmp_path / "owner.txt").read_bytes() == b"manual"
    assert (tmp_path / "app.py").read_bytes() == b"before"


@pytest.mark.parametrize("answer", ["LOOMIS_QUESTION: details?", "LOOMIS_BLOCKED: [input] owner", "Done"])
def test_no_forced_rewrite_on_questions_or_previous_progress(tmp_path, monkeypatch, answer):
    @asynccontextmanager
    async def transport():
        async def complete(**options):
            return completion(answer=answer)
        yield complete

    agent = ApiAgent("model", "https://example.com")
    monkeypatch.setattr(agent, "_completion", transport)
    result = asyncio.run(agent.execute_task("Continue", tmp_path, 10, target_path="app.py",
                                            tool_state={"step_has_changes": answer == "Done"}))
    assert result.status == "success" and result.message == answer


def test_light_review_executes_at_most_eight_tools(tmp_path, monkeypatch):
    (tmp_path / "app.py").write_text("ready = True\n", encoding="utf-8")
    executed = []
    execute_tool = api_adapter.execute_tool

    async def track(*args, **kwargs):
        executed.append(args[2])
        return await execute_tool(*args, **kwargs)

    @asynccontextmanager
    async def transport():
        async def complete(**kwargs):
            if "tools" not in kwargs:
                return completion(answer="Review completed.")
            calls = [tool_call("read_file", path="app.py") for _ in range(10)]
            for index, call in enumerate(calls):
                call["id"] = f"read-{index}"
            return completion(calls)
        yield complete

    agent = ApiAgent("model", "https://example.com", instruction=api_adapter.REVIEW_INSTRUCTION)
    monkeypatch.setattr(agent, "_completion", transport)
    monkeypatch.setattr(api_adapter, "execute_tool", track)
    result = asyncio.run(agent.execute_task("Review the provided diff", tmp_path, 10))

    assert executed == ["read_file"] * 8
    assert result.message == "Review completed."


@pytest.mark.parametrize("direct", [True, False])
def test_project_history_window_and_rollback(direct):
    from backend.core import orchestrator as module
    from backend.core.context_manager import estimated_tokens
    from sqlalchemy import event

    async def run():
        project = module.Project(name="P", owner_id=1)
        async with module.async_session_factory() as session:
            session.add(module.User(id=1))
            await session.flush()
            session.add(project)
            await session.flush()
            agent = module.AgentConfig(project_id=project.id, name="A", provider="api", model="test")
            session.add(agent)
            await session.flush()
            rows = [module.AgentMessage(
                project_id=project.id, agent_id=agent.id, sender_name="User", target_name="@A",
                channel="direct" if direct else "team_chat", content=f"{min(i, 98):03}" + "x" * 997,
            ) for i in range(100)]
            session.add_all(rows)
            await session.commit()
        loaded = []

        def track(target, context):
            loaded.append(target.id)

        service = module.Orchestrator()
        event.listen(module.AgentMessage, "load", track)
        try:
            history = await service.prompt_history(project, agent, direct=direct, current_id=rows[-1].id)
        finally:
            event.remove(module.AgentMessage, "load", track)
        assert loaded == [row.id for row in rows[-21:-1][::-1]]
        assert history.count(rows[-1].content) == 1
        assert estimated_tokens(history) <= 3072
        project.history_state = {"rollback_prompt_bounds": {"agent_messages": rows[95].id},
                                 "agent_messages": [[rows[97].id, rows[97].id]]}
        history = await service.prompt_history(project, agent, direct=direct, current_id=rows[-1].id)
        assert [line.split(": ")[1] for line in history.splitlines()] == [rows[96].content, rows[98].content]

    asyncio.run(run())


def test_legacy_spec_rebuild_partial_edit_and_pagination():
    from backend.core import orchestrator as module
    from backend.core.context_manager import SpecItem, build_spec, spec_materials

    async def run():
        main = "Произвольное ТЗ\nКритерий приёмки: сохранить формат"
        project = module.Project(owner_id=1, name="P", spec_content=main)
        async with module.async_session_factory() as session:
            session.add(module.User(id=1))
            await session.flush()
            session.add(project)
            await session.flush()
            items = [SpecItem(project_id=project.id, title=str(i), content=f"import-{i}!") for i in range(66)]
            session.add_all(items)
            await session.flush()
            project.spec_content += "\n\n" + await spec_materials(session, project)
            await build_spec(session, project)
            initial = project.spec_content
            assert await spec_materials(session, project, include_main=True) == initial
            assert "loomis:materials" not in module.Orchestrator.context(project)
            project.spec_content += "\nНовая правка"
            items[1].content = "обновлено"
            await session.flush()
            await build_spec(session, project)
            assert main in project.spec_content and "Новая правка" in project.spec_content
            assert "import-1!" not in project.spec_content and "обновлено" in project.spec_content
            assert project.spec_content.count("import-65!") == 1
            assert await spec_materials(session, project, include_main=True) == project.spec_content
            project.spec_content = project.spec_content.replace("обновлено", "ручное уточнение")
            await build_spec(session, project)
            assert "ручное уточнение" in project.spec_content
            items[1].content = "конкурирующая правка"
            await session.flush()
            with pytest.raises(ValueError, match="одновременно"):
                await build_spec(session, project)
            assert "ручное уточнение" in project.spec_content

    asyncio.run(run())


@pytest.mark.parametrize("provider", ["openai_api", "codex"])
def test_hub_budget_keeps_latest_and_identical_turns(tmp_path, monkeypatch, provider):
    from backend.core import hub_chat as hub

    agent = AsyncMock()
    monkeypatch.setattr(hub, "build_agent", lambda *args, **kwargs: agent)
    preset = SimpleNamespace(config_json={"model": provider, "context_window": 4096}, adapter_type=provider)
    rows = [hub.HubChatMessage(id=i, role="user", content="я" * 1000, attachments_json=[]) for i in range(100)]
    chat = hub.HubChat(tmp_path)
    asyncio.run(chat._reply(preset, tmp_path, rows, rows[-1], []))
    messages = (json.loads(agent.ask_question.await_args.args[0]) if provider == "codex"
                else agent.complete_chat.await_args.args[0][1:])
    assert 2 <= len(messages) <= 4
    assert all(message["content"] == rows[-1].content for message in messages)
    rows[-1].content *= 10
    with pytest.raises(hub.HubChatError, match="резервом"):
        asyncio.run(chat._reply(preset, tmp_path, rows, rows[-1], []))


def test_context_response_reserve_and_complexity():
    from backend.core.context_manager import history_budget

    assert history_budget({}, "CSS") < history_budget({}, "database migration")
    assert history_budget({"context_window": 2048}, "CSS") < history_budget({}, "CSS")
    with pytest.raises(ValueError, match="приблизительной"):
        history_budget({"context_window": 2048}, "CSS", "я" * 2304)


def test_execute_continuation_preserves_prefix_and_revision(tmp_path, monkeypatch):
    from backend.core import orchestrator as module

    async def run():
        project = module.Project(owner_id=1, name="P", spec_content="ТЗ", plan_content="Критерии: тесты",
                                 context_content="Решение: SQLite", revision=7)
        async with module.async_session_factory() as session:
            session.add(module.User(id=1))
            await session.flush()
            session.add(project)
            await session.flush()
            config = module.AgentConfig(project_id=project.id, name="A", model="test", provider="openai_api")
            session.add(config)
            await session.commit()
        service = module.Orchestrator()
        service.message = AsyncMock()
        service.prompt_history = AsyncMock(return_value="Предыдущий отчёт")
        monkeypatch.setattr(module, "count_tokens", AsyncMock())
        monkeypatch.setattr(module, "record_model_result", AsyncMock())
        model = ApiAgent("test", "https://example.invalid")
        model.execute_task = AsyncMock(return_value=module.AgentResult("success", "ok"))
        monkeypatch.setattr(module, "build_agent", lambda *args, **kwargs: model)
        runtime = service.runtime(project.id)
        runtime.answer, runtime.answer_message_id = "Измени только цвет", 42
        agent = module.ProjectAgent(service, project, config)
        prefix = "ТЗ\n\nКритерии: тесты"
        await agent.run_once("execute", runtime.answer, prefix, tmp_path)
        assert service.prompt_history.await_args.kwargs["current_id"] == 42
        runtime.recovery = {"resume_context": "Частичная правка app.py"}
        project.revision, project.context_content = 8, "Решение: PostgreSQL"
        await agent.run_once("execute", "Продолжи. " + runtime.answer, prefix, tmp_path)
        first, second = model.execute_task.await_args_list
        assert first.kwargs["prefix"] == second.kwargs["prefix"] == prefix
        assert "ревизия 7" in first.args[0] and "SQLite" in first.args[0]
        assert "ревизия 8" in second.args[0] and "PostgreSQL" in second.args[0]
        assert "SQLite" not in second.args[0] and "Предыдущий отчёт" not in second.args[0]
        assert runtime.answer in second.args[0] and "Частичная правка" in second.args[0]
        config.settings = {"context_window": 2048}
        result = await agent.run_once("execute", "Продолжи", prefix + "я" * 5000, tmp_path)
        assert result.status == "error" and "резервом" in result.message
        assert model.execute_task.await_count == 2

    asyncio.run(run())


def test_direct_question_excludes_only_new_record(tmp_path, monkeypatch):
    from backend.core import orchestrator as module

    async def run():
        project = module.Project(owner_id=1, name="P", workspace_path=str(tmp_path), spec_content="ТЗ")
        async with module.async_session_factory() as session:
            session.add(module.User(id=1))
            await session.flush()
            session.add(project)
            await session.flush()
            agent = module.AgentConfig(project_id=project.id, name="A", model="test", provider="openai_api")
            session.add(agent)
            await session.commit()
        service = module.Orchestrator()
        service.load = AsyncMock(return_value=(project, [agent]))
        service.traffic = AsyncMock()
        monkeypatch.setattr(module.manager, "broadcast", AsyncMock())
        monkeypatch.setattr(module, "GitBridge", lambda *args: AsyncMock())
        monkeypatch.setattr(module, "count_tokens", AsyncMock())
        monkeypatch.setattr(module, "record_model_result", AsyncMock())
        model = SimpleNamespace(execute_task=AsyncMock(return_value=module.AgentResult("success", "ok")))
        monkeypatch.setattr(module, "build_agent", lambda *args, **kwargs: model)
        for n in (1, 2):
            result = await service.question(project.id, agent.id, "повторить?")
            assert result["status"] == "success" and result["media_id"] is None
            assert model.execute_task.await_args.args[0].count("повторить?") == n

    asyncio.run(run())


def test_response_lost_after_file_write_keeps_known_usage_and_file(tmp_path, monkeypatch):
    first = completion([{
        "id": "write_one", "type": "function",
        "function": {"name": "write_file", "arguments": json.dumps({"path": "app.py", "content": "ready = True\n"})},
    }])
    first.usage = SimpleNamespace(total_tokens=37, prompt_tokens=29, completion_tokens=8)
    calls = []

    async def complete(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return first
        if len(calls) == 2:
            raise httpx.ReadTimeout("Lost response after dispatch")
        pytest.fail("A request without a response must not be sent again")

    @asynccontextmanager
    async def transport():
        yield complete

    agent = ApiAgent("model", "https://example.invalid")
    monkeypatch.setattr(agent, "_completion", transport)
    result = asyncio.run(agent.execute_task("Write app.py", tmp_path, 15, target_path="app.py"))
    assert result.status == "outcome_unknown"
    assert result.tokens == 37
    assert result.accounting().input_tokens == 29 and result.accounting().output_tokens == 8
    assert result.accounting().usage_unknown
    assert result.tool_state["written_files"] == ["app.py"]
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == "ready = True\n"
    assert len(calls) == 2


@pytest.mark.parametrize("budget", [5000, api_adapter.BATCH_READ_CHARS])
def test_wide_file_preview_is_bounded_and_range_can_be_read(tmp_path, budget):
    lines = [f"{n:03}:" + "a" * 1995 + "\n" for n in range(260)]
    (tmp_path / "wide.txt").write_bytes("".join(lines).encode())
    state = {}

    def preview(**bounds):
        return api_adapter.run_file_tool(tmp_path, "read_file", "wide.txt",
                                         read_chars=budget, file_state=state, **bounds)

    sample = preview()
    assert sample.startswith("000:") and sample.endswith(lines[-1][-100:])
    assert len(sample) <= budget and "260 total lines" in sample
    assert preview(start_line=181, end_line=181) == lines[180]


@pytest.mark.parametrize("status,limit", [(0, 6000), (-1, 12000)])
def test_single_line_command_preserves_diagnostics_within_budget(status, limit):
    prefix = f"Exit code {status}\n"
    result = api_adapter.filter_command_output(prefix + "a" * 255000 + "final diagnostic")
    assert len(result) <= limit and result.startswith(prefix)
    assert "truncated" in result and result.endswith("final diagnostic")


@pytest.mark.skipif(os.name != "nt", reason="Windows tool discovery")
def test_windows_project_discovery(tmp_path):
    async def run(command):
        return await api_adapter.run_command_chain(
            tmp_path, command, api_adapter.run_agent_command, tool_path_source=AsyncMock(return_value={}),
        )
    assert asyncio.run(run("uname -s")) == "Exit code 0\nWindows"
    assert asyncio.run(run("command -v missingloomistool")).startswith("Exit code 1\n")
    with pytest.raises(ValueError, match="where.exe"):
        asyncio.run(run('for tool in git; do echo "$tool"; done'))
    if not all(shutil.which(name) for name in ("git", "dotnet")):
        pytest.skip("git and dotnet required")
    asyncio.run(run("git init"))
    result = asyncio.run(run("git status --short; dotnet --info; command -v sqlcmd"))
    assert "sqlcmd:" in result and "Tool not found" not in result
    result = asyncio.run(run(
        'uname -s && git remote -v && git ls-files && for tool in dotnet sqlcmd wine pwsh; '
        'do if command -v "$tool"; then :; else printf \'%s: unavailable\\n\' "$tool"; fi; done'
    ))
    assert result.startswith("Exit code 0\n") and "Windows" in result
    assert "dotnet:" in result and "sqlcmd:" in result and "wine:" in result and "pwsh:" in result

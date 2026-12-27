import asyncio
from unittest.mock import AsyncMock, call

import httpx
import pytest
from openai import APIStatusError, APITimeoutError

from worker.adapters import provider_errors


def http_error(status, retry_after=None, *, sdk=False):
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    request = httpx.Request("POST", "https://example.com")
    response = httpx.Response(status, headers=headers, request=request)
    if sdk:
        return APIStatusError("provider failed", response=response, body=None)
    return httpx.HTTPStatusError("provider failed", request=request, response=response)


@pytest.fixture
def sleep(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(provider_errors.asyncio, "sleep", sleep)
    monkeypatch.setattr(provider_errors.random, "uniform", lambda low, high: 0.5)
    return sleep


def test_retries_explicit_rate_limit_rejections(sleep):
    request = AsyncMock(side_effect=[http_error(429, sdk=True)] * 3 + ["ok"])
    assert asyncio.run(provider_errors.retry_api_request(request)) == "ok"
    assert request.await_count == 4
    assert sleep.await_args_list == [call(2.5), call(4.5), call(8.5)]


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_permanent_http_failure_is_returned_immediately(status, sleep):
    error = http_error(status, "1")
    request = AsyncMock(side_effect=error)
    with pytest.raises(httpx.HTTPStatusError) as raised:
        asyncio.run(provider_errors.retry_api_request(request))
    assert raised.value is error
    request.assert_awaited_once()
    sleep.assert_not_awaited()


def test_retry_after_takes_precedence_and_is_capped(sleep):
    request = AsyncMock(side_effect=[
        http_error(429, "1"), http_error(429, "35"), http_error(429, "invalid"), "ok",
    ])
    assert asyncio.run(provider_errors.retry_api_request(request)) == "ok"
    assert sleep.await_args_list == [call(1), call(20), call(8.5)]


@pytest.mark.parametrize("error", [
    httpx.ConnectError("connection failed"),
    httpx.ConnectTimeout("connection timed out"),
    httpx.PoolTimeout("no connection in pool"),
])
def test_retries_proven_pre_dispatch_errors_and_propagates_last_failure(error, sleep):
    request = AsyncMock(side_effect=error)
    with pytest.raises(type(error)) as raised:
        asyncio.run(provider_errors.retry_api_request(request))
    assert raised.value is error
    assert request.await_count == 4
    assert sleep.await_count == 3


@pytest.mark.parametrize("detail,channel", [("No channel available for model", True), ("upstream failure", False)])
def test_503_keeps_safe_diagnosis_without_replay(sleep, detail, channel):
    request = httpx.Request("POST", "https://example.invalid")
    body = {"error": {"message": detail + " private request id"}}
    response = httpx.Response(503, request=request, json=body)
    send = AsyncMock(side_effect=APIStatusError("hidden", response=response, body=body))
    with pytest.raises(provider_errors.ProviderOutcomeUnknown) as failure:
        asyncio.run(provider_errors.retry_api_request(send))
    text = str(failure.value)
    assert "HTTP 503" in text and "private" not in text
    assert ("канал" in text) == channel
    assert provider_errors.OUTCOME_UNKNOWN in text
    send.assert_awaited_once()


NO_ROUTE = ("No channel is available for model gpt-6.3-astra in group default right now. "
            "Try again later or use a key in another group. (request id: private-test)")


def routing_error(*, plain=False, headers=None, extra=None, code=503):
    request = httpx.Request("POST", "https://example.invalid/v1/chat/completions")
    if plain:
        response = httpx.Response(code, request=request, headers=headers, text=NO_ROUTE)
        return httpx.HTTPStatusError("unavailable", request=request, response=response)
    body = {"error": {"message": NO_ROUTE, "type": "new_api_error", "code": "model_not_found", "param": ""},
            **(extra or {})}
    response = httpx.Response(code, request=request, headers=headers, json=body)
    return APIStatusError("unavailable", response=response, body=body["error"])


@pytest.mark.parametrize("plain", [True, False])
def test_unrouted_503_recovers_same_request(sleep, plain):
    send = AsyncMock(side_effect=[routing_error(plain=plain, headers={"Retry-After": "6"}),
                                  routing_error(plain=plain), "ok"])
    args = {"model": "gpt-6.3-astra", "messages": [{"role": "user", "content": "task"}]}
    assert asyncio.run(provider_errors.retry_api_request(send, **args)) == "ok"
    assert send.await_args_list == [call(**args)] * 3
    assert sleep.await_args_list == [call(6), call(4.5)]


@pytest.mark.parametrize("wording", ["No channel available", "No available channel", "No channel is available"])
def test_short_route_rejection_requires_matching_model(sleep, wording):
    detail = f"{wording} for model org/Model-1 in group default."
    error = routing_error(extra={"error": {"message": detail, "code": "no_available_channel"}})
    send = AsyncMock(side_effect=[error, "ok"])
    assert asyncio.run(provider_errors.retry_api_request(send, model="org/Model-1")) == "ok"
    send = AsyncMock(side_effect=[error, "unsafe"])
    with pytest.raises(provider_errors.ProviderOutcomeUnknown):
        asyncio.run(provider_errors.retry_api_request(send, model="org/Model-2"))
    send.assert_awaited_once()
    sleep.assert_awaited_once()


def test_longest_route_hint_wins(sleep):
    headers = {"Retry-After": "3", "retry-after-ms": "6550"}
    send = AsyncMock(side_effect=[routing_error(headers=headers), "ok"])
    assert asyncio.run(provider_errors.retry_api_request(send)) == "ok"
    sleep.assert_awaited_once_with(6.55)


def test_route_backoff_aborts_at_deadline(monkeypatch):
    from contextlib import asynccontextmanager
    from worker.adapters.api_adapter import ApiAgent

    send = AsyncMock(side_effect=[routing_error(), "unsafe"])

    @asynccontextmanager
    async def transport(timeout):
        yield send

    agent = ApiAgent("gpt-6.3-astra", "https://example.invalid")
    monkeypatch.setattr(agent, "_completion", transport)
    with pytest.raises(TimeoutError):
        asyncio.run(agent.complete_chat([], timeout=0.1))
    send.assert_awaited_once()


@pytest.mark.parametrize("provider", ["api", "gemini_api"])
def test_image_probe_is_single_shot_even_when_unrouted(sleep, monkeypatch, tmp_path, provider):
    from worker.adapters.api_adapter import ApiAgent

    post = AsyncMock(return_value=routing_error().response)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    agent = ApiAgent("gpt-6.3-astra", "https://example.invalid", workspace_path=tmp_path, provider=provider)
    with pytest.raises(provider_errors.ProviderHTTPError, match="HTTP 503"):
        asyncio.run(agent.generate_image("test", "probe.png", retry=False))
    post.assert_awaited_once()
    sleep.assert_not_awaited()
    assert not (tmp_path / "probe.png").exists()


@pytest.mark.parametrize("result", ["success", "exhausted", "blocked"])
def test_download_503_never_repeats_generation(sleep, monkeypatch, tmp_path, result):
    from io import BytesIO
    from PIL import Image
    from worker.adapters.api_adapter import ApiAgent

    image = BytesIO()
    Image.new("RGB", (1, 1)).save(image, format="PNG")
    url = "https://static.invalid/file.png"
    request = httpx.Request("GET", url)
    post = AsyncMock(return_value=httpx.Response(200, request=httpx.Request("POST", "https://example.invalid"),
                     json={"data": [{"url": url}], "usage": {"total_tokens": 19}}))
    unavailable = httpx.Response(503, request=request, html="down",
                                 headers={"Retry-After": "60"} if result == "blocked" else {})
    ok = httpx.Response(200, request=request, content=image.getvalue())
    get = AsyncMock(side_effect=[unavailable, unavailable, ok if result == "success" else unavailable])
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    agent = ApiAgent("test", "https://example.invalid", workspace_path=tmp_path)
    target = tmp_path / "image.png"
    target.write_bytes(b"original")
    if result == "success":
        asyncio.run(agent.generate_image("test", target.name))
        assert target.read_bytes() == image.getvalue()
    else:
        with pytest.raises(provider_errors.ProviderOutcomeUnknown, match="HTTP 503"):
            asyncio.run(agent.generate_image("test", target.name))
        assert target.read_bytes() == b"original"
    post.assert_awaited_once()
    assert agent.tokens_used == 19
    assert get.await_args_list == [call(url, follow_redirects=True)] * (1 if result == "blocked" else 3)


@pytest.mark.parametrize("headers,count", [({}, 3), ({"Retry-After": "60"}, 1),
                                           ({"retry-after-ms": "21000", "Retry-After": "1"}, 1),
                                           ({"x-should-retry": "true, FALSE"}, 1),
                                           ({"x-should-retry": "false"}, 1)])
def test_route_rejection_has_limit_and_respects_provider(sleep, headers, count):
    send = AsyncMock(side_effect=routing_error(headers=headers))
    with pytest.raises(APIStatusError) as failure:
        asyncio.run(provider_errors.retry_api_request(send))
    assert provider_errors.channel_unavailable(failure.value)
    assert send.await_count == count and sleep.await_count == count - 1
    safe = str(provider_errors.ProviderHTTPError(failure.value))
    assert "канал" in safe and "private-test" not in safe


@pytest.mark.parametrize("extra", [
    {"usage": {"total_tokens": 15}}, {"choices": [{}]}, {"output": ["text"]},
    {"error": {"message": NO_ROUTE, "cause": "upstream HTTP 502"}},
    {"error": {"message": NO_ROUTE, "code": "upstream_timeout"}},
    {"error": {"message": NO_ROUTE + " upstream timeout"}},
    {"error": {"message": NO_ROUTE, "usage": {"input_tokens": 12}}},
])
def test_conflicting_route_diagnostics_stop_retries(sleep, extra):
    send = AsyncMock(side_effect=[routing_error(), routing_error(extra=extra), "unsafe"])
    with pytest.raises(provider_errors.ProviderOutcomeUnknown):
        asyncio.run(provider_errors.retry_api_request(send))
    assert send.await_count == 2 and sleep.await_count == 1


def test_channel_rejection_does_not_override_single_probe(sleep, monkeypatch):
    from contextlib import asynccontextmanager
    from worker.adapters.api_adapter import ApiAgent

    send = AsyncMock(side_effect=routing_error())

    @asynccontextmanager
    async def transport(timeout):
        yield send

    agent = ApiAgent("gpt-6.3-astra", "https://example.invalid")
    monkeypatch.setattr(agent, "_completion", transport)
    with pytest.raises(APIStatusError):
        asyncio.run(agent.complete_chat([], retry=False))
    send.assert_awaited_once()
    sleep.assert_not_awaited()


def test_unrouted_retry_stops_on_cancel(sleep):
    sleep.side_effect = asyncio.CancelledError
    send = AsyncMock(side_effect=[routing_error(), "unsafe"])
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(provider_errors.retry_api_request(send))
    send.assert_awaited_once()


def test_duplicate_json_fields_are_not_a_routing_rejection(sleep):
    request = httpx.Request("POST", "https://example.invalid")
    response = httpx.Response(503, request=request, text=(
        '{"error":{"message":"upstream timeout"},"error":{"message":"' + NO_ROUTE + '"}}'
    ))
    send = AsyncMock(side_effect=httpx.HTTPStatusError("unavailable", request=request, response=response))
    with pytest.raises(provider_errors.ProviderOutcomeUnknown):
        asyncio.run(provider_errors.retry_api_request(send))
    send.assert_awaited_once()
    sleep.assert_not_awaited()


def test_http_date_retry_after_uses_provider_clock(sleep):
    error = http_error(429, "Wed, 21 Oct 2015 07:28:09 GMT")
    error.response.headers["Date"] = "Wed, 21 Oct 2015 07:28:00 GMT"
    assert asyncio.run(provider_errors.retry_api_request(AsyncMock(side_effect=[error, "ok"]))) == "ok"
    sleep.assert_awaited_once_with(9)


def test_cancellation_does_not_retry(sleep):
    request = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(provider_errors.retry_api_request(request))
    request.assert_awaited_once()
    sleep.assert_not_awaited()


@pytest.mark.parametrize("error", [
    *(http_error(code, sdk=True) for code in (408, 500, 501, 502, 503, 504, 507)),
    TimeoutError("deadline"),
    httpx.ReadTimeout("response lost"),
    httpx.WriteError("upload may be partial"),
    httpx.RemoteProtocolError("connection closed before response"),
    APITimeoutError(httpx.Request("POST", "https://example.com")),
])
def test_unconfirmed_generation_is_not_dispatched_again(error, sleep):
    request = AsyncMock(side_effect=error)
    with pytest.raises(provider_errors.ProviderOutcomeUnknown) as raised:
        asyncio.run(provider_errors.retry_api_request(request))
    assert raised.value.__cause__ is error
    request.assert_awaited_once()
    sleep.assert_not_awaited()


def test_sdk_connect_timeout_retries_only_with_typed_pre_dispatch_cause(sleep):
    http_request = httpx.Request("POST", "https://example.invalid")
    error = APITimeoutError(http_request)
    error.__cause__ = httpx.ConnectTimeout("before dispatch", request=http_request)
    request = AsyncMock(side_effect=[error, "ok"])
    assert asyncio.run(provider_errors.retry_api_request(request)) == "ok"
    assert request.await_count == 2


@pytest.mark.parametrize("body", [
    {"error": {"message": "upstream HTTP 524"}},
    {"error": "HTTP 524"},
    {"error": {"cause": {"code": 524}}},
    {"error": {"details": [{"usage": {"output_tokens": 100}}]}},
    {"choices": [{"message": {"content": "already generated"}}]},
    {"usage": {"total_tokens": 0, "input_tokens": 90}},
    {"error": {"status_code": 408}},
    {"usageMetadata": {"totalTokenCount": 54}},
])
def test_relay_rate_limit_with_usage_or_timeout_is_not_retried(sleep, body):
    request = httpx.Request("POST", "https://example.invalid")
    response = httpx.Response(429, request=request, json=body)
    send = AsyncMock(side_effect=APIStatusError("limited", response=response, body=body))
    with pytest.raises(provider_errors.ProviderOutcomeUnknown):
        asyncio.run(provider_errors.retry_api_request(send))
    send.assert_awaited_once()
    sleep.assert_not_awaited()


def test_text_relay_error_is_not_a_free_rejection(sleep):
    request = httpx.Request("POST", "https://example.invalid")
    response = httpx.Response(429, request=request, text="upstream HTTP 524")
    send = AsyncMock(side_effect=httpx.HTTPStatusError("limited", request=request, response=response))
    with pytest.raises(provider_errors.ProviderOutcomeUnknown):
        asyncio.run(provider_errors.retry_api_request(send))
    send.assert_awaited_once()
    sleep.assert_not_awaited()


@pytest.mark.parametrize("kind", ["rename", "usage", "upstream", "context", "unrelated", "lost"])
def test_token_limit_compatibility_preserves_tools_and_never_repeats_ambiguous_calls(kind):
    from worker.adapters.api_adapter import ApiAgent

    agent = ApiAgent("test", "https://example.invalid")
    params = {"max_tokens": 8192, "messages": [{"role": "user", "content": "game"}], "tools": [{"type": "function"}]}
    problem = {"code": "unsupported_parameter", "param": "max_tokens",
               "message": "Use max_completion_tokens instead of max_tokens"}
    body = {"error": problem}
    if kind == "usage":
        body["usage"] = {"total_tokens": 42}
    if kind == "upstream":
        body["error"]["cause"] = "upstream HTTP 524"
    if kind == "context":
        problem["message"] += " maximum context length"
    if kind == "unrelated":
        problem["param"] = "messages"
    response = httpx.Response(400, request=httpx.Request("POST", "https://example.invalid"), json=body)
    exc = APIStatusError("rejected", response=response, body=problem)
    send = AsyncMock(side_effect=[exc, httpx.ReadTimeout("lost") if kind == "lost" else "ok", "ok"])
    if kind == "rename":
        assert asyncio.run(agent._chat_request(send, params)) == "ok"
        assert asyncio.run(agent._chat_request(send, params)) == "ok"
        assert send.await_count == 3
        assert send.await_args_list[0] == call(**params)
        for request in send.await_args_list[1:]:
            assert request == call(max_completion_tokens=8192, messages=params["messages"], tools=params["tools"])
    else:
        error = provider_errors.ProviderOutcomeUnknown if kind in {"upstream", "usage", "lost"} else APIStatusError
        with pytest.raises(error):
            asyncio.run(provider_errors.retry_api_request(agent._chat_request, send, params))
        assert send.await_count == (2 if kind == "lost" else 1)


@pytest.mark.parametrize("reason", ["length", "content_filter"])
def test_partial_plan_is_not_approvable_and_usage_is_preserved(monkeypatch, reason):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from worker.adapters.api_adapter import ApiAgent

    agent = ApiAgent("test", "https://example.invalid")
    choice = SimpleNamespace(message=SimpleNamespace(content="A plan that appears complete but was cut off"), finish_reason=reason)
    send = AsyncMock(return_value=SimpleNamespace(choices=[choice], usage={"total_tokens": 129}))

    @asynccontextmanager
    async def session(timeout):
        yield send

    monkeypatch.setattr(agent, "_completion", session)
    result = asyncio.run(agent.complete_chat([]))
    assert result.status == "error" and result.tokens == 129
    send.assert_awaited_once()


def test_malformed_success_is_never_replayed(monkeypatch):
    from contextlib import asynccontextmanager
    from worker.adapters.api_adapter import ApiAgent

    send = AsyncMock(return_value="<html>private gateway response</html>")

    @asynccontextmanager
    async def completion(timeout):
        yield send

    agent = ApiAgent("test", "https://example.invalid/v1")
    monkeypatch.setattr(agent, "_completion", completion)
    with pytest.raises(provider_errors.ProviderOutcomeUnknown) as raised:
        asyncio.run(agent.complete_chat([{"role": "user", "content": "Test"}]))
    send.assert_awaited_once()
    assert "private" not in str(raised.value)

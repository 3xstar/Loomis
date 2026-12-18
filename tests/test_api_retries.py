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

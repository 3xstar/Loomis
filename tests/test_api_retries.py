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


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504])
def test_retries_transient_http_requests(status, sleep):
    request = AsyncMock(side_effect=[http_error(status, sdk=True)] * 3 + ["ok"])
    assert asyncio.run(provider_errors.retry_api_request(request)) == "ok"
    assert request.await_count == 4
    assert sleep.await_args_list == [call(2.5), call(4.5), call(8.5)]


@pytest.mark.parametrize("status", [400, 401, 403, 404, 501])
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
        http_error(429, "1"), http_error(503, "35"), http_error(502, "invalid"), "ok",
    ])
    assert asyncio.run(provider_errors.retry_api_request(request)) == "ok"
    assert sleep.await_args_list == [call(1), call(20), call(8.5)]


@pytest.mark.parametrize("error", [
    TimeoutError("timeout"),
    APITimeoutError(httpx.Request("POST", "https://example.com")),
    httpx.ConnectError("connection failed"),
])
def test_retries_network_errors_and_propagates_last_failure(error, sleep):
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

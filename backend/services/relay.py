"""HTTP transport for the shared Loomis relay."""

import asyncio

import httpx

from backend.settings import FROZEN, get_active_relay_urls, request_with_proxy_fallback, settings


class RelayUnavailable(httpx.RequestError):
    pass


RELAY_UNAVAILABLE = (
    "Сервис Loomis недоступен. Проверьте подключение и повторите попытку."
)


def relay_enabled() -> bool:
    return bool(FROZEN or settings.loomis_relay_url.strip() or settings.relay_secret.strip())


def telegram_relay_enabled() -> bool:
    return bool(relay_enabled()
                and (not settings.bot_token.strip() or not settings.relay_enable_bot_polling))


def private_telegram_relay_enabled() -> bool:
    """Only trusted, explicitly configured deployments use private bot operations."""
    return bool(settings.relay_secret.strip() and telegram_relay_enabled())


def relay_error_detail(error: Exception) -> str:
    if isinstance(error, httpx.HTTPStatusError):
        try:
            detail = error.response.json().get("detail")
        except (ValueError, AttributeError):
            detail = None
        return detail if isinstance(detail, str) else f"Relay HTTP {error.response.status_code}"
    return str(error) or f"Relay request failed ({type(error).__name__})"


def _invalid_relay_response(response: httpx.Response) -> bool:
    return response.status_code != 204 and "application/json" not in response.headers.get("content-type", "").lower()


def _retry_proxy(response: httpx.Response) -> bool:
    return response.status_code not in (401, 403, 503) and _invalid_relay_response(response)


async def relay_http_request(method: str, path: str, *, timeout: float, headers=None, **kwargs) -> httpx.Response:
    headers = {"ngrok-skip-browser-warning": "true", "tuna-skip-browser-warning": "true", **(headers or {})}
    request_timeout = httpx.Timeout(timeout, connect=min(timeout, 3.5))
    try:
        async with asyncio.timeout(timeout):
            return await _send(method.upper(), path, request_timeout, headers, kwargs)
    except TimeoutError as exc:
        raise RelayUnavailable(RELAY_UNAVAILABLE) from exc


async def _send(method, path, request_timeout, headers, kwargs):
    read_only = method in {"GET", "HEAD"}
    # Only profile sync can fail over after a 503. Some login GETs consume
    # single-use challenges. The explicit connectivity probe stays single-shot.
    retry_profile = method == "GET" and path == "desktop/profile" and not any(
        kwargs.get(key) for key in ("content", "data", "json", "files")
    )
    unavailable = None
    attempted = set()
    for refresh in (False, True):
        if refresh and (unavailable is not None or settings.loomis_relay_url.strip()):
            break
        for url in await get_active_relay_urls(refresh=refresh):
            if url in attempted:
                continue
            attempted.add(url)
            try:
                endpoint = httpx.URL(url)
                if endpoint.scheme != "https" and not (
                    endpoint.scheme == "http" and endpoint.host in {"localhost", "127.0.0.1", "::1", "loomis-relay"}
                ):
                    continue
                response = await request_with_proxy_fallback(
                    method, f"{url}/relay/{path}", timeout=request_timeout, retry_response=_retry_proxy if read_only else None,
                    headers=headers, **kwargs,
                )
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.InvalidURL):
                continue
            except (httpx.RequestError, OSError, ValueError) as exc:
                if not read_only:
                    raise RelayUnavailable(RELAY_UNAVAILABLE) from exc
                continue
            if response.status_code == 503:
                # The relay or its proxy can echo credentials in JSON or HTML.
                hints = {name: response.headers[name] for name in ("retry-after", "retry-after-ms")
                         if name in response.headers}
                unavailable = httpx.Response(503, json={"detail": RELAY_UNAVAILABLE}, headers=hints,
                                             request=httpx.Request(method, f"{url}/relay/{path}"))
                if retry_profile and not hints and "false" not in response.headers.get("x-should-retry", "").lower():
                    retry_profile = False
                    continue
                return unavailable
            if not _invalid_relay_response(response):
                return response
            if not read_only or response.status_code in (401, 403):
                raise RelayUnavailable(RELAY_UNAVAILABLE)
    if unavailable is not None:
        return unavailable
    raise RelayUnavailable(RELAY_UNAVAILABLE)


async def relay_request(path: str, body: dict) -> dict:
    headers = {}
    if secret := settings.relay_secret.strip():
        headers["Authorization"] = f"Bearer {secret}"
    response = await relay_http_request("POST", path, timeout=45, json=body, headers=headers)
    response.raise_for_status()
    try:
        data = response.json()
        if isinstance(data, dict):
            return data
    except ValueError:
        pass
    raise RelayUnavailable(RELAY_UNAVAILABLE)

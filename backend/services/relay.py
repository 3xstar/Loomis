"""HTTP transport for the shared Loomis relay."""

import httpx

from backend.settings import FROZEN, get_active_relay_url, invalidate_relay_url, settings


def relay_enabled() -> bool:
    return bool(FROZEN or settings.loomis_relay_url.strip() or settings.relay_secret.strip())


def telegram_relay_enabled() -> bool:
    return bool(relay_enabled()
                and (not settings.bot_token.strip() or not settings.relay_enable_bot_polling))


def relay_error_detail(error: Exception) -> str:
    if isinstance(error, httpx.HTTPStatusError):
        try:
            detail = error.response.json().get("detail")
        except (ValueError, AttributeError):
            detail = None
        return detail if isinstance(detail, str) else f"Relay HTTP {error.response.status_code}"
    return str(error) or f"Relay request failed ({type(error).__name__})"


async def relay_request(path: str, body: dict) -> dict:
    url = await get_active_relay_url()
    headers = {"ngrok-skip-browser-warning": "true", "tuna-skip-browser-warning": "true"}
    if secret := settings.relay_secret.strip():
        headers["Authorization"] = f"Bearer {secret}"
    for trust_env in (True, False):
        try:
            async with httpx.AsyncClient(timeout=45, trust_env=trust_env) as client:
                response = await client.post(f"{url}/relay/{path}", json=body, headers=headers)
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("Unexpected relay response")
            return data
        except httpx.HTTPStatusError as exc:
            if (not trust_env or exc.response.status_code not in {404, 502, 503, 504, 530}
                    or "application/json" in exc.response.headers.get("content-type", "")):
                raise
            invalidate_relay_url(url)
            url = await get_active_relay_url(refresh=True)
        except (httpx.RequestError, ValueError):
            if not trust_env:
                raise

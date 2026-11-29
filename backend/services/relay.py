"""HTTP transport for the shared Loomis relay."""

import httpx

from backend.settings import get_active_relay_url, invalidate_relay_url, settings


def telegram_relay_enabled() -> bool:
    return bool((settings.loomis_relay_url.strip() or settings.relay_secret.strip())
                and not settings.bot_token.strip())


async def relay_request(path: str, body: dict) -> dict:
    async with httpx.AsyncClient(timeout=45, trust_env=False) as client:
        for attempt in range(2):
            url = await get_active_relay_url(refresh=bool(attempt))
            try:
                response = await client.post(
                    f"{url}/relay/{path}",
                    json=body,
                    headers={
                        "Authorization": f"Bearer {settings.relay_secret.strip()}",
                        "ngrok-skip-browser-warning": "true",
                    },
                )
                response.raise_for_status()
                return response.json()
            except httpx.HTTPStatusError as exc:
                if (exc.response.status_code not in {502, 503, 504, 530}
                        or "application/json" in exc.response.headers.get("content-type", "")):
                    raise
                invalidate_relay_url(url)
                if attempt:
                    raise
            except (httpx.RequestError, ValueError):
                invalidate_relay_url(url)
                if attempt:
                    raise

"""HTTP transport for the shared Loomis relay."""

import httpx

from backend.settings import settings


def telegram_relay_enabled() -> bool:
    return bool(settings.loomis_relay_url.strip() and not settings.bot_token.strip())


async def relay_request(path: str, body: dict) -> dict:
    async with httpx.AsyncClient(timeout=45, trust_env=False) as client:
        response = await client.post(
            f"{settings.loomis_relay_url.strip().rstrip('/')}/relay/{path}",
            json=body,
            headers={"Authorization": f"Bearer {settings.relay_secret}"},
        )
        response.raise_for_status()
        return response.json()

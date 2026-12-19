import asyncio

import httpx

from backend.main import app


def test_tour_mime_types_do_not_depend_on_windows_registry(monkeypatch):
    monkeypatch.setattr("starlette.responses.guess_type", lambda path: (None, None))

    async def verify():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://loomis") as client:
            poster = await client.get("/static/tour/ru-1.webp")
            assert poster.status_code == 200
            assert poster.headers["content-type"] == "image/webp"
            movie = await client.get("/static/tour/en-1.webm", headers={"Range": "bytes=0-15"})
            assert movie.status_code == 206
            assert movie.headers["content-type"] == "video/webm"
            assert len(movie.content) == 16

    asyncio.run(verify())

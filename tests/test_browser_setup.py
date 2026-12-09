import asyncio
from unittest.mock import AsyncMock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from scripts import browser_setup


def test_setup_protects_form_and_accepts_matching_origin(monkeypatch):
    async def verify():
        setup = browser_setup.Setup()
        setup.authorize = AsyncMock()
        app = web.Application(middlewares=[browser_setup.shield])
        app.on_response_prepare.append(browser_setup.secure_headers)
        path = f"/{setup.key}/"
        app.router.add_route("*", path, setup.index)

        async with TestClient(TestServer(app)) as client:
            monkeypatch.setattr(browser_setup, "PORT", client.server.port)
            origin = f"http://127.0.0.1:{client.server.port}"
            response = await client.get(path)
            assert response.headers["Cache-Control"] == "no-store"
            assert "BotFather token" in await response.text()
            response = await client.get("/")
            assert response.status == 404
            response = await client.post(path, headers={"Origin": "https://example.com"})
            assert response.status == 403
            response = await client.post(path, headers={"Origin": origin}, allow_redirects=False, data={
                "api_id": "123456", "api_hash": "a" * 32, "bot_token": "12345:" + "x" * 35,
            })
            assert response.status == 303
            await setup.task
            setup.authorize.assert_awaited_once()

    asyncio.run(verify())

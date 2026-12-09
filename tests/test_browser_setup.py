import asyncio
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from dotenv import dotenv_values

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


def test_browser_setup_refuses_owner_change_and_accepts_relogin(tmp_path, monkeypatch):
    monkeypatch.setattr(browser_setup, "ROOT", tmp_path)
    (tmp_path / "sessions").mkdir()
    env = tmp_path / ".env"
    env.write_text("OWNER_ID=111\n")
    candidate = tmp_path / "candidate.session"
    candidate.write_text("authorized")

    setup = browser_setup.Setup()
    with pytest.raises(ValueError, match="configured Telegram owner"):
        setup.save(candidate, 222)
    assert not setup.destination.exists()
    assert env.read_text() == "OWNER_ID=111\n"

    setup.save(candidate, 111)
    assert setup.destination.read_text() == "authorized"
    assert dotenv_values(env)["OWNER_ID"] == "111"


def test_browser_setup_keeps_reserved_reader_identity(tmp_path, monkeypatch):
    monkeypatch.setattr(browser_setup, "ROOT", tmp_path)
    (tmp_path / "sessions").mkdir()
    (tmp_path / ".env").write_text("OWNER_ID=111\n")
    identity = tmp_path / "sessions/reader2.reader-id"
    identity.write_text("222\n")
    candidate = tmp_path / "candidate.session"
    candidate.write_text("authorized")

    setup = browser_setup.Setup("reader2")
    with pytest.raises(ValueError, match="saved identity"):
        setup.save(candidate, 333)
    assert not setup.destination.exists()
    setup.save(candidate, 222)
    assert setup.destination.read_text() == "authorized"
    assert identity.read_text() == "222\n"

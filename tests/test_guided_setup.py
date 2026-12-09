import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

from dotenv import dotenv_values
from scripts import login


def test_guided_setup_connects_three_and_can_verify_again(tmp_path, monkeypatch, capsys):
    for name in ("data", "sessions", "backups"):
        (tmp_path / name).mkdir()
    env = tmp_path / ".env"
    env.write_text("BOT_TOKEN=123456:placeholder\nAPI_ID=123\nAPI_HASH=" + "a" * 32
                   + "\nOWNER_ID=\nAPP_UID=1001\n")

    class FakeBot:
        def __init__(self, _token):
            self.get_me = AsyncMock()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

    ids = iter([1, 2, 3])

    async def account(path, _settings, *, login=False, qr=False):
        if login:
            path.write_text(str(next(ids)))
        return int(path.read_text())

    monkeypatch.setattr(login, "Bot", FakeBot)
    monkeypatch.setattr(login, "account", account)
    assert asyncio.run(login.setup(tmp_path))
    assert dotenv_values(env)["OWNER_ID"] == "1"
    assert dotenv_values(env)["APP_UID"] == "1001"
    assert all((tmp_path / "sessions" / f"{stem}.session").is_file() for _, stem in login.SLOTS)
    assert asyncio.run(login.setup(tmp_path, check=True))
    assert capsys.readouterr().out.count("3/3 connected") == 2

    (tmp_path / "sessions" / "reader3.session").write_text("1")
    assert not asyncio.run(login.setup(tmp_path, check=True))
    assert "2/3 connected" in capsys.readouterr().out
    assert asyncio.run(login.setup(tmp_path, check=True, accounts=1))
    assert "1/1 connected" in capsys.readouterr().out

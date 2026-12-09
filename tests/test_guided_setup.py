import asyncio
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

from dotenv import dotenv_values
from scripts import login


class FakeBot:
    def __init__(self, _token):
        self.get_me = AsyncMock()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass


def setup_directory(tmp_path, owner=""):
    for name in ("data", "sessions", "backups"):
        (tmp_path / name).mkdir()
    env = tmp_path / ".env"
    env.write_text("BOT_TOKEN=123456:placeholder\nAPI_ID=123\nAPI_HASH=" + "a" * 32
                   + f"\nOWNER_ID={owner}\nAPP_UID=1001\n")
    return env


def test_guided_setup_connects_three_and_can_verify_again(tmp_path, monkeypatch, capsys):
    env = setup_directory(tmp_path)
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


def test_setup_cannot_replace_configured_owner_when_session_is_missing(tmp_path, monkeypatch, capsys):
    env = setup_directory(tmp_path, owner="111")
    initial = env.read_bytes()
    ids = iter([222, 111])

    async def account(path, _settings, *, login=False, qr=False):
        assert login
        account_id = next(ids)
        path.write_text(str(account_id))
        return account_id

    monkeypatch.setattr(login, "Bot", FakeBot)
    monkeypatch.setattr(login, "account", account)
    assert not asyncio.run(login.setup(tmp_path, accounts=1))
    assert not (tmp_path / "sessions/indexer.session").exists()
    assert env.read_bytes() == initial
    assert "configured owner" in capsys.readouterr().out

    assert asyncio.run(login.setup(tmp_path, accounts=1))
    assert (tmp_path / "sessions/indexer.session").read_text() == "111"
    assert dotenv_values(env)["OWNER_ID"] == "111"


def test_setup_reuses_saved_reader_identity(tmp_path, monkeypatch, capsys):
    setup_directory(tmp_path, owner="111")
    (tmp_path / "sessions/indexer.session").write_text("111")
    reservation = tmp_path / "sessions/reader2.reader-id"
    reservation.write_text("222\n")
    ids = iter([333, 222])

    async def account(path, _settings, *, login=False, qr=False):
        if login:
            path.write_text(str(next(ids)))
        return int(path.read_text())

    monkeypatch.setattr(login, "Bot", FakeBot)
    monkeypatch.setattr(login, "account", account)
    assert not asyncio.run(login.setup(tmp_path, accounts=2))
    assert not (tmp_path / "sessions/reader2.session").exists()
    assert reservation.read_text() == "222\n"
    assert "saved reader account" in capsys.readouterr().out
    assert asyncio.run(login.setup(tmp_path, accounts=2))
    assert (tmp_path / "sessions/reader2.session").read_text() == "222"


def test_setup_shell_keeps_checkouts_from_sharing_a_compose_project(tmp_path):
    docker = tmp_path / "docker"
    docker.write_text("""#!/bin/sh
printf '%s\n' "$*" >> calls
case "$1 $2" in
    'compose ps') if [ "$3" = --all ] && [ -n "${FOREIGN_CHECKOUT:-}" ]; then echo fixture-id; fi ;;
    'inspect --format') printf '%s\n' "$FOREIGN_CHECKOUT" ;;
esac
exit 0
""")
    docker.chmod(0o700)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    env.pop("COMPOSE_PROJECT_NAME", None)
    project_names = []
    for name in ("checkout one", "checkout two"):
        checkout = tmp_path / name
        checkout.mkdir()
        shutil.copy2(Path("setup.sh"), checkout)
        (checkout / ".env.example").write_text("OWNER_ID=\n")
        result = subprocess.run([checkout / "setup.sh"], env=env, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        project_names.append(dotenv_values(checkout / ".env")["COMPOSE_PROJECT_NAME"])
    assert project_names[0] != project_names[1]

    checkout = tmp_path / "checkout one"
    (checkout / "calls").write_text("")
    result = subprocess.run([checkout / "setup.sh", "--check"], capture_output=True, text=True,
                            env={**env, "FOREIGN_CHECKOUT": str(tmp_path / "checkout two")})
    assert result.returncode == 1
    assert "different checkout" in result.stderr
    assert "compose stop" not in result.stderr
    commands = (checkout / "calls").read_text()
    assert "compose run" not in commands and "compose up" not in commands

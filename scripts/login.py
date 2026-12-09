"""Guided terminal onboarding for Telegram File Search."""
import argparse
import asyncio
import fcntl
import os
import re
from getpass import getpass
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

import qrcode
from aiogram import Bot
from dotenv import dotenv_values
from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError

SLOTS = (("primary", "indexer"), ("reader2", "reader2"), ("reader3", "reader3"))
CREDENTIALS = {
    "BOT_TOKEN": ("BotFather token", r"[0-9]+:[A-Za-z0-9_-]+"),
    "API_ID": ("Telegram API ID", r"[1-9][0-9]*"),
    "API_HASH": ("Telegram API hash", r"[a-fA-F0-9]{32}"),
}


def save_config(path, values):
    """Update only setup fields in a private file, then replace atomically."""
    content = path.read_text().splitlines() if path.exists() else []
    # Remove duplicate assignments so Compose and dotenv read the same value.
    lines = [line for line in content
             if not (match := re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z_0-9]*)\s*=", line))
             or match[1] not in values]
    lines.extend(f"{key}={value}" for key, value in values.items())
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
        staged = Path(handle.name)
        handle.write("\n".join(lines) + "\n")
    try:
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


def remember_reader(path, account_id):
    """Reserve a reader slot for the same account on later re-login."""
    expected = str(account_id)
    if path.exists():
        if path.read_text().strip() != expected:
            raise ValueError("The account differs from this reader's saved identity.")
        return
    with NamedTemporaryFile(mode="w", dir=path.parent) as staged:
        staged.write(f"{expected}\n")
        staged.flush()
        os.link(staged.name, path)


async def account(session, settings, *, login=False, qr=False):
    client = TelegramClient(str(session), int(settings["API_ID"]), settings["API_HASH"],
                            receive_updates=login and qr, flood_sleep_threshold=0)
    try:
        if login and qr:
            await asyncio.wait_for(client.connect(), 15)
            code = await client.qr_login()
            print("Scan with Telegram Settings → Devices → Link Desktop Device.", flush=True)
            image = qrcode.QRCode(border=2)
            image.add_data(code.url)
            image.print_ascii(invert=True)
            try:
                await code.wait(timeout=60)
            except SessionPasswordNeededError:
                await client.sign_in(password=getpass("Telegram 2FA password: "))
        elif login:
            await client.start(phone=lambda: getpass("Phone number: "),
                               code_callback=lambda: getpass("Telegram login code: "),
                               password=lambda: getpass("Telegram 2FA password (if enabled): "))
        else:
            await asyncio.wait_for(client.connect(), 15)
        me = await asyncio.wait_for(client.get_me(), 15)
        if not me or me.bot:
            raise ValueError("An authorized Telegram user is required.")
        return me.id
    finally:
        await client.disconnect()


async def setup(root, *, check=False, qr=False, accounts=3):
    env_file = root / ".env"
    sessions = root / "sessions"
    for name in ("data", "sessions", "backups"):
        if not (root / name).is_dir() or not os.access(root / name, os.R_OK | os.W_OK | os.X_OK):
            raise ValueError(f"Storage is missing or not writable: {name}/.")
    if not check and (not os.access(root, os.W_OK) or not os.access(env_file, os.W_OK)):
        raise ValueError("The setup container needs write access to the project directory and .env.")
    settings = dotenv_values(env_file)
    for key, (label, pattern) in CREDENTIALS.items():
        value = settings.get(key) or ""
        if not re.fullmatch(pattern, value) and not check:
            value = getpass(f"{label}: ").strip()
        if not re.fullmatch(pattern, value):
            raise ValueError(f"Missing or invalid {key}.")
        settings[key] = value
    async with Bot(settings["BOT_TOKEN"]) as bot:
        await asyncio.wait_for(bot.get_me(), 15)
    print("Bot token verified.", flush=True)

    connected = {}
    seen = set()
    credentials = {key: settings[key] for key in CREDENTIALS}
    slots = SLOTS[:accounts]
    reader_ids = {alias: sessions / f"{stem}.reader-id" for alias, stem in SLOTS if alias != "primary"}
    expected_ids = {alias: path.read_text().strip() for alias, path in reader_ids.items() if path.exists()}
    expected_ids["primary"] = settings.get("OWNER_ID")

    def check_identity(alias, account_id):
        identity = str(account_id)
        if expected_ids.get(alias) not in (None, "", identity):
            slot = "configured owner" if alias == "primary" else "saved reader account"
            print(f"{alias}: sign in with the {slot}.", flush=True)
            return False
        if account_id in seen or any(other != alias and value == identity for other, value in expected_ids.items()):
            print(f"{alias}: this Telegram account is already assigned to another slot.", flush=True)
            return False
        return True

    for alias, stem in slots:
        path = sessions / f"{stem}.session"
        if not path.exists():
            continue
        try:
            account_id = await account(path, settings)
            if not check_identity(alias, account_id):
                continue
            if not check and alias in reader_ids:
                remember_reader(reader_ids[alias], account_id)
            connected[alias] = account_id
            seen.add(account_id)
            print(f"{alias}: connected", flush=True)
        except Exception as error:
            print(f"{alias}: check failed ({type(error).__name__})", flush=True)
    if not check and "primary" in connected:
        save_config(env_file, {**credentials, "OWNER_ID": connected["primary"]})
    for alias, stem in slots:
        path = sessions / f"{stem}.session"
        if alias in connected or path.exists():
            continue
        if check:
            print(f"{alias}: not connected", flush=True)
            continue
        if alias != "primary" and "primary" not in connected:
            break
        print(f"Connect {alias}. Use a different Telegram account for each slot.", flush=True)
        with TemporaryDirectory(dir=sessions) as directory:
            candidate = Path(directory) / "login.session"
            account_id = await account(candidate, settings, login=True, qr=qr)
            if not check_identity(alias, account_id):
                break
            if alias in reader_ids:
                remember_reader(reader_ids[alias], account_id)
            os.link(candidate, path)
        seen.add(account_id)
        connected[alias] = account_id
        print(f"{alias}: connected", flush=True)
        if alias == "primary":
            save_config(env_file, {**credentials, "OWNER_ID": account_id})
    count = len(connected)
    print(f"{count}/{accounts} connected", flush=True)
    if check and not settings.get("OWNER_ID"):
        print("OWNER_ID is missing. Run setup to save the primary identity.", flush=True)
        return False
    return count == accounts


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--setup", action="store_true")
    mode.add_argument("--qr", action="store_true")
    mode.add_argument("--check", action="store_true")
    parser.add_argument("--accounts", type=int, choices=(1, 2, 3), default=3)
    parser.add_argument("--root", type=Path, default=Path("/setup"))
    args = parser.parse_args()
    try:
        if not (args.setup or args.check or args.qr):
            settings = {**dotenv_values(".env"), **os.environ}
            Path("sessions").mkdir(mode=0o700, exist_ok=True)
            account_id = asyncio.run(account(Path("sessions/indexer"), settings, login=True))
            print(f"Authenticated. Set OWNER_ID={account_id} in .env.")
            return
        if not (args.root / "sessions").is_dir():
            raise ValueError("Storage is missing or not writable: sessions/.")
        with (args.root / "sessions/.setup.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            complete = asyncio.run(setup(args.root, check=args.check, qr=args.qr, accounts=args.accounts))
    except ValueError as error:
        # Never print provider exceptions, which can include a bot token.
        message = str(error) if args.root.exists() and str(error).startswith(
            ("Storage ", "The setup container ", "Missing or invalid ")) else type(error).__name__
        parser.exit(1, f"Setup failed: {message}\n")
    except Exception as error:
        parser.exit(1, f"Setup failed: {type(error).__name__}\n")
    if not complete:
        parser.exit(1, "Setup is incomplete. Check the reader statuses and OWNER_ID above.\n")


if __name__ == "__main__":
    main()

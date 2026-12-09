import asyncio
import os
from getpass import getpass
from pathlib import Path

from dotenv import dotenv_values
from telethon import TelegramClient


if __name__ == "__main__":
    # Start explicitly so that phone and codes are entered with terminal echo disabled.
    async def login():
        os.umask(0o077)
        settings = {**dotenv_values(".env"), **os.environ}
        Path("sessions").mkdir(mode=0o700, exist_ok=True)
        client = TelegramClient("sessions/indexer", int(settings["API_ID"]), settings["API_HASH"],
                                receive_updates=False)
        try:
            await client.start(phone=lambda: getpass("Phone number: "),
                               code_callback=lambda: getpass("Telegram login code: "),
                               password=lambda: getpass("Telegram 2FA password: "))
            me = await client.get_me()
            if me.bot:
                raise RuntimeError("User session required")
            print(f"Authenticated. Set OWNER_ID={me.id} in .env.")
        finally:
            await client.disconnect()

    try:
        asyncio.run(login())
    except Exception as exc:
        print(f"Login failed: {type(exc).__name__}")
        raise SystemExit(1) from None

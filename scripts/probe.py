"""Live public, unjoined MTProto check. Run with the indexer service stopped."""
import argparse
import asyncio
import json
import os
import tempfile
from pathlib import Path

from telethon import TelegramClient, errors, functions, types, utils

from app.config import Settings
from app.database import Database
from app.discovery.telegram import Telegram, attachment


async def run(names):
    os.umask(0o077)
    settings = Settings()
    with tempfile.TemporaryDirectory() as directory:
        db = Database(Path(directory) / "probe.sqlite")
        client = TelegramClient(str(settings.session_dir / "indexer"), settings.api_id,
                                settings.api_hash.get_secret_value(), receive_updates=False,
                                flood_sleep_threshold=0, request_retries=0)
        await client.connect()
        try:
            me = await client.get_me()
            if not me or me.bot or me.id != settings.owner_id:
                raise RuntimeError("Dedicated user session is required")
            telegram = Telegram(client, db, settings.tg_delay)
            for name in names:
                chat = await telegram.resolve(name.lstrip("@"))
                if not chat or not chat.left:
                    print(json.dumps({"username": name, "status": "not a verified public unjoined source"}))
                    continue
                peer = utils.get_input_peer(chat)
                history = await telegram.call(functions.messages.GetHistoryRequest(peer, 0, None, 0, 10, 0, 0, 0))
                documents = await telegram.call(functions.messages.SearchRequest(
                    peer, "", types.InputMessagesFilterDocument(), None, None, 0, 0, 50, 0, 0, 0))
                rows = [attachment(chat, message) for message in documents.messages]
                rows = [row for row in rows if row]
                print(json.dumps({"username": chat.username, "group": bool(chat.megagroup), "unjoined": True,
                                  "history_rows": len(history.messages), "model_or_archive": len(rows),
                                  "stl": sum(row[3] == "stl" for row in rows),
                                  "captionless": [row[1] for row in rows if not row[6]][:3]}))
        except errors.FloodWaitError as exc:
            print(json.dumps({"flood_wait_seconds": exc.seconds}))
            raise SystemExit(2) from None
        finally:
            await client.disconnect()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("usernames", nargs="+")
    asyncio.run(run(parser.parse_args().usernames[:8]))

import asyncio
import logging
import os
import time
from pathlib import Path

from aiogram import Bot, Dispatcher
from telethon import TelegramClient

from app.bot import OwnerOnly, UI
from app.config import Settings
from app.database import Database
from app.discovery.telegram import Telegram
from app.discovery.tgdirectory import Directory
from app.inventory import Inventory
from app.jobs import Jobs
from app.storage import StorageGuard
from scripts.backup import backup


async def maintenance(settings, db, storage):
    while True:
        try:
            db.prune(time.time())
            await asyncio.to_thread(backup, settings.data_dir / "index.sqlite", settings.backup_dir, guard=storage)
        except Exception as exc:
            logging.warning("Maintenance failed: %s", type(exc).__name__)
        await asyncio.sleep(3600)


async def open_readers(settings, db):
    readers = {}
    seen = set()
    for alias, stem in (("primary", "indexer"), ("reader2", "reader2"), ("reader3", "reader3")):
        path = settings.session_dir / stem
        if not path.with_suffix(".session").is_file():
            continue
        client = TelegramClient(str(path), settings.api_id, settings.api_hash.get_secret_value(),
                                receive_updates=False, flood_sleep_threshold=0, request_retries=0)
        client.session.save_entities = False
        try:
            await asyncio.wait_for(client.connect(), 15)
            account = await asyncio.wait_for(client.get_me(), 15)
            if not account or account.bot or account.id in seen:
                raise RuntimeError("Reader session is invalid or duplicated")
            if alias == "primary" and account.id != settings.owner_id:
                raise RuntimeError("Primary reader does not match the existing owner")
        except Exception as exc:
            logging.warning("Telegram reader %s unavailable: %s", alias, type(exc).__name__)
            await client.disconnect()
            continue
        readers[alias] = Telegram(client, db, settings.tg_delay, reader=alias)
        readers[alias].account_id = account.id
        readers[alias].account_label = f"@{account.username}" if account.username else (account.first_name or alias)
        seen.add(account.id)
    return readers


async def main():
    os.umask(0o077)
    settings = Settings()
    storage = StorageGuard(settings.data_dir, settings.session_dir, settings.backup_dir,
                           limit_bytes=settings.storage_limit_bytes, reserve_bytes=settings.storage_reserve_bytes,
                           backup_budget_bytes=settings.backup_budget_bytes)
    db = Database(settings.data_dir / "index.sqlite", storage=storage)
    bot = Bot(settings.bot_token.get_secret_value())
    readers = {}
    heartbeat = Path("/tmp/telegram-file-search.heartbeat")
    try:
        readers = await open_readers(settings, db)
        db.hide_disconnected_private_readers(readers)
        await bot.get_me()
        ui = UI(bot, db, settings)
        dispatcher = Dispatcher()
        dispatcher.update.outer_middleware(OwnerOnly(settings.owner_id, settings.public_search_user_id))
        dispatcher.include_router(ui.router)
        network_lock = asyncio.Lock()
        allowed = {}
        for row in db.read("SELECT chat,reader FROM private_grants"):
            allowed.setdefault(row["chat"], set()).add(row["reader"])
        ui.inventory = Inventory(db, readers, settings.inventory_interval_seconds, allowed,
                                 network_lock=network_lock, storage=lambda: not storage.usage().blocked)
        ui.jobs = Jobs(db, next(iter(readers.values()), None),
                       Directory(db) if settings.directory_enabled else None, settings, ui.notify,
                       network_lock=network_lock)

        async def pulse():
            while True:
                heartbeat.write_text(str(time.time()))
                await asyncio.sleep(10)

        tasks = [asyncio.create_task(task) for task in (
            ui.jobs.run(), maintenance(settings, db, storage), ui.jobs.schedule_watches(),
            ui.inventory.run(), pulse(),
            dispatcher.start_polling(bot, allowed_updates=["message", "callback_query"],
                                     handle_as_tasks=False, close_bot_session=False),
        )]
        try:
            finished, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in finished:
                task.result()
                if task is not tasks[-1]:
                    raise RuntimeError("Background task stopped unexpectedly")
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        heartbeat.unlink(missing_ok=True)
        await bot.session.close()
        for reader in readers.values():
            await reader.client.disconnect()
        db.conn.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    # Keep exception bodies and URL-bearing request logs out of service logs.
    logging.getLogger("aiogram").setLevel(logging.CRITICAL)
    logging.getLogger("telethon").setLevel(logging.CRITICAL)
    try:
        asyncio.run(main())
    except Exception as exc:
        logging.error("Startup or runtime failed: %s", type(exc).__name__)
        raise SystemExit(1) from None

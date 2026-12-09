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


def log_failure(level, stage, error):
    location = "unknown location"
    local = None
    trace = error.__traceback__
    while trace is not None:
        frame = trace.tb_frame
        module = frame.f_globals.get("__name__", "<unknown module>")
        location = f"{module}.{frame.f_code.co_name}:{trace.tb_lineno}"
        if module == "__main__" or module.startswith("app."):
            local = location
        trace = trace.tb_next
    if local and local != location:
        location += f" (from {local})"
    logging.log(level, "%s failed: %s at %s", stage, type(error).__name__, location)


async def maintenance(settings, db, storage):
    while True:
        try:
            db.prune(time.time())
            await asyncio.to_thread(backup, settings.data_dir / "index.sqlite", settings.backup_dir, guard=storage)
        except Exception as exc:
            logging.warning("Maintenance failed: %s", type(exc).__name__)
        await asyncio.sleep(3600)


async def disconnect_reader(alias, client):
    try:
        await client.disconnect()
    except Exception as exc:
        log_failure(logging.WARNING, f"Telegram reader {alias} cleanup", exc)


async def open_readers(settings, db, readers):
    seen = set()
    for alias, stem in (("primary", "indexer"), ("reader2", "reader2"), ("reader3", "reader3")):
        path = settings.session_dir / stem
        if not path.with_suffix(".session").is_file():
            continue
        client = None
        try:
            client = TelegramClient(str(path), settings.api_id, settings.api_hash.get_secret_value(),
                                    receive_updates=False, flood_sleep_threshold=0, request_retries=0)
            client.session.save_entities = False
            await asyncio.wait_for(client.connect(), 15)
            account = await asyncio.wait_for(client.get_me(), 15)
            if not account or account.bot or account.id in seen:
                raise RuntimeError("Reader session is invalid or duplicated")
            if alias == "primary" and account.id != settings.owner_id:
                raise RuntimeError("Primary reader does not match the existing owner")
            reader = Telegram(client, db, settings.tg_delay, reader=alias)
            reader.account_id = account.id
            reader.account_label = f"@{account.username}" if account.username else (account.first_name or alias)
            readers[alias] = reader
            seen.add(account.id)
        except Exception as exc:
            log_failure(logging.WARNING, f"Telegram reader {alias} startup", exc)
        finally:
            if client is not None and alias not in readers:
                await disconnect_reader(alias, client)


async def main():
    os.umask(0o077)
    stage = "Configuration"
    db = bot = None
    readers = {}
    heartbeat = Path("/tmp/telegram-file-search.heartbeat")
    try:
        settings = Settings()
        stage = "Storage startup"
        storage = StorageGuard(settings.data_dir, settings.session_dir, settings.backup_dir,
                               limit_bytes=settings.storage_limit_bytes, reserve_bytes=settings.storage_reserve_bytes,
                               backup_budget_bytes=settings.backup_budget_bytes)
        db = Database(settings.data_dir / "index.sqlite", storage=storage)
        stage = "Telegram reader startup"
        await open_readers(settings, db, readers)
        db.hide_disconnected_private_readers(readers)
        stage = "Telegram bot startup"
        bot = Bot(settings.bot_token.get_secret_value())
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
                                 network_lock=network_lock, storage=lambda: not storage.usage().blocked,
                                 live_priority_chats=settings.live_priority_chats)
        ui.jobs = Jobs(db, readers,
                       Directory(db) if settings.directory_enabled else None, settings, ui.notify,
                       network_lock=network_lock)

        async def pulse():
            while True:
                heartbeat.write_text(str(time.time()))
                await asyncio.sleep(10)

        tasks = [asyncio.create_task(task, name=name) for name, task in (
            ("Search jobs", ui.jobs.run()),
            ("Index maintenance", maintenance(settings, db, storage)),
            ("Saved search scheduler", ui.jobs.schedule_watches()),
            ("Telegram inventory", ui.inventory.run()),
            ("Heartbeat", pulse()),
            ("Telegram bot polling", dispatcher.start_polling(
                bot, allowed_updates=["message", "callback_query"],
                handle_as_tasks=False, close_bot_session=False,
            )),
        )]
        polling = tasks[-1]
        try:
            stage = "Worker supervision"
            finished, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in finished:
                stage = task.get_name()
                task.result()
                if task is not polling:
                    raise RuntimeError("Background task stopped unexpectedly")
        finally:
            for task in tasks[:-1]:
                task.cancel()
            if not polling.done():
                try:
                    # Let aiogram cancel its own polling task before closing the session.
                    await asyncio.wait_for(dispatcher.stop_polling(), timeout=5)
                except (RuntimeError, TimeoutError) as exc:
                    log_failure(logging.WARNING, "Telegram bot polling cleanup", exc)
                finally:
                    polling.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    except Exception as exc:
        log_failure(logging.ERROR, stage, exc)
        return 1
    finally:
        try:
            heartbeat.unlink(missing_ok=True)
        except OSError as exc:
            log_failure(logging.WARNING, "Heartbeat cleanup", exc)
        try:
            if bot is not None:
                await bot.session.close()
        finally:
            for alias, reader in readers.items():
                await disconnect_reader(alias, reader.client)
            if db is not None:
                db.conn.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    # Keep exception bodies and URL-bearing request logs out of service logs.
    logging.getLogger("aiogram").setLevel(logging.CRITICAL)
    logging.getLogger("telethon").setLevel(logging.CRITICAL)
    try:
        raise SystemExit(asyncio.run(main()))
    except Exception as exc:
        log_failure(logging.ERROR, "SearchBot shutdown", exc)
        raise SystemExit(1) from None

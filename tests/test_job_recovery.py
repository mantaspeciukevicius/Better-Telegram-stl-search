import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telethon import errors

from app.database import Database
from app.jobs import Jobs


def test_floodwait_persists_paused_job_and_resumes(tmp_path):
    async def verify():
        db = Database(tmp_path / "jobs.sqlite")
        notify = AsyncMock()
        jobs = Jobs(db, None, None, SimpleNamespace(), notify)
        job_id = jobs.queue("index", "@example")
        progress = {"completed": ["first_source"]}
        db.job_progress(job_id, progress)
        jobs.execute = AsyncMock(side_effect=[errors.FloodWaitError(None, capture=60), {"errors": []}])
        worker = asyncio.create_task(jobs.run())
        try:
            for _ in range(100):
                row = db.read("SELECT * FROM jobs WHERE id=?", (job_id,))[0]
                if row["state"] == "paused":
                    break
                await asyncio.sleep(.005)
            assert row["state"] == "paused" and row["retry_at"] > time.time()
            assert json.loads(row["progress"]) == progress
            notify.assert_not_awaited()
            db.write("UPDATE jobs SET retry_at=0 WHERE id=?", (job_id,))
            jobs.wake.set()
            for _ in range(100):
                if db.read("SELECT state FROM jobs WHERE id=?", (job_id,))[0][0] == "done":
                    break
                await asyncio.sleep(.005)
            assert db.read("SELECT state FROM jobs WHERE id=?", (job_id,))[0][0] == "done"
            notify.assert_awaited_once()
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(verify())


def test_private_search_keeps_query_out_of_external_discovery(tmp_path):
    db = Database(tmp_path / "privacy.sqlite")
    directory = SimpleNamespace(lookup=AsyncMock())
    telegram = SimpleNamespace(keywords=AsyncMock())
    jobs = Jobs(db, telegram, directory, SimpleNamespace(), AsyncMock())
    job_id = jobs.queue("deepstl", "sensitive keyword", "private")
    job = db.read("SELECT * FROM jobs WHERE id=?", (job_id,))[0]
    assert asyncio.run(jobs.execute(job))["indexed_only"]
    directory.lookup.assert_not_awaited()
    telegram.keywords.assert_not_awaited()

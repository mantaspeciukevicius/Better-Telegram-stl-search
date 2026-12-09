import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import errors

from app.database import Database
from app.jobs import Jobs


def reader(alias, *, joined=False):
    chat = SimpleNamespace(id=50, username="test_models", title="Test Models",
                           megagroup=True, left=not joined)
    return SimpleNamespace(
        reader=alias,
        provider=f"Telegram:{alias}",
        keywords=AsyncMock(return_value=["test_models"]),
        resolve=AsyncMock(return_value=chat),
        scan=AsyncMock(return_value=(0, {})),
        find_documents=AsyncMock(return_value=0),
        similar=AsyncMock(return_value=[]),
        references=AsyncMock(return_value=[]),
        chat=chat,
    )


def make_jobs(tmp_path, readers):
    db = Database(tmp_path / "jobs.sqlite")
    keywords = tmp_path / "keywords.yaml"
    keywords.write_text("{}")
    settings = SimpleNamespace(sources_per_job=8, scan_pages=1, keywords_path=keywords,
                               watch_interval_hours=3)
    jobs = Jobs(db, {item.reader: item for item in readers}, None, settings, AsyncMock())
    return db, jobs


@pytest.mark.parametrize("reason", ["known cooldown", "new cooldown", "access"])
def test_source_switches_to_ready_reader_with_own_peer(tmp_path, reason):
    primary = reader("primary", joined=True)
    secondary = reader("reader2", joined=True)
    db, jobs = make_jobs(tmp_path, [primary, secondary])
    db.source(50, "test_models", "Test Models", "group", False, "test", reader="primary")
    if reason == "known cooldown":
        db.write("INSERT INTO provider_health VALUES (?, 'FloodWait', ?)", (primary.provider, time.time() + 60))
    else:
        primary.find_documents.side_effect = (errors.FloodWaitError(None, capture=60) if reason == "new cooldown"
                                             else errors.ChannelPrivateError(None))

    job_id = jobs.queue("deepstl", "krieg", "joined")
    report = asyncio.run(jobs.execute(db.read("SELECT * FROM jobs WHERE id=?", (job_id,))[0]))

    assert (report["scanned"], report["errors"]) == (1, [])
    assert report["sources"][0]["reader"] == "reader2"
    primary.scan.assert_not_awaited()
    secondary.scan.assert_awaited_once_with(secondary.chat, 1)
    if reason == "known cooldown":
        primary.resolve.assert_not_awaited()
        primary.keywords.assert_not_awaited()


def test_joined_deep_search_checks_another_reader_after_unjoined_resolution(tmp_path):
    primary = reader("primary")
    secondary = reader("reader2", joined=True)
    db, jobs = make_jobs(tmp_path, [primary, secondary])
    job_id = jobs.queue("deepsearch", "krieg", "joined")
    report = asyncio.run(jobs.execute(db.read("SELECT * FROM jobs WHERE id=?", (job_id,))[0]))

    assert report["scanned"] == 1
    assert not report["sources"][0]["left"]
    primary.scan.assert_not_awaited()
    secondary.scan.assert_awaited_once_with(secondary.chat, 1)


def test_unjoined_deep_search_omits_a_source_joined_by_another_reader(tmp_path):
    primary = reader("primary")
    secondary = reader("reader2", joined=True)
    db, jobs = make_jobs(tmp_path, [primary, secondary])
    job_id = jobs.queue("deepsearch", "krieg", "unjoined")
    report = asyncio.run(jobs.execute(db.read("SELECT * FROM jobs WHERE id=?", (job_id,))[0]))

    assert report["scanned"] == 0
    assert db.read("SELECT left_chat FROM sources WHERE id=50")[0][0] == 0
    primary.scan.assert_not_awaited()
    secondary.scan.assert_not_awaited()


@pytest.mark.parametrize("scope,all_wait", [("both", False), ("private", True)])
def test_scheduled_watch_is_not_gated_on_primary(tmp_path, monkeypatch, scope, all_wait):
    primary = reader("primary")
    secondary = reader("reader2")
    db, jobs = make_jobs(tmp_path, [primary, secondary])
    for item in [primary, secondary] if all_wait else [primary]:
        db.write("INSERT INTO provider_health VALUES (?, 'FloodWait', ?)", (item.provider, time.time() + 60))
    db.write("INSERT INTO saved_searches(query,next_run,scope) VALUES('crew',0,?)", (scope,))

    class WatchScheduled(Exception):
        pass

    monkeypatch.setattr("app.jobs.asyncio.sleep", AsyncMock(side_effect=WatchScheduled))
    with pytest.raises(WatchScheduled):
        asyncio.run(jobs.schedule_watches())

    job = db.read("SELECT mode,scope,state FROM jobs")[0]
    assert tuple(job) == ("watch", scope, "queued")

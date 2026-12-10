import asyncio
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Update
from telethon import errors, types

from app.bot import OwnerOnly
from app.database import Database
from app.discovery.telegram import Telegram, attachment
from app.search import rank
from scripts.backup import backup


def record(id, name, ext="stl", caption=""):
    return id, f"https://t.me/test_models/{id}", name, ext, "application/octet-stream", 123, caption, "2026-01-01"


@pytest.mark.parametrize("filename", ["RenaultFT17.stl", "Renault_FT17.stl", "Rénault FT-17.stl"])
def test_compact_filename(filename):
    assert rank("Renault FT17", filename, "", "stl")[1] == "Exact filename"
    assert rank("FT_17", filename, "", "stl")[1] == "Filename terms"


def test_attachment_uses_document_attribute():
    now = datetime.now(timezone.utc)
    document = types.Document(1, 2, b"", now, "application/octet-stream", 123, 1,
                              [types.DocumentAttributeFilename("FT-17.stl")])
    message = SimpleNamespace(id=5, media=types.MessageMediaDocument(document=document), message="", date=now)
    assert attachment(SimpleNamespace(username="test_models"), message)[:4] == (
        5, "https://t.me/test_models/5", "FT-17.stl", "stl")


def test_store_search_restart_rename_and_backup(tmp_path):
    path = tmp_path / "index.sqlite"
    db = Database(path)
    db.source(50, "test_models", "Test Models", "channel", True, "test")
    docs = [record(1, "RenaultFT17.stl"), record(2, "RenaultFT17.zip", "zip"),
            record(3, "other.stl", caption="Renault FT-17")]
    assert db.store_page(50, docs, 1, 3, 1) == 3
    assert db.store_page(50, docs, 1, 3, 1) == 0
    db.conn.close()
    db = Database(path)
    db.source(50, "models_renamed", "Renamed", "channel", True, "test")
    results = db.results("Renault FT17")
    assert [row["message"] for row in results] == [1, 2, 3]
    assert results[2]["match"] == "Caption only"
    assert results[0]["link"] == "https://t.me/models_renamed/1"
    assert len(db.results("Renault FT17", archives=False)) == 2
    saved = backup(path, tmp_path / "backups")
    with sqlite3.connect(saved) as copy:
        assert copy.execute("SELECT count(*) FROM documents").fetchone()[0] == 3
    db.write("INSERT INTO blocked_sources VALUES('test_models',50)")
    assert db.results("Renault FT17") == []


def test_flood_wait_persists(tmp_path):
    path = tmp_path / "index.sqlite"
    db = Database(path)
    client = AsyncMock(side_effect=errors.FloodWaitError(None, capture=120))
    with pytest.raises(errors.FloodWaitError):
        asyncio.run(Telegram(client, db, 1).call(None))
    db.conn.close()
    with pytest.raises(errors.FloodWaitError):
        asyncio.run(Telegram(client, Database(path), 1).call(None))
    client.assert_awaited_once()


@pytest.mark.parametrize("user,chat,allowed", [(12, "private", True), (7, "private", False), (12, "group", False)])
def test_owner_gate(user, chat, allowed):
    update = Update.model_validate({"update_id": 1, "message": {
        "message_id": 1, "date": 1, "chat": {"id": 12, "type": chat},
        "from": {"id": user, "is_bot": False, "first_name": "Test"}, "text": "/start"}})
    handler = AsyncMock()
    asyncio.run(OwnerOnly(12)(handler, update, {}))
    assert handler.await_count == int(allowed)


def test_recent_scan_resumes_before_advancing_high_water_mark(tmp_path):
    db = Database(tmp_path / "index.sqlite")
    db.source(50, "test_models", "Test Models", "channel", True, "test")
    db.store_page(50, [], 20, 100, True)
    chat = types.Channel(
        id=50, title="Test Models", photo=types.ChatPhotoEmpty(),
        date=datetime.now(timezone.utc), access_hash=42, username="test_models", left=True,
    )
    now = datetime.now(timezone.utc)
    first = SimpleNamespace(messages=[types.Message(id=i, peer_id=types.PeerChannel(50), date=now, message="")
                                      for i in range(160, 110, -1)], chats=[])
    second = SimpleNamespace(messages=[types.Message(id=i, peer_id=types.PeerChannel(50), date=now, message="")
                                       for i in range(110, 100, -1)], chats=[])
    telegram = Telegram(None, db, 1)
    telegram.call = AsyncMock(side_effect=[first, second])
    asyncio.run(telegram.scan(chat, 1))
    state = db.read("SELECT * FROM scan_state")[0]
    assert (state["newest"], state["catchup_offset"], state["catchup_head"]) == (100, 111, 160)
    asyncio.run(telegram.scan(chat, 1))
    state = db.read("SELECT * FROM scan_state")[0]
    assert (state["newest"], state["catchup_offset"], state["catchup_head"]) == (160, 0, 0)
    request = telegram.call.await_args.args[0]
    assert (request.offset_id, request.min_id) == (111, 99)


def test_index_job_processes_public_candidate(tmp_path):
    from app.jobs import Jobs

    db = Database(tmp_path / "jobs.sqlite")
    chat = SimpleNamespace(id=50, username="test_models", title="Test Models", megagroup=True, left=True)
    telegram = SimpleNamespace(resolve=AsyncMock(return_value=chat), scan=AsyncMock(return_value=(0, {})))
    jobs = Jobs(db, telegram, None, SimpleNamespace(sources_per_job=8, scan_pages=1), AsyncMock())
    job_id = jobs.queue("index", "@test_models")
    report = asyncio.run(jobs.execute(db.read("SELECT * FROM jobs WHERE id=?", (job_id,))[0]))
    assert (report["scanned"], report["errors"]) == (1, [])
    assert db.read("SELECT username FROM sources")[0][0] == "test_models"


def test_extension_query_matches_captionless_filename():
    assert rank("STL", "RenaultFT17.stl", "", "stl")[1] == "Filename extension"
    assert rank("STL", "RenaultFT17.zip", "", "zip") is None


@pytest.mark.parametrize("scope,expected", [("joined", [10]), ("unjoined", [20]), ("both", [10, 20])])
def test_local_search_filters_membership(tmp_path, scope, expected):
    db = Database(tmp_path / "scopes.sqlite")
    for chat_id, left in [(10, False), (20, True)]:
        db.source(chat_id, f"source_{chat_id}", "Toy models", "channel", left, "test")
        db.store_page(chat_id, [record(1, "Tiny Legends.stl")])
    result = db.results("tinylegends", stl_only=True, scope=scope)
    assert sorted(row["chat"] for row in result) == expected
    assert not db.read("SELECT * FROM scan_state")


def test_deep_results_send_one_message_and_keep_scope(tmp_path):
    from app.bot import UI

    db = Database(tmp_path / "notify.sqlite")
    bot = SimpleNamespace(send_message=AsyncMock())
    ui = UI(bot, db, SimpleNamespace(owner_id=123))
    asyncio.run(ui.notify({"id": 1, "mode": "deepstl", "query": "tinylegends", "scope": "unjoined"},
                          {"providers": ["Telegram"], "sources": [{"username": "not_a_separate_message"}]}))
    bot.send_message.assert_awaited_once()
    assert "Unjoined" in bot.send_message.await_args.args[1]
    assert "No STL or archive filename matches" in bot.send_message.await_args.args[1]


def test_deep_search_checks_live_membership_before_reading(tmp_path):
    from app.jobs import Jobs

    db = Database(tmp_path / "live-scope.sqlite")
    config = tmp_path / "keywords.yaml"
    config.write_text("{}")
    joined = SimpleNamespace(id=50, username="test_models", title="Test Models", megagroup=True, left=False)
    telegram = SimpleNamespace(keywords=AsyncMock(return_value=["test_models"]), resolve=AsyncMock(return_value=joined),
                               find_documents=AsyncMock(), scan=AsyncMock())
    settings = SimpleNamespace(keywords_path=config, sources_per_job=8, scan_pages=1)
    jobs = Jobs(db, telegram, None, settings, AsyncMock())
    id = jobs.queue("deepstl", "tinylegends", "unjoined")
    report = asyncio.run(jobs.execute(db.read("SELECT * FROM jobs WHERE id=?", (id,))[0]))
    assert report["scanned"] == 0
    assert db.read("SELECT left_chat FROM sources")[0][0] == 0
    telegram.find_documents.assert_not_awaited()
    telegram.scan.assert_not_awaited()


def test_stl_archive_fallback_preserves_scope_and_toggle(tmp_path):
    from app.bot import UI

    db = Database(tmp_path / "fallback.sqlite")
    db.source(50, "test_models", "Test Models", "channel", False, "test")
    db.store_page(50, [record(1, "Tiny Legends.rar", "rar")])
    ui = UI(None, db, SimpleNamespace())
    text, _ = ui.view("TinyLegends", stl=True, scope="joined")
    assert "0 STL filename matches" in text
    assert "Matching archives (1)" in text and "Tiny Legends.rar" in text
    for options in ({"scope": "unjoined"}, {"scope": "joined", "archives": False}):
        text, _ = ui.view("TinyLegends", stl=True, **options)
        assert "Tiny Legends.rar" not in text


def test_both_results_label_each_sources_membership_and_type(tmp_path):
    from app.bot import UI

    db = Database(tmp_path / "source-label.sqlite")
    db.source(50, "test_joined", "Joined example", "channel", False, "test")
    db.source(51, "test_unjoined", "Unjoined example", "group", True, "test")
    db.store_page(50, [record(1, "Tiny Legends.stl")])
    db.store_page(51, [record(2, "Tiny Legends.stl")])
    text, _ = UI(None, db, SimpleNamespace()).view("Tiny Legends", stl=True)
    assert "Joined example · Joined channel" in text
    assert "Unjoined example · Unjoined group" in text


def test_stl_shows_archive_and_standalone_substring_matches(tmp_path):
    from app.bot import UI

    db = Database(tmp_path / "archive-and-stl.sqlite")
    db.source(50, "test_models", "Test Models", "channel", False, "test")
    db.store_page(50, [record(1, "DeathKorpsOfKrieg_V2.stl"), record(2, "Armoured_Krieg_Pack.rar", "rar")])
    ui = UI(None, db, SimpleNamespace())
    text, _ = ui.view("krieg", stl=True)
    assert "DeathKorpsOfKrieg_V2.stl" in text
    assert "Armoured_Krieg_Pack.rar" in text and "contents unverified" in text
    strict, _ = ui.view("krieg", stl=True, archives=False)
    assert "Armoured_Krieg_Pack.rar" not in strict


def test_krieg_aliases_and_duplicate_uploads(tmp_path):
    db = Database(tmp_path / "index.sqlite")
    for chat in (50, 51):
        db.source(chat, f"models_{chat}", "Models", "channel", True, "test")
    db.store_page(50, [record(1, "Krieg.zip", "zip"),
                       record(2, "Trench_Infantry_Heavy_Bolter.stl"),
                       record(3, "BattleCat Kriegsmarines.rar", "rar")], 1, 3, 1)
    db.store_page(51, [record(1, "krieg.zip", "zip")], 1, 1, 1)
    for query in ("krieg", "Death Korps of Krieg", "DKOK"):
        assert {row["filename"].lower() for row in db.results(query)} == {
            "krieg.zip", "trench_infantry_heavy_bolter.stl"}
        assert len(db.results(query)) == 2
    assert [row["filename"] for row in db.results("Death Korps Heavy Bolter", stl_only=True)] == [
        "Trench_Infantry_Heavy_Bolter.stl"]
    assert db.results("Kriegsmarines")[0]["filename"] == "BattleCat Kriegsmarines.rar"


def test_public_search_account_cannot_use_owner_commands(tmp_path):
    from app.bot import UI
    db = Database(tmp_path / "limited.sqlite")
    ui = UI(None, db, SimpleNamespace(public_search_user_id=7))
    message = SimpleNamespace(from_user=SimpleNamespace(id=7), text="/stl private krieg",
                              answer=AsyncMock())
    asyncio.run(ui.command(message))
    assert "public index" in message.answer.call_args.args[0]
    message.text = "/stl both krieg"
    asyncio.run(ui.command(message))
    markup = message.answer.call_args.kwargs["reply_markup"]
    labels = [button.text for row in markup.inline_keyboard for button in row]
    assert not any("Private" in label or "Deep search" in label for label in labels)
    event = SimpleNamespace(from_user=message.from_user, data="status", answer=AsyncMock())
    asyncio.run(ui.callback(event))
    event.answer.assert_awaited_once_with("This button is available only to the owner.", show_alert=True)


def test_personal_telegram_search_uses_invoking_accounts_reader(tmp_path):
    from app.bot import UI
    db = Database(tmp_path / "personal.sqlite")
    owner = SimpleNamespace(account_id=12, personal_files=AsyncMock())
    dan = SimpleNamespace(account_id=7, personal_files=AsyncMock(return_value=[
        ((1, "tg://openmessage?chat_id=123&message_id=1", "Krieg_Commissar.rar", "rar", "application/octet-stream",
          123, "", "2026-12-08"), "Dan's backup"),
        ((2, "tg://openmessage?chat_id=123&message_id=2", "Krieg_Commissar.rar", "rar", "application/octet-stream",
          123, "", "2026-12-08"), "Dan's backup"),
    ]))
    ui = UI(SimpleNamespace(token="test-token"), db, SimpleNamespace(public_search_user_id=7))
    ui.inventory = SimpleNamespace(readers={"primary": owner, "reader3": dan})
    message = SimpleNamespace(from_user=SimpleNamespace(id=7), text="/stl krieg", answer=AsyncMock())
    asyncio.run(ui.command(message))
    owner.personal_files.assert_not_called()
    assert dan.personal_files.await_args_list[0].args == ("krieg",)
    assert message.answer.call_args.args[0].count("Krieg_Commissar.rar") == 1
    button = message.answer.call_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert button.text == "Save to Saved Messages 1"
    assert button.url is None
    assert button.callback_data.startswith("basic_save:123:1:")
    assert db.read("SELECT * FROM documents") == []


def test_owner_live_search_combines_all_connected_readers(tmp_path):
    from app.bot import UI
    db = Database(tmp_path / "combined.sqlite")
    readers = {
        str(number): SimpleNamespace(
            account_id=number, account_label=f"Reader {number}",
            personal_files=AsyncMock(return_value=[
                ((1, f"https://t.me/c/{number}/1", "Krieg Crew.zip" if number < 3 else "Trench Infantry Crew.zip",
                  "zip", "application/zip", 123, "", "2026-12-08"), "Joined backup")]))
        for number in (1, 2, 3)
    }
    ui = UI(None, db, SimpleNamespace(owner_id=1))
    ui.inventory = SimpleNamespace(readers=readers)
    message = SimpleNamespace(from_user=SimpleNamespace(id=1), text="/stl krieg crew", answer=AsyncMock())
    asyncio.run(ui.command(message))
    for reader in readers.values():
        assert reader.personal_files.await_args_list[0].args == ("krieg crew",)
    reply = message.answer.call_args.args[0]
    assert "3/3 accounts searched" in reply
    assert reply.count("Krieg Crew.zip") == 1
    assert "Trench Infantry Crew.zip" in reply and "Found via Reader 3" in reply
    buttons = message.answer.call_args.kwargs["reply_markup"].inline_keyboard
    assert buttons[0][0].url == "https://t.me/c/1/1"
    assert buttons[1][0].copy_text.text == "Trench Infantry Crew.zip"


def test_live_buttons_use_public_links_and_known_private_membership(tmp_path):
    from app.bot import UI

    db = Database(tmp_path / "live-actions.sqlite")
    owner = SimpleNamespace(account_id=12, account_label="Owner")
    other = SimpleNamespace(account_id=7, account_label="@other")
    ui = UI(None, db, SimpleNamespace(owner_id=12))
    ui.inventory = SimpleNamespace(readers={"primary": owner, "reader2": other})
    peer = -1_000_000_000_123
    db.allow_private(peer, "primary")
    db.source(peer, "", "Shared group", "group", False, "test", reader="primary", private=True)

    def action(link):
        return ui.live_result_action(12, 1, (5, link, "Crew.stl"), other)

    for link in ("https://t.me/models/5", "https://t.me/c/123/5"):
        button, note = action(link)
        assert button.url == link
        assert note == ""

    for link in ("https://t.me/c/124/5", "tg://openmessage?chat_id=123&message_id=5"):
        button, note = action(link)
        assert button.copy_text.text == "Crew.stl"
        assert note == "Use @other"


def test_indexed_private_buttons_use_the_account_with_access(tmp_path):
    from app.bot import UI

    db = Database(tmp_path / "indexed-actions.sqlite")
    readers = {"primary": SimpleNamespace(account_id=12, account_label="Owner"),
               "reader2": SimpleNamespace(account_id=7, account_label="@other")}
    ui = UI(SimpleNamespace(token="test-token"), db, SimpleNamespace(owner_id=12))
    ui.inventory = SimpleNamespace(readers=readers)

    for peer, reader, filename, link in (
        (-123, "primary", "Basic crew.stl", ""),
        (-1_000_000_000_456, "reader2", "Private crew.stl", "https://t.me/c/456/2"),
    ):
        db.allow_private(peer, reader)
        db.source(peer, "", "Fixture", "group", False, "test", reader=reader, private=True)
        doc = record(2, filename)
        db.store_page(peer, [(doc[0], link, *doc[2:])])

    text, markup = ui.view("basic crew", scope="private")
    assert "Basic crew.stl" in text
    assert markup.inline_keyboard[0][0].callback_data.startswith("basic_save:123:2:")
    text, markup = ui.view("private crew", scope="private")
    assert "Use @other" in text
    assert markup.inline_keyboard[0][0].copy_text.text == "Private crew.stl"


@pytest.mark.parametrize("case", ["own", "other", "tampered", "restricted"])
def test_basic_file_save_callback_is_bound_to_the_same_reader(tmp_path, case):
    from app.bot import UI

    save = AsyncMock(return_value=True)
    other = AsyncMock()
    readers = {"primary": SimpleNamespace(account_id=12, save_basic_post=save),
               "reader2": SimpleNamespace(account_id=7, save_basic_post=other)}
    bot = SimpleNamespace(id=89, token="test-token")
    ui = UI(bot, Database(tmp_path / "save.sqlite"),
            SimpleNamespace(owner_id=12, public_search_user_id=7))
    ui.inventory = SimpleNamespace(readers=readers)
    link = "tg://openmessage?chat_id=123&message_id=2"
    button, _ = ui.post_action(12, 2, "model.rar", link=link)
    sender = 7 if case == "other" else 12
    data = button.callback_data.replace(":123:", ":124:") if case == "tampered" else button.callback_data
    message = SimpleNamespace(chat=SimpleNamespace(type="private", id=sender),
                              from_user=SimpleNamespace(id=bot.id))
    event = SimpleNamespace(data=data, from_user=SimpleNamespace(id=sender), message=message, answer=AsyncMock())
    if case == "restricted":
        save.side_effect = errors.ChatForwardsRestrictedError(None)
    asyncio.run(ui.callback(event))

    other.assert_not_awaited()
    if case in {"other", "tampered"}:
        save.assert_not_awaited()
        event.answer.assert_awaited_once_with("This file button is unavailable.", show_alert=True)
    else:
        save.assert_awaited_once_with(123, 2)
        assert event.answer.await_args.kwargs["show_alert"]
        expected = "Telegram blocks forwarding" if case == "restricted" else "Saved to your Saved Messages."
        assert event.answer.await_args.args[0].startswith(expected)

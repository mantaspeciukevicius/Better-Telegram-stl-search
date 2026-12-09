import asyncio
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import types

from app.database import Database
from app.discovery.telegram import Telegram, source_id
from app.inventory import Inventory


NOW = datetime.now(timezone.utc)


def channel(chat_id, username, *, title="Local models"):
    return types.Channel(chat_id, title, types.ChatPhotoEmpty(), NOW, username=username, access_hash=42)


def basic_group(chat_id, title):
    return types.Chat(chat_id, title, types.ChatPhotoEmpty(), 2, NOW, 1)


def document(peer, message_id):
    media = types.MessageMediaDocument(document=types.Document(
        1, 2, b"", NOW, "application/octet-stream", 123, 1, [types.DocumentAttributeFilename("widget.stl")],
    ))
    return types.Message(id=message_id, peer_id=peer, date=NOW, media=media, message="Owner's unrelated caption")


def test_empty_source_is_refreshed_and_indexes_future_documents(tmp_path):
    async def verify():
        db = Database(tmp_path / "empty.sqlite")
        chat = channel(50, "test_models")
        db.source(50, "test_models", chat.title, "channel", False, "test")
        reader = Telegram(None, db, 1)
        reader.call = AsyncMock(side_effect=[
            SimpleNamespace(messages=[], chats=[]),
            SimpleNamespace(messages=[document(types.PeerChannel(50), 200)], chats=[]),
        ])
        assert await reader.scan(chat, 1, backfill=True) == (0, {})
        assert await reader.scan(chat, 1, backfill=False) == (1, {})
        assert db.read("SELECT newest FROM scan_state")[0][0] == 200

    asyncio.run(verify())


def test_historical_scan_uses_older_cursor_even_when_latest_is_known(tmp_path):
    async def verify():
        db = Database(tmp_path / "older.sqlite")
        chat = channel(50, "test_models")
        db.source(50, "test_models", chat.title, "channel", False, "test")
        db.store_page(50, [], 100, 150, False)
        reader = Telegram(None, db, 1)
        reader.call = AsyncMock(return_value=SimpleNamespace(
            messages=[document(types.PeerChannel(50), 99)], chats=[],
        ))
        await reader.scan(chat, 1, backfill=True)
        request = reader.call.await_args.args[0]
        assert (request.offset_id, request.min_id) == (100, 0)
        assert tuple(db.read("SELECT oldest,newest,exhausted FROM scan_state")[0]) == (99, 150, 1)

    asyncio.run(verify())


def test_inventory_approves_only_exact_private_source_and_can_revoke(tmp_path):
    async def verify():
        db = Database(tmp_path / "private.sqlite")
        announced = [channel(50, "test_models"), basic_group(70, "Selected Private"), basic_group(71, "Other private")]

        async def dialogues(_lock):
            for chat in announced:
                yield chat

        reader = Telegram(None, db, 1)
        reader.dialogues = dialogues
        reader.call = AsyncMock(return_value=SimpleNamespace(
            messages=[document(types.PeerChat(70), 8)], chats=[],
        ))
        inventory = Inventory(db, {"primary": reader}, 120, {})
        await inventory.refresh("primary")
        assert [row["id"] for row in db.read("SELECT id FROM sources")] == [50]
        assert await inventory.allow("primary", "selected PRIVATE") == "Selected Private"
        assert inventory.allowed_private == {-70: {"primary"}}
        assert await reader.scan(announced[1], 1, backfill=True) == (1, {})
        indexed = db.read("SELECT chat,caption,original_link FROM documents")[0]
        assert tuple(indexed) == (source_id(announced[1]), "", "")
        await inventory.refresh("primary")
        assert sorted(row["id"] for row in db.read("SELECT id FROM sources")) == [-70, 50]
        with pytest.raises(ValueError):
            await inventory.allow("primary", "Private")
        assert await inventory.revoke("primary", "Selected Private") == "Selected Private"
        assert not db.read("SELECT 1 FROM documents")
        assert inventory.allowed_private == {}

    asyncio.run(verify())


def test_direct_fetch_accepts_only_requested_post_from_public_peer(tmp_path):
    async def verify():
        db = Database(tmp_path / "fetch.sqlite")
        chat = channel(50, "test_models")
        db.source(50, "test_models", chat.title, "channel", False, "test")
        reader = Telegram(None, db, 1)
        reader.call = AsyncMock(return_value=SimpleNamespace(messages=[
            document(types.PeerChannel(50), 8), document(types.PeerChannel(70), 8),
            document(types.PeerChannel(50), 7),
        ]))
        assert await reader.fetch_documents(chat, [8, 8, 0]) == 1
        assert [row["message"] for row in db.read("SELECT message FROM documents")] == [8]
        assert await reader.fetch_documents(basic_group(70, "Private"), [8]) == 0
        reader.call.assert_awaited_once()

    asyncio.run(verify())


def test_dialogue_inventory_uses_metadata_cursor_and_disables_session_entity_storage(tmp_path):
    async def verify():
        db = Database(tmp_path / "dialogue.sqlite")
        chats = [channel(50, "test_models"), channel(51, "outside", title="Unjoined"), basic_group(70, "Private")]
        chats[1].left = True
        user = types.User(id=1, access_hash=42)

        def dialog(peer):
            return types.Dialog(peer, 15, 0, 0, 0, 0, 0, 0, types.PeerNotifySettings())

        public_dialog = dialog(types.PeerChannel(50))
        user_dialog = dialog(types.PeerUser(1))
        first = types.messages.DialogsSlice(102, [public_dialog] * 98 + [dialog(types.PeerChannel(51)), user_dialog],
                                            [types.Message(15, types.PeerUser(1), date=NOW)], chats[:2], [user])
        second = types.messages.Dialogs([dialog(types.PeerChat(70))], [], chats[2:], [])
        responses = iter((first, second))

        async def answer(_request):
            assert not client.session.save_entities
            return next(responses)

        client = AsyncMock(side_effect=answer)
        client.session = SimpleNamespace(save_entities=True)
        reader = Telegram(client, db, 0)
        found = {source_id(chat) async for chat in reader.dialogues()}
        assert found == {50, -70}
        next_request = client.await_args.args[0]
        assert (next_request.offset_id, next_request.offset_date, next_request.exclude_pinned) == (15, NOW, True)
        assert client.session.save_entities

    asyncio.run(verify())


@pytest.mark.parametrize("kind", ["public", "private", "basic"])
def test_inventory_uses_ready_reader_without_switching_basic_group_owner(tmp_path, kind):
    async def verify():
        db = Database(tmp_path / "cooldown.sqlite")
        if kind == "basic":
            chat = basic_group(70, "Private models")
        else:
            chat = channel(50, "test_models" if kind == "public" else None)
            chat.megagroup = True
        chat_id = source_id(chat)
        readers = {
            name: SimpleNamespace(provider=f"Telegram:{name}", scan=AsyncMock())
            for name in ("primary", "reader2")
        }
        grants = {chat_id: set(readers)} if kind != "public" else {}
        inventory = Inventory(db, readers, 120, grants)
        for name in readers:
            if grants:
                # Exercise the historical multiple-grant case for a basic group.
                db.allow_private(chat_id, name)
            inventory.record(name, chat)
        db.write("INSERT INTO provider_health VALUES (?, 'FloodWait', ?)",
                 (readers["primary"].provider, time.time() + 120))

        await inventory.scan_next()

        readers["primary"].scan.assert_not_awaited()
        if kind == "basic":
            readers["reader2"].scan.assert_not_awaited()
        else:
            readers["reader2"].scan.assert_awaited_once_with(chat, 1, backfill=True)

    asyncio.run(verify())


def test_invalid_scan_does_not_stop_inventory(tmp_path, caplog):
    async def verify():
        db = Database(tmp_path / "scan.sqlite")
        reader = SimpleNamespace(provider="Telegram", scan=AsyncMock(side_effect=[ValueError("private detail"), None]))
        inventory = Inventory(db, {"primary": reader}, 120, {})
        inventory.record("primary", channel(50, "first_models"))
        inventory.record("primary", channel(51, "other_models"))

        await inventory.scan_next()
        await inventory.scan_next()

        scans = db.read("SELECT chat,scan_error FROM inventory_scans ORDER BY chat")
        assert [tuple(row) for row in scans] == [(50, "ValueError"), (51, None)]
        assert "private detail" not in caplog.text

    asyncio.run(verify())


def test_invalid_refresh_reschedules_one_reader_and_refreshes_the_next(tmp_path, caplog):
    async def verify():
        db = Database(tmp_path / "refresh.sqlite")
        readers = {
            name: SimpleNamespace(provider=f"Telegram:{name}") for name in ("primary", "reader2")
        }
        inventory = Inventory(db, readers, 600, {})
        inventory.refresh = AsyncMock(side_effect=[ValueError("private detail"), None])
        inventory.scan_next = AsyncMock(side_effect=asyncio.CancelledError)

        with pytest.raises(asyncio.CancelledError):
            await inventory.run()

        assert [call.args for call in inventory.refresh.await_args_list] == [("primary",), ("reader2",)]
        assert time.monotonic() < inventory.inventory_due["primary"] < inventory.inventory_due["reader2"]
        assert "private detail" not in caplog.text

    asyncio.run(verify())

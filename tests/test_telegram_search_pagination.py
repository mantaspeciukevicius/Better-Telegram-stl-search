import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from telethon.tl import types

from app.database import Database
from app.discovery.telegram import Telegram


NOW = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)


def group(chat_id):
    return types.Chat(chat_id, f"Models {chat_id}", types.ChatPhotoEmpty(), 2, NOW, 0)


def document(peer, post_id, filename):
    data = types.Document(
        post_id, 10, b"", NOW, "application/octet-stream", 123, 1,
        [types.DocumentAttributeFilename(filename)],
    )
    return types.Message(
        post_id, peer, date=NOW, message="Relevant caption", media=types.MessageMediaDocument(document=data),
    )


def test_native_continuation_uses_filtered_out_last_raw_peer(tmp_path):
    async def verify():
        chat = group(12)
        other = group(13)
        member = types.User(50, access_hash=250)
        first = document(types.PeerChat(chat.id), 7, "widget-first.stl")
        dm = document(types.PeerUser(member.id), 6, "widget-dm.stl")
        second = document(types.PeerChat(other.id), 7, "widget-other.stl")
        reader = Telegram(None, Database(tmp_path / "live.sqlite"), 0)
        reader.call = AsyncMock(side_effect=[
            types.messages.MessagesSlice(3, [first, dm], [], [chat], [member], next_rate=481),
            types.messages.Messages([first, second], [], [chat, other], []),
        ])

        hits, cursor = await reader.personal_files_page("widget")
        assert [row[2] for row, _ in hits] == ["widget-first.stl"]
        initial = reader.call.await_args.args[0]
        assert (initial.offset_id, initial.offset_rate, initial.limit) == (0, 0, 50)
        assert isinstance(initial.offset_peer, types.InputPeerEmpty)

        hits, cursor = await reader.personal_files_page("widget", cursor)
        assert [row[2] for row, _ in hits] == ["widget-other.stl"]
        assert cursor is None
        following = reader.call.await_args.args[0]
        assert (following.offset_id, following.offset_rate) == (6, 481)
        assert following.offset_peer.to_dict() == types.InputPeerUser(member.id, 250).to_dict()
        assert all(call.kwargs == {"cache_entities": False} for call in reader.call.await_args_list)

    asyncio.run(verify())


def test_filtered_empty_page_continues_and_repeated_anchor_stops(tmp_path):
    async def verify():
        chat = group(12)
        filtered = document(types.PeerChat(chat.id), 5, "widget.pdf")
        reader = Telegram(None, Database(tmp_path / "repeat.sqlite"), 0)
        reader.call = AsyncMock(side_effect=[
            types.messages.MessagesSlice(3, [filtered], [], [chat], []),
            types.messages.MessagesSlice(3, [filtered], [], [chat], [], next_rate=481),
        ])

        hits, cursor = await reader.personal_files_page("widget")
        assert hits == [] and cursor is not None
        hits, cursor = await reader.personal_files_page("widget", cursor)
        assert hits == [] and cursor is None
        following = reader.call.await_args.args[0]
        assert following.offset_rate == int(NOW.timestamp())
        assert following.offset_id == 5
        assert following.offset_peer.chat_id == chat.id

    asyncio.run(verify())


def test_cursor_cannot_cross_query_or_accounts(tmp_path):
    async def verify():
        chat = group(12)
        post = document(types.PeerChat(chat.id), 7, "widget.stl")
        reader = Telegram(None, Database(tmp_path / "first.sqlite"), 0)
        other_reader = Telegram(None, Database(tmp_path / "second.sqlite"), 0)
        reader.call = AsyncMock(return_value=types.messages.MessagesSlice(2, [post], [], [chat], []))
        other_reader.call = AsyncMock()
        _, cursor = await reader.personal_files_page("widget")

        with pytest.raises(ValueError):
            await reader.personal_files_page("different query", cursor)
        with pytest.raises(ValueError):
            await other_reader.personal_files_page("widget", cursor)
        reader.call.assert_awaited_once()
        other_reader.call.assert_not_awaited()

    asyncio.run(verify())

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


def test_context_search_matches_album_and_direct_reply_but_not_adjacent_posts(tmp_path):
    async def verify():
        from telethon.tl import functions
        from app.search import live_rank

        chat = group(12)
        peer = types.PeerChat(chat.id)
        caption = types.Message(30, peer, date=NOW, message="Scale model by Example Studio", grouped_id=40)
        album = document(peer, 31, "thing.stl")
        album.grouped_id = 40
        reply = document(peer, 32, "part.zip")
        reply.reply_to = types.MessageReplyHeader(reply_to_msg_id=30)
        unrelated = document(peer, 33, "unrelated.stl")
        cross = document(peer, 34, "cross.stl")
        cross.reply_to = types.MessageReplyHeader(reply_to_msg_id=30, reply_to_peer_id=types.PeerChat(99))
        reader = Telegram(None, Database(tmp_path / "context.sqlite"), 0)
        reader.call = AsyncMock(side_effect=[
            types.messages.Messages([caption], [], [chat], []),
            types.messages.Messages([caption, album, reply, unrelated, cross], [], [chat], []),
        ])

        hits = await reader.context_files("Example Studio")
        assert [row[2] for row, _ in hits] == ["thing.stl", "part.zip"]
        assert [live_rank(("Example Studio",), row[2], row[6], row[3])[1] for row, _ in hits] == [
            "Album caption", "Linked reply"]
        assert hits[0][0][1].endswith("message_id=31")
        assert reader.db.read("SELECT * FROM documents") == []
        assert isinstance(reader.call.await_args_list[0].args[0], functions.messages.SearchGlobalRequest)

    asyncio.run(verify())

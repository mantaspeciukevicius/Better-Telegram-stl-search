import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telethon import errors, functions, types

from app.discovery.telegram import LIVE_CHANNEL_TTL, Telegram


NOW = datetime.now(timezone.utc)


def channel(chat_id, access_hash, **flags):
    return types.Channel(chat_id, "Fixture", types.ChatPhotoEmpty(), NOW,
                         access_hash=access_hash, **flags)


def document(chat_id, message_id):
    return types.Message(
        id=message_id, peer_id=types.PeerChannel(chat_id), date=NOW,
        media=types.MessageMediaDocument(document=types.Document(
            1, 2, b"", NOW, "application/octet-stream", 123, 1,
            [types.DocumentAttributeFilename("widget.stl")],
        )),
    )


def test_live_post_verification_uses_the_requesting_readers_channel_hash():
    async def verify():
        reader = Telegram(None, None, 0)
        reader.call = AsyncMock(side_effect=[
            SimpleNamespace(chats=[channel(5, 987), channel(6, 654, left=True)], messages=[]),
            SimpleNamespace(messages=[
                document(5, 11),
                document(9, 12),
                types.Message(id=13, peer_id=types.PeerChannel(5), date=NOW, message="text"),
            ]),
        ])

        assert await reader.personal_files("widget") == []
        assert await reader.verify_live_channel_posts([(5, 11), (5, 12), (5, 13), (6, 11)]) == {(5, 11)}
        request = reader.call.await_args.args[0]
        assert isinstance(request, functions.channels.GetMessagesRequest)
        assert (request.channel.channel_id, request.channel.access_hash) == (5, 987)
        assert [message.id for message in request.id] == [11, 12, 13]
        assert reader.call.await_args.kwargs == {"cache_entities": False}

    asyncio.run(verify())


def test_live_references_expire_and_left_channels_are_removed(monkeypatch):
    async def verify():
        clock = [100]
        monkeypatch.setattr("app.discovery.telegram.time.monotonic", lambda: clock[0])
        reader = Telegram(None, None, 0)
        reader.call = AsyncMock(side_effect=[
            SimpleNamespace(chats=[channel(5, 987), channel(6, 654)], messages=[]),
            SimpleNamespace(chats=[channel(5, 987, left=True)], messages=[]),
        ])

        await reader.personal_files("widget")
        await reader.personal_files("figure")
        clock[0] += LIVE_CHANNEL_TTL
        assert await reader.verify_live_channel_posts([(5, 11), (6, 11)]) == set()
        assert reader.call.await_count == 2

    asyncio.run(verify())


def test_live_post_verification_only_queries_two_channels_and_keeps_partial_results():
    async def verify():
        reader = Telegram(None, None, 0)
        reader.call = AsyncMock(side_effect=[
            SimpleNamespace(chats=[channel(5, 1), channel(6, 2), channel(7, 3)], messages=[]),
            SimpleNamespace(messages=[document(5, 1)]),
            errors.FloodWaitError(None, capture=120),
        ])
        await reader.personal_files("widget")
        posts = [(5, number) for number in range(1, 31)] + [(6, 1), (7, 1)]
        assert await reader.verify_live_channel_posts(posts) == {(5, 1)}
        requests = [item.args[0] for item in reader.call.await_args_list[1:]]
        assert [request.channel.channel_id for request in requests] == [5, 6]
        assert len(requests[0].id) == 25

    asyncio.run(verify())

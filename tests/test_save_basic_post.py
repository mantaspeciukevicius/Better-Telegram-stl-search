import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import errors, functions, types

from app.discovery.telegram import Telegram


NOW = datetime.now(timezone.utc)


def file_post(peer, post_id=11, filename="widget.stl"):
    return types.Message(
        id=post_id, peer_id=peer, date=NOW,
        media=types.MessageMediaDocument(document=types.Document(
            1, 2, b"", NOW, "application/octet-stream", 123, 1,
            [types.DocumentAttributeFilename(filename)],
        )),
    )


def test_saves_exact_basic_group_document_to_same_accounts_saved_messages():
    reader = Telegram(None, None, 0)
    reader.call = AsyncMock(side_effect=[SimpleNamespace(messages=[file_post(types.PeerChat(5))]), object()])

    assert asyncio.run(reader.save_basic_post(5, 11)) is True

    lookup, forward = reader.call.await_args_list
    assert isinstance(lookup.args[0], functions.messages.GetMessagesRequest)
    assert lookup.args[0].id == [types.InputMessageID(11)]
    assert isinstance(forward.args[0], functions.messages.ForwardMessagesRequest)
    assert forward.args[0].from_peer == types.InputPeerChat(5)
    assert forward.args[0].to_peer == types.InputPeerSelf()
    assert forward.args[0].id == [11]
    assert lookup.kwargs == forward.kwargs == {"cache_entities": False}


@pytest.mark.parametrize("messages", [
    [],
    [file_post(types.PeerChat(9))],
    [file_post(types.PeerChannel(5))],
    [file_post(types.PeerChat(5), post_id=12)],
    [file_post(types.PeerChat(5), filename="plain.txt")],
    [types.Message(id=11, peer_id=types.PeerChat(5), date=NOW, message="text")],
])
def test_does_not_forward_missing_or_unmatched_post(messages):
    reader = Telegram(None, None, 0)
    reader.call = AsyncMock(return_value=SimpleNamespace(messages=messages))

    assert asyncio.run(reader.save_basic_post(5, 11)) is False
    assert reader.call.await_count == 1


def test_protected_group_error_is_returned_to_the_bot():
    reader = Telegram(None, None, 0)
    protected = errors.ChatForwardsRestrictedError(None)
    reader.call = AsyncMock(side_effect=[SimpleNamespace(messages=[file_post(types.PeerChat(5))]), protected])

    with pytest.raises(errors.ChatForwardsRestrictedError):
        asyncio.run(reader.save_basic_post(5, 11))
    assert reader.call.await_count == 2

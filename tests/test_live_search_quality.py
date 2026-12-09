import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telethon.errors import FloodWaitError
from telethon.tl import types

from app.bot import UI
from app.database import Database
from app.discovery.telegram import Telegram, attachment


def hit(post, filename, *, caption="", uploaded="2026-12-01"):
    extension = filename.rsplit(".", 1)[-1]
    return ((post, f"https://t.me/example/{post}", filename, extension,
             "application/octet-stream", post, caption, uploaded), "Example group")


def search_ui(tmp_path, reader_search):
    reader = SimpleNamespace(account_id=7, account_label="Example reader", personal_files=reader_search)
    ui = UI(None, Database(tmp_path / "live.sqlite"), SimpleNamespace(owner_id=1, public_search_user_id=7))
    ui.inventory = SimpleNamespace(readers={"reader3": reader})
    message = SimpleNamespace(from_user=SimpleNamespace(id=7), answer=AsyncMock(), edit_text=AsyncMock())
    return ui, message


def test_stl_ranks_exact_archives_above_caption_matches_and_searches_aliases(tmp_path):
    async def search(term):
        if term == "Krieg Crew":
            return [
                hit(1, "Tank crew.stl", caption="Krieg crew", uploaded="2026-12-10"),
                hit(2, "Krieg crew.zip"),
                hit(3, "Krieg crew.blend"),
            ]
        if term == "trench infantry crew":
            return [hit(4, "Trench Infantry Crew.stl")]
        return []

    reader_search = AsyncMock(side_effect=search)
    ui, message = search_ui(tmp_path, reader_search)
    asyncio.run(ui.personal_search(message, "Krieg Crew", stl=True))
    rendered = message.answer.call_args.args[0]
    assert [call.args[0] for call in reader_search.await_args_list] == [
        "Krieg Crew", "trench infantry crew", "death korps crew",
    ]
    assert "Standalone STL files · 2 | Archives · 1" in rendered
    assert "ZIP archive · Exact filename" in rendered
    assert "STL · Caption only" in rendered
    assert rendered.index("Krieg crew.zip") < rendered.index("Tank crew.stl")
    assert "Trench Infantry Crew.stl" in rendered
    assert "Krieg crew.blend" not in rendered
    archives = message.answer.call_args.kwargs["reply_markup"].inline_keyboard[-1][-1]
    assert archives.text == "Archives"
    event = SimpleNamespace(data=archives.callback_data, from_user=message.from_user,
                            answer=AsyncMock(), message=message)
    asyncio.run(ui.callback(event))
    filtered = message.edit_text.call_args.args[0]
    assert "Krieg crew.zip" in filtered
    assert "Tank crew.stl" not in filtered
    assert reader_search.await_count == 3


def test_live_more_edits_existing_message_and_binds_results_to_requester(tmp_path):
    reader_search = AsyncMock(return_value=[hit(n, f"crew-{n}.stl") for n in range(1, 13)])
    ui, message = search_ui(tmp_path, reader_search)
    asyncio.run(ui.personal_search(message, "crew"))
    markup = message.answer.call_args.kwargs["reply_markup"]
    more = markup.inline_keyboard[-1][0]
    assert more.text == "More results"
    event = SimpleNamespace(data=more.callback_data, from_user=SimpleNamespace(id=1),
                            answer=AsyncMock(), message=message)
    asyncio.run(ui.callback(event))
    message.edit_text.assert_not_awaited()

    event.from_user.id = 7
    asyncio.run(ui.callback(event))
    assert "Results 11–12 of 12 collected" in message.edit_text.call_args.args[0]
    reader_search.assert_awaited_once_with("crew")


def test_private_post_is_opened_when_current_reader_can_fetch_it(tmp_path):
    async def verify():
        db = Database(tmp_path / "verified.sqlite")
        ui = UI(None, db, SimpleNamespace(owner_id=1))
        first_page = [hit(n, f"crew-{n}.stl", uploaded="2026-12-02") for n in range(1, 11)]
        private_row, title = hit(11, "crew-11.stl")
        private_row = (11, "https://t.me/c/123/11", *private_row[2:])
        owner = SimpleNamespace(account_id=1, account_label="Owner",
                                personal_files=AsyncMock(return_value=first_page),
                                verify_live_channel_posts=AsyncMock(return_value={(123, 11)}))
        other = SimpleNamespace(account_id=2, account_label="@other",
                                personal_files=AsyncMock(return_value=[(private_row, title)]))
        ui.inventory = SimpleNamespace(readers={"primary": owner, "reader2": other})
        message = SimpleNamespace(from_user=SimpleNamespace(id=1), answer=AsyncMock(), edit_text=AsyncMock())
        await ui.personal_search(message, "crew")
        owner.verify_live_channel_posts.assert_not_awaited()
        more = message.answer.call_args.kwargs["reply_markup"].inline_keyboard[-1][-1]
        event = SimpleNamespace(data=more.callback_data, from_user=message.from_user,
                                answer=AsyncMock(), message=message)
        await ui.callback(event)
        owner.verify_live_channel_posts.assert_awaited_once_with([(123, 11)])
        text = message.edit_text.call_args.args[0]
        action = message.edit_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0]
        assert "@other" not in text
        assert action.url == "https://t.me/c/123/11"

    asyncio.run(verify())


def test_cooldown_during_alias_search_keeps_original_results(tmp_path):
    search = AsyncMock(side_effect=[
        [hit(1, "Krieg crew.zip")], FloodWaitError(None, capture=10),
    ])
    ui, message = search_ui(tmp_path, search)
    asyncio.run(ui.personal_search(message, "Krieg crew", stl=True))
    rendered = message.answer.call_args.args[0]
    assert "Telegram cooldown (10s) · partial results" in rendered
    assert "Krieg crew.zip" in rendered
    assert search.await_count == 2


def test_private_caption_is_used_for_live_ranking_but_omitted_from_index_row(tmp_path):
    now = datetime.now(timezone.utc)
    chat = types.Chat(10, "Private example", types.ChatPhotoEmpty(), 2, now, 0)
    document = types.Document(1, 2, b"", now, "application/octet-stream", 123, 1,
                              [types.DocumentAttributeFilename("tank.stl")])
    message = SimpleNamespace(id=1, peer_id=types.PeerChat(chat.id), date=now, message="Krieg crew",
                              media=types.MessageMediaDocument(document=document))
    reader = Telegram(None, Database(tmp_path / "live.sqlite"), 1)
    reader.call = AsyncMock(return_value=SimpleNamespace(chats=[chat], messages=[message]))
    (row, _), = asyncio.run(reader.personal_files("Krieg crew"))
    assert row[6] == "Krieg crew"
    assert attachment(chat, message)[6] == ""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

from telethon.errors import FloodWaitError
from telethon.tl import types

from app.bot import UI
from app.database import Database


def forum(chat_id, title, *, access_hash=1):
    return types.Channel(chat_id, title, types.ChatPhotoEmpty(), datetime.now(timezone.utc),
                         access_hash=access_hash, megagroup=True, forum=True)


def hit(post_id, filename, *, chat=None):
    link = f"https://t.me/c/{chat.id}/{post_id}" if chat else f"https://t.me/examples/{post_id}"
    extension = filename.rsplit(".", 1)[-1]
    row = (post_id, link, filename, extension, None, post_id, "", "2026-12-08")
    return row, chat.title if chat else "Example public channel"


def reader(account, *, global_hits=(), joined=None):
    return SimpleNamespace(account_id=account, account_label=f"Reader {account}",
                           personal_files_page=AsyncMock(return_value=(list(global_hits), None)),
                           joined_files=AsyncMock(side_effect=joined))


def setup(tmp_path, readers, priority):
    ui = UI(None, Database(tmp_path / "index.sqlite"), SimpleNamespace(owner_id=1, public_search_user_id=2))
    sources = Mock(side_effect=lambda alias: priority.get(alias, []))
    ui.inventory = SimpleNamespace(readers=readers, live_priority_sources=sources)
    return ui, sources


def message_for(account):
    return SimpleNamespace(from_user=SimpleNamespace(id=account), answer=AsyncMock(), edit_text=AsyncMock())


def result_urls(render):
    return [button.url for row in render.kwargs["reply_markup"].inline_keyboard
            for button in row if button.url]


def test_secondary_search_merges_direct_forum_matches_without_other_accounts(tmp_path):
    forums = [forum(100 + index, f"Example forum {index}") for index in range(1, 4)]
    unrelated = forum(200, "Owner only")
    owner = reader(1)
    secondary = reader(2, global_hits=[hit(9, "Stretch goals.zip")], joined=[
        [hit(index, f"Trench {index}.stl", chat=chat)] for index, chat in enumerate(forums, 1)
    ])
    ui, sources = setup(tmp_path, {"primary": owner, "reader2": secondary},
                        {"primary": [(0, unrelated)], "reader2": list(enumerate(forums))})
    message = message_for(2)

    asyncio.run(ui.personal_search(message, "trench"))

    sources.assert_called_once_with("reader2")
    owner.personal_files_page.assert_not_awaited()
    owner.joined_files.assert_not_awaited()
    secondary.personal_files_page.assert_awaited_once_with("trench", None)
    assert secondary.joined_files.await_args_list == [call(chat, "trench") for chat in forums]
    render = message.answer.call_args
    for index, chat in enumerate(forums, 1):
        assert chat.title in render.args[0]
        assert render.args[0].index(f"Trench {index}.stl") < render.args[0].index("Stretch goals.zip")
        assert f"https://t.me/c/{chat.id}/{index}" in result_urls(render)
    assert unrelated.title not in render.args[0]
    assert not ui.db.read("SELECT 1 FROM documents")


def test_owner_limits_distinct_scoped_searches_and_prefers_own_reader_for_shared_chat(tmp_path):
    shared = forum(100, "Shared forum")
    shared_for_secondary = forum(100, "Shared forum", access_hash=2)
    secondary_only = forum(101, "Secondary forum")
    owner_only = forum(102, "Owner forum")
    beyond_budget = forum(103, "Later forum")
    owner = reader(1, joined=[[], []])
    secondary = reader(2, joined=[[]])
    ui, _ = setup(tmp_path, {"reader2": secondary, "primary": owner}, {
        "reader2": [(0, shared_for_secondary), (1, secondary_only), (3, beyond_budget)],
        "primary": [(0, shared), (2, owner_only)],
    })

    asyncio.run(ui.personal_search(message_for(1), "trench"))

    assert owner.joined_files.await_args_list == [call(shared, "trench"), call(owner_only, "trench")]
    secondary.joined_files.assert_awaited_once_with(secondary_only, "trench")


def test_scoped_flood_wait_stops_same_reader_and_preserves_pending_chat(tmp_path):
    async def verify():
        first = forum(100, "First group")
        waiting = forum(101, "Waiting group")
        last = forum(102, "Last group")
        secondary = reader(2, joined=[
            [hit(1, "Trench first.stl", chat=first)], FloodWaitError(None, capture=15),
            [hit(2, "Trench waiting.stl", chat=waiting)], [hit(3, "Trench last.stl", chat=last)],
        ])
        ui, _ = setup(tmp_path, {"reader2": secondary}, {"reader2": list(enumerate((first, waiting, last)))})
        message = message_for(2)

        await ui.personal_search(message, "trench")

        assert secondary.joined_files.await_args_list == [call(first, "trench"), call(waiting, "trench")]
        render = message.answer.call_args
        assert "Trench first.stl" in render.args[0]
        assert "Telegram cooldown (15s)" in render.args[0]
        markup = render.kwargs["reply_markup"]
        button = next(button for row in markup.inline_keyboard for button in row if button.text == "Search further")
        event = SimpleNamespace(data=button.callback_data, from_user=message.from_user,
                                answer=AsyncMock(), message=message)

        await ui.callback(event)

        assert secondary.joined_files.await_args_list[2:] == [call(waiting, "trench"), call(last, "trench")]
        assert "Trench waiting.stl" in message.edit_text.call_args.args[0]
        assert "Trench last.stl" in message.edit_text.call_args.args[0]

    asyncio.run(verify())

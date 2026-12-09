import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

from app.bot import UI
from app.database import Database


def build_ui(tmp_path):
    hits = []
    for post in range(1, 15):
        extension = "stl" if post < 14 else "zip"
        row = (post, f"https://t.me/example/{post}", f"crew-{post}.{extension}",
               extension, "application/octet-stream", post, "", "2026-12-01")
        hits.append((row, "Example group"))
    reader = SimpleNamespace(account_id=7, account_label="Example reader",
                             personal_files_page=AsyncMock(return_value=(hits, None)))
    ui = UI(SimpleNamespace(id=99), Database(tmp_path / "views.sqlite"),
            SimpleNamespace(owner_id=7, public_search_user_id=8))
    ui.inventory = SimpleNamespace(readers={"primary": reader})
    return ui, reader.personal_files_page


async def more_results_event(ui, *, stl=False):
    requester = SimpleNamespace(id=7)
    command = SimpleNamespace(from_user=requester, answer=AsyncMock())
    await ui.personal_search(command, "crew", stl=stl)
    rendered = command.answer.call_args
    more = next(button for row in rendered.kwargs["reply_markup"].inline_keyboard
                for button in row if button.text == "More results")
    card = SimpleNamespace(chat=SimpleNamespace(id=7, type="private"),
                           from_user=SimpleNamespace(id=99, is_bot=True),
                           message_id=42, text=rendered.args[0],
                           edit_text=AsyncMock(), answer=AsyncMock())
    return SimpleNamespace(data=more.callback_data, from_user=requester,
                           message=card, answer=AsyncMock())


def test_paging_refreshes_idle_timeout_and_keeps_view_most_recent(tmp_path):
    async def verify():
        ui, search = build_ui(tmp_path)
        event = await more_results_event(ui)
        key, = ui.live_views
        state = ui.live_views[key]
        await more_results_event(ui)
        assert next(iter(ui.live_views)) == key
        previous_expiry = time.monotonic() + 1
        state.expires = previous_expiry

        await ui.callback(event)

        assert state.expires > previous_expiry
        assert next(reversed(ui.live_views)) == key
        assert "Results 11–14 of 14 collected" in event.message.edit_text.await_args.args[0]
        assert search.await_args_list == [call("crew", None), call("crew", None)]

    asyncio.run(verify())


@pytest.mark.parametrize("stl", [False, True])
def test_paging_reloads_same_search_in_place_after_restart(tmp_path, stl):
    async def verify():
        ui, search = build_ui(tmp_path)
        event = await more_results_event(ui, stl=stl)
        assert event.message.text.startswith("crew · 1/1 accounts searched · Live + index")
        ui.live_views.clear()

        await ui.callback(event)

        assert search.await_args_list == [call("crew", None), call("crew", None)]
        rendered = event.message.edit_text.await_args.args[0]
        assert "Reloaded this search. Result order may have changed." in rendered
        assert "Results 11–14 of 14 collected" in rendered
        assert ("Standalone STL files · 13 | Archives · 1" in rendered) == stl
        event.message.answer.assert_not_awaited()
        await ui.callback(event)
        assert search.await_count == 2

    asyncio.run(verify())


def test_paging_explains_when_requested_page_cannot_be_reloaded(tmp_path):
    async def verify():
        ui, search = build_ui(tmp_path)
        event = await more_results_event(ui)
        hit = search.return_value[0][0]
        search.return_value = ([hit], object())
        ui.live_views.clear()

        await ui.callback(event)

        rendered = event.message.edit_text.await_args.args[0]
        assert "The requested page is no longer available." in rendered
        assert "Tap Search further to check for more matches." in rendered
        assert "Results 1–1 of 1 collected" in rendered
        assert search.await_count == 2

    asyncio.run(verify())


@pytest.mark.parametrize("invalid_part", ["chat", "chat_type", "bot", "sender", "text"])
def test_paging_with_missing_view_rejects_untrusted_cards(tmp_path, invalid_part):
    async def verify():
        ui, search = build_ui(tmp_path)
        event = await more_results_event(ui)
        ui.live_views.clear()
        if invalid_part == "chat":
            event.message.chat.id = 8
        elif invalid_part == "chat_type":
            event.message.chat.type = "group"
        elif invalid_part == "bot":
            event.message.from_user.id = 100
        elif invalid_part == "sender":
            event.from_user.id = 8
        else:
            event.message.text = "Unrelated bot message"

        await ui.callback(event)

        search.assert_awaited_once_with("crew", None)
        event.message.edit_text.assert_not_awaited()
        assert event.answer.await_args.kwargs["show_alert"] is True

    asyncio.run(verify())

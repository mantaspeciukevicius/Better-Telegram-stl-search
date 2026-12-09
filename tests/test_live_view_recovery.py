import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

from app.bot import UI
from app.database import Database


def build_ui(tmp_path, *, count=14):
    hits = []
    for post in range(1, count + 1):
        extension = "stl" if post < count else "zip"
        row = (post, f"https://t.me/example/{post}", f"crew-{post}.{extension}",
               extension, "application/octet-stream", post, "", "2026-12-01")
        hits.append((row, "Example group"))
    reader = SimpleNamespace(account_id=7, account_label="Example reader",
                             personal_files_page=AsyncMock(return_value=(hits, None)))
    ui = UI(SimpleNamespace(id=99), Database(tmp_path / "views.sqlite"),
            SimpleNamespace(owner_id=7, public_search_user_id=8))
    ui.inventory = SimpleNamespace(readers={"primary": reader})
    return ui, reader.personal_files_page


def more_results_button(rendered):
    return next(button for row in rendered.kwargs["reply_markup"].inline_keyboard
                for button in row if button.text == "More results")


async def more_results_event(ui, *, stl=False):
    requester = SimpleNamespace(id=7)
    command = SimpleNamespace(from_user=requester, answer=AsyncMock())
    await ui.personal_search(command, "crew", stl=stl)
    rendered = command.answer.call_args
    more = more_results_button(rendered)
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


def test_paging_restores_a_deeper_page_with_document_continuations(tmp_path):
    async def verify():
        ui, search = build_ui(tmp_path, count=37)
        context_search = AsyncMock(return_value=[])
        ui.inventory.readers["primary"].context_files = context_search
        event = await more_results_event(ui)
        for _ in range(2):
            await ui.callback(event)
            rendered = event.message.edit_text.await_args
            event.message.text = rendered.args[0]
            event.data = more_results_button(rendered).callback_data
        assert "Results 21–30 of 37 collected" in event.message.text
        hits = search.return_value[0]
        first_cursor, second_cursor, remaining_cursor = object(), object(), object()
        search.side_effect = [(hits[:11], first_cursor), (hits[11:22], second_cursor),
                              (hits[22:33], remaining_cursor)]
        ui.live_views.clear()

        await ui.callback(event)

        rendered = event.message.edit_text.await_args.args[0]
        assert "Reloaded this search. Result order may have changed." in rendered
        assert "Results 31–33 of 33 collected" in rendered
        assert "The requested page is no longer available." not in rendered
        expected = [call("crew", None), call("crew", None), call("crew", first_cursor),
                    call("crew", second_cursor)]
        assert search.await_args_list == expected
        context_search.assert_not_awaited()

        await ui.callback(event)

        assert "Results 31–33 of 33 collected" in event.message.edit_text.await_args.args[0]
        assert search.await_args_list == expected
        context_search.assert_not_awaited()

    asyncio.run(verify())


def test_paging_limits_replay_without_automatically_searching_context(tmp_path):
    async def verify():
        ui, search = build_ui(tmp_path)
        event = await more_results_event(ui)
        context_search = AsyncMock(return_value=[])
        ui.inventory.readers["primary"].context_files = context_search
        hits = search.return_value[0]
        cursors = [object() for _ in range(6)]
        responses = [([], cursors[0])]
        responses.extend(([hit], cursor) for hit, cursor in zip(hits, cursors[1:]))
        search.side_effect = responses
        ui.live_views.clear()

        await ui.callback(event)

        rendered = event.message.edit_text.await_args.args[0]
        assert "Results 1–5 of 5 collected" in rendered
        assert "The requested page is no longer available." in rendered
        assert "Tap Search further to check for more matches." not in rendered
        expected = [call("crew", None), call("crew", None)]
        expected.extend(call("crew", cursor) for cursor in cursors[:-1])
        assert search.await_args_list == expected
        context_search.assert_not_awaited()

    asyncio.run(verify())


@pytest.mark.parametrize("reader_failed", [False, True])
def test_paging_explains_when_requested_page_cannot_be_reloaded(tmp_path, reader_failed):
    async def verify():
        ui, search = build_ui(tmp_path)
        event = await more_results_event(ui)
        hit = search.return_value[0][:1]
        cursor = object()
        if reader_failed:
            search.side_effect = [(hit, cursor), OSError("reader unavailable")]
        else:
            search.return_value = (hit, None)
        ui.live_views.clear()

        await ui.callback(event)

        rendered = event.message.edit_text.await_args.args[0]
        assert "The requested page is no longer available." in rendered
        assert ("Tap Search further to check for more matches." in rendered) == reader_failed
        assert "Results 1–1 of 1 collected" in rendered
        expected = [call("crew", None), call("crew", None)]
        if reader_failed:
            expected.append(call("crew", cursor))
        assert search.await_args_list == expected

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

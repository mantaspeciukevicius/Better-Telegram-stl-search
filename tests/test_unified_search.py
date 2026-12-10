import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.bot import UI
from app.database import Database


def hit(post_id, filename):
    return ((post_id, f"https://t.me/live_models/{post_id}", filename, "stl", None,
             post_id, "", "2026-12-08"), "Live models")


def fixture(tmp_path):
    db = Database(tmp_path / "index.sqlite")
    db.source(50, "indexed_models", "Indexed models", "channel", True, "test")
    db.store_page(50, [(1, "https://t.me/indexed_models/1", "Old bolter.stl", "stl", None,
                        1001, "", "2025-01-01")])
    db.allow_private(-55, "primary")
    db.source(-55, "", "Private models", "group", False, "test", reader="primary", private=True)
    db.store_page(-55, [(5, "", "Private bolter.stl", "stl", None, 1002, "", "2025-01-02")])
    return db


def test_index_appears_first_and_merges_with_live_in_one_message(tmp_path):
    async def verify():
        ui = UI(SimpleNamespace(token="test-token"), fixture(tmp_path), SimpleNamespace(owner_id=1))
        reply = SimpleNamespace(edit_text=AsyncMock())
        message = SimpleNamespace(from_user=SimpleNamespace(id=1), answer=AsyncMock(return_value=reply))

        async def live_page(query, cursor):
            assert query == "bolter" and cursor is None
            initial = message.answer.call_args.args[0]
            assert "Old bolter.stl" in initial and "Checking Telegram" in initial
            return [hit(10, "New bolter.stl")], None

        reader = SimpleNamespace(account_id=1, account_label="Owner", personal_files_page=live_page)
        ui.inventory = SimpleNamespace(readers={"primary": reader})
        await ui.personal_search(message, "bolter")
        message.answer.assert_awaited_once()
        reply.edit_text.assert_awaited_once()
        text = reply.edit_text.call_args.args[0]
        assert "Old bolter.stl" in text and "New bolter.stl" in text and "Private bolter.stl" in text

    asyncio.run(verify())


def test_search_further_fetches_native_continuation_for_each_reader(tmp_path):
    async def verify():
        db = Database(tmp_path / "empty.sqlite")
        ui = UI(None, db, SimpleNamespace(owner_id=1))
        first = AsyncMock(side_effect=[([hit(1, "New bolter.stl")], "native-1"),
                                      ([hit(2, "Older bolter.stl")], None)])
        second = AsyncMock(side_effect=[([], "native-2"), ([hit(3, "Spare bolter.stl")], None)])
        ui.inventory = SimpleNamespace(readers={
            "primary": SimpleNamespace(account_id=1, account_label="Owner", personal_files_page=first),
            "reader2": SimpleNamespace(account_id=2, account_label="Second", personal_files_page=second),
        })
        message = SimpleNamespace(from_user=SimpleNamespace(id=1), answer=AsyncMock(), edit_text=AsyncMock())
        await ui.personal_search(message, "bolter")
        markup = message.answer.call_args.kwargs["reply_markup"]
        button = next(b for row in markup.inline_keyboard for b in row if b.text == "Search further")
        event = SimpleNamespace(data=button.callback_data, from_user=SimpleNamespace(id=2),
                                answer=AsyncMock(), message=message)
        await ui.callback(event)
        assert first.await_count == second.await_count == 1
        event.from_user.id = 1
        await ui.callback(event)
        first.assert_awaited_with("bolter", "native-1")
        second.assert_awaited_with("bolter", "native-2")
        text = message.edit_text.call_args.args[0]
        assert "Added 2 more matches." in text and "Older bolter.stl" in text and "Spare bolter.stl" in text
        markup = message.edit_text.call_args.kwargs["reply_markup"]
        assert all(b.text != "Search further" for row in markup.inline_keyboard for b in row)

    asyncio.run(verify())


def test_secondary_cannot_see_owner_private_index(tmp_path):
    async def verify():
        ui = UI(None, fixture(tmp_path), SimpleNamespace(owner_id=1, public_search_user_id=2))
        owner_search = AsyncMock()
        second_search = AsyncMock(return_value=([], None))
        ui.inventory = SimpleNamespace(readers={
            "primary": SimpleNamespace(account_id=1, account_label="Owner", personal_files_page=owner_search),
            "reader2": SimpleNamespace(account_id=2, account_label="Secondary", personal_files_page=second_search),
        })
        reply = SimpleNamespace(edit_text=AsyncMock())
        message = SimpleNamespace(from_user=SimpleNamespace(id=2), answer=AsyncMock(return_value=reply))
        await ui.personal_search(message, "bolter")
        owner_search.assert_not_called()
        second_search.assert_awaited_once_with("bolter", None)
        assert "Old bolter.stl" in reply.edit_text.call_args.args[0]
        assert "Private bolter.stl" not in message.answer.call_args.args[0]
        assert "Private bolter.stl" not in reply.edit_text.call_args.args[0]

    asyncio.run(verify())


def test_live_search_falls_back_to_linked_context_when_no_files_match(tmp_path):
    async def verify():
        ui = UI(None, Database(tmp_path / "context.sqlite"), SimpleNamespace(owner_id=1))
        row, title = hit(8, "part.stl")
        context = AsyncMock(return_value=[((*row[:6], "\n[Linked reply]\nExample Studio", row[7]), title)])
        reader = SimpleNamespace(account_id=1, account_label="Owner",
                                 personal_files_page=AsyncMock(return_value=([], None)), context_files=context)
        ui.inventory = SimpleNamespace(readers={"primary": reader})
        message = SimpleNamespace(from_user=SimpleNamespace(id=1), answer=AsyncMock())
        await ui.personal_search(message, "Example Studio")
        context.assert_awaited_once_with("Example Studio")
        assert "part.stl" in message.answer.call_args.args[0]
        assert "Linked reply" in message.answer.call_args.args[0]
        assert message.answer.call_args.kwargs["reply_markup"].inline_keyboard[0][0].url.endswith("/8")

    asyncio.run(verify())

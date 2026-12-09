import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.bot import UI
from app.database import Database
from app.search import rank


def document(message, name, ext="stl", caption="", link=""):
    return message, link, name, ext, None, 100, caption, "2026-01-01"


@pytest.mark.parametrize("scope,extension", [("joined", "stl"), ("both", "zip")])
def test_candidate_caps_apply_after_membership_and_type_filters(tmp_path, scope, extension):
    db = Database(tmp_path / "index.sqlite")
    db.source(1, "models_joined", "Joined", "group", False, "test")
    db.source(2, "models_other", "Other", "channel", True, "test")
    filename = "historical reenactment model from workshop final.stl"
    db.store_page(1, [document(1, filename)])
    db.store_page(2, [document(i, f"reenactment model.{extension}", extension) for i in range(1, 2011)])
    rows = db.results("reenactment model", stl_only=True, scope=scope)
    assert [row["filename"] for row in rows] == [filename]


def test_full_filename_exact_match_filters_explicit_extension():
    assert rank("RenaultFT17.stl", "Renault_FT17.STL", "", "stl")[1] == "Exact filename"
    assert rank("RenaultFT17.stl", "RenaultFT17.zip", "", "zip") is None


def test_exact_archive_ranks_above_partial_stl(tmp_path):
    db = Database(tmp_path / "index.sqlite")
    db.source(1, "models_joined", "Joined", "group", False, "test")
    db.store_page(1, [document(1, "Tiny Legends.rar", "rar"), document(2, "Tiny Legends variant.stl")])
    assert [row["filename"] for row in db.results("Tiny Legends")] == [
        "Tiny Legends.rar", "Tiny Legends variant.stl",
    ]


def test_private_scope_separates_results_and_keeps_stored_links(tmp_path):
    db = Database(tmp_path / "index.sqlite")
    db.source(1, "public_models", "Public", "group", False, "test")
    db.allow_private(-2, "primary")
    db.source(-2, "", "Private", "group", False, "test", reader="primary", private=True)
    private_link = "https://t.me/c/24680/1"
    db.store_page(1, [document(1, "armchair.stl")])
    db.store_page(-2, [document(1, "armchair.stl", link=private_link)])
    assert [row["chat"] for row in db.results("armchair", scope="joined")] == [1]
    assert [row["chat"] for row in db.results("armchair", scope="both")] == [1]
    assert [row["link"] for row in db.results("armchair", scope="private")] == [private_link]
    db.set_membership(-2, "primary", False)
    assert db.results("armchair", scope="private") == []


def test_stl_caption_result_has_its_own_count(tmp_path):
    db = Database(tmp_path / "index.sqlite")
    db.source(1, "models_joined", "Joined", "group", False, "test")
    db.store_page(1, [document(1, "armchair.stl", caption="New tank model")])
    text, _ = UI(None, db, SimpleNamespace()).view("tank", stl=True)
    assert "0 STL filename matches" in text
    assert "STL attachments matched by caption (1)" in text


def test_callback_keys_differ_across_restarts(tmp_path):
    db = Database(tmp_path / "index.sqlite")
    old = UI(None, db, SimpleNamespace())
    new = UI(None, db, SimpleNamespace())
    old.view("tiny legends")
    new.view("benchy")
    assert old.views.keys().isdisjoint(new.views.keys())


def test_watch_respects_scope_and_sends_one_digest(tmp_path):
    db = Database(tmp_path / "index.sqlite")
    db.source(1, "models_joined", "Joined", "group", False, "test")
    db.source(2, "models_other", "Other", "channel", True, "test")
    bot = SimpleNamespace(send_message=AsyncMock())
    ui = UI(bot, db, SimpleNamespace(owner_id=123, watch_interval_hours=12))
    ui.watch("benchy", stl=True, archives=False, scope="joined")
    ui.watch("chair", scope="joined")
    db.store_page(1, [
        document(1, "benchy first.stl"), document(2, "benchy second.stl"),
        document(3, "benchy archive.zip", "zip"), document(4, "chair.stl"),
    ])
    db.store_page(2, [document(1, "benchy excluded.stl")])

    asyncio.run(ui.notify_watches())
    asyncio.run(ui.notify_watches())

    bot.send_message.assert_awaited_once()
    text = bot.send_message.await_args.args[1]
    for filename in ("benchy first.stl", "benchy second.stl", "chair.stl"):
        assert filename in text
    assert "benchy archive.zip" not in text
    assert "benchy excluded.stl" not in text

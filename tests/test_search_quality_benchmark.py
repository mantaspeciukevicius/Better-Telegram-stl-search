import json
from pathlib import Path

import pytest

from scripts.search_quality import evaluate, native_union, score


def test_example_scores_partial_coverage_and_paired_comparisons():
    data = json.loads(Path("benchmarks/search-quality-example.json").read_text())
    report = evaluate(data)
    scores = report["cases"]["public-exact-filename"]["scores"]
    assert scores["telegram_combined"]["correct_hits"] == 2
    assert scores["telegram_combined"]["working_links"] == 2
    assert scores["telegram_combined"]["first_useful_seconds"] == 3
    assert scores["telemetry"]["links_checked"] == 0
    assert scores["telemetry"]["first_useful_seconds"] is None
    private = report["cases"]["private-linked-caption"]
    assert "telegram_combined" in private["missing_runs"]
    assert "telegramdb" not in private["missing_runs"]
    assert report["paired_against_searchbot"]["telegram_combined"]["median_seconds_saved"] == 1
    assert report["summary"]["searchbot"]["mean_recall"] == 1
    assert evaluate(data, limit=1)["cases"]["public-exact-filename"]["scores"]["searchbot"]["correct_hits"] == 1


def test_public_comparison_cannot_include_private_queries():
    data = {"cases": [{"id": "private", "targets": [{"id": "a", "filenames": ["a.zip"]}]}],
            "runs": [{"case": "private", "provider": "telegramdb", "results": []}]}
    with pytest.raises(ValueError, match="only applicable to public"):
        evaluate(data)


def test_basic_group_post_has_account_local_identity():
    url = "tg://openmessage?chat_id=10&message_id=200"
    expected = [{"id": "correct", "urls": [{"url": url, "reader": "telegram1"}]}]
    wrong = {"url": "tg://openmessage?chat_id=50&message_id=9", "reader": "telegram1"}
    other_reader = {"url": url, "reader": "telegram2"}
    exact = {"url": url, "reader": "telegram1"}
    assert score([wrong, other_reader], expected, limit=20)["correct_hits"] == 0
    assert score([exact], expected, limit=20)["correct_hits"] == 1
    assert native_union([[exact], [other_reader]]) == [exact, other_reader]
    with pytest.raises(ValueError, match="Basic group post URLs need"):
        score([{"url": url}], expected, limit=20)


def test_exact_url_does_not_fall_back_to_a_filename():
    expected = [{"id": "piece", "urls": ["https://t.me/fixture/1"], "filenames": ["piece.stl"]}]
    wrong = {"url": "https://t.me/fixture/2", "filename": "piece.stl"}
    right = {"url": "https://t.me/fixture/1?single", "filename": "piece.stl"}
    assert score([wrong], expected, limit=20)["correct_hits"] == 0
    assert score([right], expected, limit=20)["correct_hits"] == 1
    comment = {"url": "https://t.me/fixture/1?comment=7", "filename": "piece.stl"}
    assert score([comment], expected, limit=20)["correct_hits"] == 0


def test_combined_baseline_keeps_ranks_before_checking_outcomes():
    first = {"url": "https://t.me/fixture/1", "opens": False}
    unrelated = {"url": "https://t.me/fixture/3", "opens": False}
    late_alias = {"url": "https://t.me/fixture/2", "opens": True, "seen_seconds": 40}
    late_duplicate = {"url": "https://t.me/fixture/1?single", "opens": True, "seen_seconds": 41}
    assert native_union([[first], [unrelated, late_alias, late_duplicate]]) == [first, unrelated, late_alias]
    targets = [{"id": "file", "urls": [first["url"], late_alias["url"]]}]
    data = {"cases": [{"id": "c", "targets": targets}],
            "runs": [{"case": "c", "provider": provider, "results": results}
                     for provider, results in (("telegram1", [first]),
                                               ("telegram2", [unrelated, late_alias, late_duplicate]),
                                               ("telegram3", []))]}
    result = evaluate(data, limit=1)["cases"]["c"]["scores"]["telegram_combined"]
    assert result["correct_hits"] == 1 and result["working_links"] == 0
    assert result["first_useful_seconds"] is None

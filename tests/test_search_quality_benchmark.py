import json
from pathlib import Path

import pytest

from scripts.search_quality import evaluate, native_union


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


def test_native_union_prefers_working_copy_when_time_is_unknown():
    rows = native_union([[{"filename": "a.zip", "opens": True, "seen_seconds": None}],
                         [{"filename": "a.zip", "opens": True, "seen_seconds": 1}]],
                        [{"id": "same", "filenames": ["a.zip"]}])
    assert len(rows) == 1 and rows[0]["seen_seconds"] == 1

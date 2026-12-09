"""Score recorded Telegram file searches without connecting to any service."""
import argparse
import json
import math
import statistics
from itertools import zip_longest
from pathlib import Path
from urllib.parse import urlsplit

from app.search import normalize

NATIVE = ("telegram1", "telegram2", "telegram3")
PUBLIC = ("telegramdb", "telemetry")
PROVIDERS = ("searchbot", *NATIVE, *PUBLIC)


def post_key(url):
    """Treat Telegram post links with different UI query parameters as one post."""
    link = urlsplit(url)
    return (link.scheme.lower(), link.netloc.lower(), link.path.rstrip("/")) if url else None


def target_id(result, targets):
    url = post_key(result.get("url", ""))
    filename = result.get("filename", "").strip().casefold()
    # An explicitly labeled post wins if filenames are ambiguous.
    if url:
        for target in targets:
            if url in {post_key(link) for link in target.get("urls", ())}:
                return target["id"]
    candidates = [target["id"] for target in targets
                  if filename and filename in {name.strip().casefold() for name in target.get("filenames", ())}]
    return candidates[0] if len(candidates) == 1 else None


def native_union(runs, targets):
    """Round-robin the original result lists, grouping verified duplicate identities."""
    combined = {}
    for group in zip_longest(*runs):
        for row in group:
            if row is None:
                continue
            key = target_id(row, targets) or post_key(row.get("url", ""))
            if key is None:
                key = ("file", normalize(row.get("filename", "")), row.get("size")) if row.get("size") else object()
            previous = combined.get(key)
            if previous is None or (row.get("opens") is True and previous.get("opens") is not True):
                combined[key] = row
            elif previous.get("opens") is True and row.get("opens") is True:
                current_time, previous_time = row.get("seen_seconds"), previous.get("seen_seconds")
                if current_time is not None and (previous_time is None or current_time < previous_time):
                    combined[key] = row
    return list(combined.values())


def score(results, targets, limit, *, time_results=None):
    top = results[:limit]
    hit_ids = {match for row in top if (match := target_id(row, targets))}
    checked = [row for row in top if row.get("opens") is not None]
    useful = [row["seen_seconds"] for row in (top if time_results is None else time_results)
              if row.get("opens") is True and row.get("seen_seconds") is not None and target_id(row, targets)]
    return {
        "correct_hits": len(hit_ids),
        "expected_hits": len(targets),
        "recall": len(hit_ids) / len(targets),
        "links_checked": len(checked),
        "working_links": sum(row["opens"] is True for row in checked),
        "first_useful_seconds": min(useful, default=None),
    }


def evaluate(data, limit=20):
    cases = {}
    for case in data["cases"]:
        key = case["id"]
        targets = case["targets"]
        ids = {target["id"] for target in targets}
        if key in cases or not ids or len(ids) != len(targets) or "" in ids:
            raise ValueError(f"{key}: cases and target IDs must be unique and nonempty")
        if any(not (target.get("urls") or target.get("filenames")) for target in targets):
            raise ValueError(f"{key}: each target needs a filename or post URL")
        cases[key] = case

    runs = {}
    for run in data["runs"]:
        case = cases[run["case"]]
        provider = run["provider"]
        key = (case["id"], provider)
        if provider not in PROVIDERS or key in runs:
            raise ValueError(f"{key}: unknown provider or duplicate run")
        if provider in PUBLIC and not case.get("public"):
            raise ValueError(f"{key}: public discovery is only applicable to public cases")
        start = run.get("start_seconds", 0)
        if type(start) not in (int, float) or not math.isfinite(start) or start < 0:
            raise ValueError(f"{key}: invalid start_seconds")
        results = []
        for source in run["results"]:
            if source.get("opens") is not None and type(source["opens"]) is not bool:
                raise ValueError(f"{key}: opens must be true, false, or null")
            row = dict(source)
            elapsed = row.get("seen_seconds")
            if elapsed is not None:
                if type(elapsed) not in (int, float) or not math.isfinite(elapsed) or elapsed < 0:
                    raise ValueError(f"{key}: invalid seen_seconds")
                row["seen_seconds"] = start + elapsed
            results.append(row)
        runs[key] = results

    report = {"top": limit, "cases": {}, "summary": {}}
    totals = {}
    for key, case in cases.items():
        applicable = ("searchbot", *NATIVE, "telegram_combined", *(PUBLIC if case.get("public") else ()))
        observations = {provider: runs[(key, provider)] for provider in applicable if (key, provider) in runs}
        combined_timing = None
        if all(provider in observations for provider in NATIVE):
            observations["telegram_combined"] = native_union(
                [observations[provider] for provider in NATIVE], case["targets"])
            visible_targets = {target_id(row, case["targets"]) for row in observations["telegram_combined"][:limit]}
            combined_timing = [row for provider in NATIVE for row in observations[provider]
                               if target_id(row, case["targets"]) in visible_targets]
        metrics = {}
        for provider in applicable:
            totals.setdefault(provider, []).append(None)
            if provider in observations:
                result = score(observations[provider], case["targets"], limit,
                               time_results=combined_timing if provider == "telegram_combined" else None)
                totals[provider][-1] = metrics[provider] = result
        report["cases"][key] = {
            "scores": metrics,
            "missing_runs": [provider for provider in applicable if provider not in metrics],
        }

    for provider, rows in totals.items():
        recorded = [row for row in rows if row is not None]
        if not recorded:
            continue
        checked = sum(row["links_checked"] for row in recorded)
        times = [row["first_useful_seconds"] for row in recorded if row["first_useful_seconds"] is not None]
        report["summary"][provider] = {
            "cases_recorded": len(recorded),
            "cases_applicable": len(rows),
            "mean_recall": statistics.mean(row["recall"] for row in recorded),
            "working_link_rate": sum(row["working_links"] for row in recorded) / checked if checked else None,
            "links_checked": checked,
            "median_first_useful_seconds": statistics.median(times) if times else None,
            "timed_cases": len(times),
        }
    report["paired_against_searchbot"] = {}
    for provider in ("telegram_combined", *PUBLIC):
        pairs = [(case["scores"]["searchbot"], case["scores"][provider]) for case in report["cases"].values()
                 if {"searchbot", provider} <= case["scores"].keys()]
        if not pairs:
            continue
        timed = [(bot["first_useful_seconds"], other["first_useful_seconds"]) for bot, other in pairs
                 if bot["first_useful_seconds"] is not None and other["first_useful_seconds"] is not None]
        bot_links = sum(bot["links_checked"] for bot, _ in pairs)
        baseline_links = sum(other["links_checked"] for _, other in pairs)
        report["paired_against_searchbot"][provider] = {
            "shared_cases": len(pairs),
            "searchbot_mean_recall": statistics.mean(bot["recall"] for bot, _ in pairs),
            "baseline_mean_recall": statistics.mean(other["recall"] for _, other in pairs),
            "searchbot_working_link_rate": (
                sum(bot["working_links"] for bot, _ in pairs) / bot_links if bot_links else None
            ),
            "baseline_working_link_rate": (
                sum(other["working_links"] for _, other in pairs) / baseline_links if baseline_links else None
            ),
            "searchbot_links_checked": bot_links,
            "baseline_links_checked": baseline_links,
            "both_timed_cases": len(timed),
            "median_seconds_saved": statistics.median(other - bot for bot, other in timed) if timed else None,
        }
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observations", type=Path)
    parser.add_argument("--top", type=int, default=20)
    args = parser.parse_args()
    if args.top < 1:
        parser.error("--top must be positive")
    try:
        report = evaluate(json.loads(args.observations.read_text()), args.top)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(2, f"Benchmark input error: {error}\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()

"""Score recorded Telegram file searches without connecting to any service."""
import argparse
import json
import math
import statistics
from itertools import zip_longest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from app.search import normalize

NATIVE = ("telegram1", "telegram2", "telegram3")
PUBLIC = ("telegramdb", "telemetry")
PROVIDERS = ("searchbot", *NATIVE, *PUBLIC)


def post_key(url, reader=None):
    """Canonical post identity, including account-local basic group IDs."""
    if not url:
        return None
    link = urlsplit(url)
    scheme, host = link.scheme.lower(), link.netloc.lower()
    if scheme == "tg" and host == "openmessage":
        params = parse_qs(link.query)
        ids = [params.get(field, []) for field in ("chat_id", "message_id")]
        if reader not in NATIVE or any(len(values) != 1 or not values[0].isdigit() for values in ids):
            raise ValueError("Basic group post URLs need chat_id, message_id, and a reader (telegram1, telegram2, or telegram3)")
        return ("basic", reader, *(int(values[0]) for values in ids))
    if scheme in {"http", "https"} and host:
        if host in {"t.me", "telegram.me", "telegram.dog"}:
            params = parse_qs(link.query)
            qualifiers = tuple((name, tuple(params[name])) for name in ("comment", "thread") if name in params)
            return (scheme, host, link.path.rstrip("/"), qualifiers)
        return (scheme, host, link.path.rstrip("/"), link.query)
    raise ValueError("Expected an HTTP(S) post URL or a Telegram basic group post link")


def target_post_key(entry):
    if isinstance(entry, str):
        return post_key(entry)
    return post_key(entry["url"], entry.get("reader"))


def target_id(result, targets):
    url = post_key(result.get("url", ""), result.get("reader"))
    filename = result.get("filename", "").strip().casefold()
    # An explicitly labeled post wins if filenames are ambiguous.
    if url:
        for target in targets:
            if url in {target_post_key(link) for link in target.get("urls", ())}:
                return target["id"]
    candidates = [target["id"] for target in targets
                  if not target.get("urls") and filename
                  and filename in {name.strip().casefold() for name in target.get("filenames", ())}]
    return candidates[0] if len(candidates) == 1 else None


def native_union(runs):
    """Round-robin original ranks and keep the first occurrence of each known post."""
    combined = {}
    for group in zip_longest(*runs):
        for row in group:
            if row is None:
                continue
            key = post_key(row.get("url", ""), row.get("reader"))
            if key is None and row.get("filename") and row.get("size"):
                key = ("file", normalize(row["filename"]), row["size"])
            combined.setdefault(key if key is not None else object(), row)
    return list(combined.values())


def score(results, targets, limit):
    top = results[:limit]
    hit_ids = {match for row in top if (match := target_id(row, targets))}
    checked = [row for row in top if row.get("opens") is not None]
    useful = [row["seen_seconds"] for row in top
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
        known_urls = {}
        for target in targets:
            for url in target.get("urls", ()):
                post = target_post_key(url)
                if post is None or known_urls.setdefault(post, target["id"]) != target["id"]:
                    raise ValueError(f"{key}: each target post URL must identify exactly one known file")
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
            if provider in NATIVE:
                row["reader"] = provider
            post_key(row.get("url", ""), row.get("reader"))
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
        if all(provider in observations for provider in NATIVE):
            observations["telegram_combined"] = native_union([observations[provider] for provider in NATIVE])
        metrics = {}
        for provider in applicable:
            totals.setdefault(provider, []).append(None)
            if provider in observations:
                result = score(observations[provider], case["targets"], limit)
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

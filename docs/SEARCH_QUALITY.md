# Search quality benchmark

Compare the same known-file queries across SearchBot, Telegram's built-in Files search, and public discovery tools. The scorer works offline and publishes nothing. The example uses simulated observations and does not establish real-world parity.

## Run the example

From a checkout with the project's Python dependencies installed:

```bash
python -m scripts.search_quality benchmarks/search-quality-example.json
```

With Docker:

```bash
docker build -t searchbot-benchmark .
docker run --rm --network none -v "$PWD/benchmarks:/fixtures:ro" searchbot-benchmark \
  python -m scripts.search_quality /fixtures/search-quality-example.json
```

## Record a comparison

1. Copy the example into `data/search-quality-local.json`. Keep real account data, private links, and observation files under the ignored `data/` directory.
2. Choose about 20–30 exact-name, alias, generic-name, older, duplicate, and inaccessible-link cases. Mark a case `public: true` only if its query and expected posts can be used in public discovery tools. One target ID can list alternate filenames or verified posts for the same file. When you supply expected URLs, score that target by those URLs. For a basic group, list each known post in the form `{"url":"tg://openmessage?chat_id=123&message_id=456","reader":"telegram1"}`. Use the same reader field on SearchBot results with basic-group links. Native runs infer the reader from the provider.
3. For each query, record results in the order shown. Use `searchbot` and `telegram1`, `telegram2`, `telegram3` for the same three accounts. For public cases, record `telegramdb` and `telemetry` where available. Record an actual empty run with `"results": []`. Omit an unavailable run. Apply the same result or time budget to all tools and record which SearchBot buttons or public discovery steps you used.
4. Record whether each result opened the actual attachment post from the intended account. Use `opens: true` for a verified open, `false` for a failed open, and `null` for untested links. Record `seen_seconds` from starting that tool until the result appeared. For sequential native-account searches, set `start_seconds` to accumulated time since starting the first account. For parallel searches, use zero.
5. Score your observations with `python -m scripts.search_quality data/search-quality-local.json`. The output keys use case IDs and omit the original filenames and links.

## Read the report

- **Correct hits and recall** count distinct expected files among the top 20 by default. Change the cutoff with `--top`.
- **Working link rate** uses checked results only. Compare the number of checked links alongside the rate.
- **Time to first useful result** is when the first known match with a verified working link appeared. Untimed or missing matches are excluded from the median, and the report gives the number of timed cases.
- **Combined Telegram baseline** interleaves the three native result lists by their original rank and keeps the first copy of known duplicate posts. When a result has no link, filename and size serve as the duplicate key. Link checks, timing, and expected answers are used after selecting the top results. The baseline requires all three account runs.
- **Paired comparison** compares SearchBot with the combined native results or each public provider on shared cases. It reports recall and median seconds saved where both runs were timed. Public discovery counts as a hit only when it leads to a known attachment.

See the [TelegramDB](https://bellingcat.gitbook.io/toolkit/more/all-tools/telegramdb) and [Telemetry](https://bellingcat.gitbook.io/toolkit/more/all-tools/telemetry) entries in Bellingcat's toolkit for the public discovery baselines.

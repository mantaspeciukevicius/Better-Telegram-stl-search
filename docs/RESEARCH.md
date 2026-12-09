# Feasibility research

Probe date 2026-12-08. The table records a point-in-time comparison of public directories. The query listed as `3d modeli` was run in Cyrillic during the original probe. The current benchmark uses the Latin spelling.

## Live directory baseline

Eight queries in order: STL, Warhammer miniatures, Renault FT17, Historical miniatures, FPV TPU mount, RunCam Phoenix 2, 3d modeli, Modele 3D.

| Endpoint | HTTP | Result rows in query order | Observed seconds |
|---|---|---|---|
| TGDirectory channels | 200 | 10, 0, 0, 0, 0, 0, 0, 0 | 0.29–2.47 |
| TGDirectory posts | 200 | 50, 0, 0, 0, 0, 0, 6, 1 | 0.12–1.48 |
| TGDen catalog | 403 | unavailable | 0.05–0.08 |
| Telediscover search | 403 | unavailable | 0.04–0.09 |

These counts are rows, including duplicate sources. Directory results alone establish neither Telegram accessibility nor attachment relevance. TGDirectory documents anonymous automated access, 60 requests/minute and 1,000/day, caching and Retry-After. Telediscover documents an anonymous API. A 403 excludes a provider from production until it works through a documented route. No charges were incurred.

- [TGDirectory limits](https://telegramdirectory.tech/ai-agents)
- [Telediscover API](https://telediscover.com/docs/api)
- [Bellingcat TelegramDB](https://bellingcat.gitbook.io/toolkit/more/all-tools/telegramdb) lists a manual free bot with a limited result tier. Keep it manual.
- [Bellingcat Telemetry](https://bellingcat.gitbook.io/toolkit/more/all-tools/telemetry) requires registration for free manual search. Automated free access was not established.
- General search engines and HTML directories have no verified free automation route selected for this deployment. Native recommendations and public references provide an independent route.

## Repository inventory

GitHub API metadata and source trees checked directly. Dates are last reported pushes. Nothing was installed or copied from the application repositories.

| Repository | Status/license | Architecture to evaluate |
|---|---|---|
| [Telegram-Search-Engine](https://github.com/Brooksolomon/Telegram-Search-Engine) | 2026-07-23, MIT | Telegram graph crawler, database and API layers, separate Ollama analysis |
| [tgindex](https://github.com/usedcplt/tgindex) | 2026-07-06, no SPDX license detected | Source and chat discovery abstraction |
| [tg-radar](https://github.com/bigidulka/tg-radar) | 2026-09-18, MIT | Crawl state and graph with additional agent and migration layers |
| [telfiles](https://github.com/enseitankado/telfiles) | 2026-08-19, no SPDX license detected | Attachment sync, hunter, archive inspection and transfer |
| [teleseek](https://github.com/folivia00/teleseek) | GitHub API 404 | Access and license unverified |
| [tg-history-agent](https://github.com/0717376/tg-history-agent) | 2026-07-28, MIT | Separate indexer, bot, database and agent logic |
| [tgden-api](https://github.com/JustJuice55/tgden-api) | 2026-11-27, MIT | Separate free tool contracts and network layer |
| [mediafinder](https://github.com/EL-Coders/mediafinder) | 2024-05-15, GPL-3.0 | Separate indexing, live indexing, storage and serving plugins |
| [Telethon](https://codeberg.org/Lonami/Telethon) | Git remote reachable | MTProto dependency used through its published package |

## Telegram verification boundary

Official documentation describes contacts.search, messages.getHistory, per-peer messages.search and channel recommendations. Full-text global public post search may authorize Stars and is excluded entirely. Public hashtag search shares that RPC and is also omitted from runtime. Directory entries and graph edges are only leads. Each must resolve to a currently public channel or supergroup before scanning.

The authenticated benchmark remains pending a dedicated user session. Public unjoined history, document-filter behavior, captionless filenames, working links, accessible sources, duplicates after numeric-ID dedup and actual STL counts must be measured with that session before reporting live acceptance. Test with scripts/probe.py.

- [Telegram API terms](https://core.telegram.org/api/terms)
- [Search and filters](https://core.telegram.org/api/search)
- [Recommendations](https://core.telegram.org/api/recommend)

## Source spot checks

- Telegram-Search-Engine's `app/ingestion/telegram_client.py` calls contacts.SearchRequest and wraps requests with throttling and FloodWait handling.
- tgindex implements separate catalog, GitHub, Reddit, recursive and Telegram search providers under `app/crawler/`. Each has external access assumptions to verify before adoption.
- tg-radar's `src/tg_radar/crawler.py` uses public `t.me/s/` previews. Preview-page crawling is outside this app's runtime.
- telfiles' `app/sync.py` iterates Telethon messages and builds public message links. Its source tree includes archive inspection, embedding and transfer modules.
- tg-history-agent's `app/indexer.py` extracts `m.file.name` in a bounded history sweep.
- tgden-api separates its network code and free contract tests. Its open-source license does not establish access to a service endpoint.
- mediafinder's `mfinder/plugins/index.py` handles Pyrogram FloodWait during indexing. It and its live index are GPL-covered.

## Candidate deduplication follow-up

A second TGDirectory run reproduced the row counts. Channel search produced 10 unique usernames and post search produced 26 unique usernames out of 57 rows. The two sets had no overlap in this sample. By query, the posts endpoint yielded 21 unique sources for STL, 4 for 3d modeli, and 1 for Modele 3D. The 31 duplicate post rows were removed by canonicalizing the public username. HTTPX timings ranged from 0.18 to 4.05 seconds across the two endpoints. Some STL directory results were visibly unrelated name substrings. Telegram attachment counts and accessibility remain unmeasured.

Public search results independently supplied two topical, curated leads with current Telegram landing pages: [3D Printing Worldwide](https://t.me/printww) and [Miniatures & Terrain STL](https://t.me/miniaturesterrain). These are editable seeds, and the scanner still verifies their public status and actual attachments. The previews alone do not verify MTProto access or any attachment.

Firecrawl's hosted search and scrape consume credits. Research used public web search, GitHub metadata and raw source, and anonymous endpoint probes to stay within the zero-additional-cost requirement.

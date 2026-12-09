# Architecture

One Python process serves the Aiogram bot and one durable SQLite-backed job queue. The dispatcher checks the sender and private chat before dispatching a command or callback. Each MTProto call observes a minimum interval and a persisted FloodWait deadline.

Candidate sources arrive from native keyword results, documented TGDirectory endpoints, recommendations and public links or forwarded references in sampled attachment posts. Telegram resolves each candidate to a public channel or supergroup. Sources and postings are keyed on numeric Telegram IDs. Graph depth, variants, candidate budget, pages and Telegram request interval are bounded. Stats rank validated sources by observed model attachment counts. Source metadata contains no member lists.

The scanner reads message metadata using an empty query and the per-peer document filter, and indexes Telegram's actual filename attribute. It commits each page and its checkpoint together. Separate recent and historical offsets bound new-item catchup and older backfill. Scans recheck a batch of stale postings for deletion or edits. A rediscovered username for an existing numeric chat ID updates future result links. Sources made private may disappear from results after a failed verification. Renames can only be recognized once the new public username is resolved.

SQLite WAL, full synchronous mode, FTS5 and a trigram table support search. Ranking compares filenames with normalized and compact text. A capped recent fallback supplies approximate fuzzy matches and terms too short for the trigram index. Search is bounded and approximate, even against a very large local index.

The service wakes queued jobs after restart. Scan progress survives mid-page failures by retrying the page. Discovery is replayable and cached. A cancelled job keeps committed pages. The persisted job summary remains available if a completion notification fails. A daily SQLite online backup is produced during the first hourly maintenance tick after midnight UTC.
Saved searches enqueue staggered refresh jobs every twelve hours by default. Scheduled jobs go through the same provider cooldowns and budgets as manual jobs.

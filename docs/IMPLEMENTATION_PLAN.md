# Implementation plan

1. Inspect the Docker host, verify discovery APIs and licenses, and record results.
2. Build the SQLite index, search ranking and resumable public document scanner.
3. Add source discovery, private bot access, bounded jobs, provider cooldowns and result controls.
4. Stage on the Docker host, authenticate a fresh Telegram session, run live probes, then start and restart the Compose service.
5. Collect discovery quality and resource-use measurements, and tune source and scan limits.

Saved queries refresh on a bounded schedule and can also notify after a manual scan. Broader per-query attachment benchmark attribution remains follow-up work. Provider eligibility depends on documented free automation and successful server-side tests.

import asyncio
import json
import time
from urllib.parse import urlparse

import httpx

BASE = "https://telegramchannels.io/api/v1/"


class Directory:
    def __init__(self, db):
        self.db = db
        self.last_request = 0.0

    async def lookup(self, endpoint, query):
        now = time.time()
        cache_key = "posts-with-ids" if endpoint == "posts" else endpoint
        cached = self.db.read(
            "SELECT body FROM provider_cache WHERE provider=? AND query=? AND until>?", (cache_key, query, now)
        )
        if cached:
            return json.loads(cached[0][0])
        if self.db.read("SELECT 1 FROM provider_health WHERE provider='TGDirectory' AND retry>?", (now,)):
            raise RuntimeError("TGDirectory cooldown")
        if self.db.read("SELECT count(*) FROM provider_cache WHERE until>?", (now,))[0][0] >= 100:
            raise RuntimeError("TGDirectory daily cache budget reached")
        await asyncio.sleep(max(0, self.last_request + 1.1 - time.monotonic()))
        self.last_request = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=8) as client:
                response = await client.get(BASE + endpoint, params={"q": query})
            if response.status_code == 429:
                retry = response.headers.get("Retry-After", "")
                delay = int(retry) if retry.isdecimal() and len(retry) < 10 else 3600
                self.db.write("INSERT OR REPLACE INTO provider_health VALUES('TGDirectory','HTTP 429',?)",
                              (now + max(60, delay),))
            response.raise_for_status()
            payload = response.json()
            rows = payload["channels" if endpoint == "channels" else "results"]
            candidates = {}
            for row in rows[:50]:
                if endpoint == "posts":
                    post_url = urlparse(row.get("url") or "")
                    if post_url.hostname not in {"t.me", "www.t.me", "telegram.me"}:
                        continue
                    parts = post_url.path.strip("/").split("/")
                    if parts[0] == "s":
                        parts = parts[1:]
                    if len(parts) != 2 or not parts[1].isascii() or not parts[1].isdigit() or len(parts[1]) > 10:
                        continue
                    username = parts[0]
                    message_id = int(parts[1])
                    if 0 < message_id <= 2147483647:
                        candidates.setdefault(username.lower(), []).append(message_id)
                    continue
                else:
                    username = row.get("username")
                    directory_url = row.get("url")
                    if not isinstance(directory_url, str) or not directory_url.startswith(
                        ("https://telegramchannels.io/", "https://telegramdirectory.tech/")
                    ):
                        directory_url = None
                if isinstance(username, str):
                    candidates[username.lower()] = directory_url
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
            status = f"HTTP {exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
            if status != "HTTP 429":
                self.db.write("INSERT OR REPLACE INTO provider_health VALUES('TGDirectory',?,?)",
                              (status, now + 60))
            raise RuntimeError(status) from None
        self.db.write("INSERT OR REPLACE INTO provider_cache VALUES(?,?,?,?)",
                      (cache_key, query, json.dumps(candidates), now + 86400))
        return candidates

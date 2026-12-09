"""Repeat the anonymous TGDirectory baseline without an authenticated Telegram session."""
import argparse
import asyncio
import json
import time
from urllib.parse import urlparse

import httpx

from app.discovery.telegram import USERNAME
from app.discovery.tgdirectory import BASE

QUERIES = (
    "STL", "Warhammer miniatures", "Renault FT17", "Historical miniatures",
    "FPV TPU mount", "RunCam Phoenix 2", "3d modeli", "Modele 3D",
)


async def run(queries):
    results = []
    async with httpx.AsyncClient(timeout=10) as client:
        for query in queries:
            for endpoint in ("channels", "posts"):
                start = time.monotonic()
                row = {"provider": f"TGDirectory {endpoint}", "query": query, "cost": 0}
                try:
                    response = await client.get(BASE + endpoint, params={"q": query})
                    row["status"] = response.status_code
                    response.raise_for_status()
                    payload = response.json()
                    entries = payload["channels" if endpoint == "channels" else "results"]
                    names = []
                    for entry in entries:
                        name = entry.get("username") or ""
                        if endpoint == "posts":
                            parts = urlparse(entry.get("url") or "").path.strip("/").split("/")
                            if parts[0] == "s":
                                parts = parts[1:]
                            name = parts[0] if len(parts) == 2 and parts[1].isdigit() else ""
                        if USERNAME.fullmatch(name):
                            names.append(name.lower())
                    row.update(rows=len(entries), usernames=sorted(set(names)), duplicates=len(names) - len(set(names)))
                except (httpx.HTTPError, TypeError, KeyError, ValueError) as exc:
                    row["error"] = type(exc).__name__
                row["seconds"] = round(time.monotonic() - start, 2)
                results.append(row)
                if row.get("status") == 429:
                    row["retry_after"] = response.headers.get("Retry-After")
                    return results
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("queries", nargs="*")
    args = parser.parse_args()
    print(json.dumps(asyncio.run(run(args.queries[:8] or QUERIES)), indent=2, ensure_ascii=False))

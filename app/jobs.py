import asyncio
import json
import math
import sqlite3
import time
from collections.abc import Mapping

import yaml
from telethon import errors

from app.discovery.telegram import USERNAME
from app.search import EXTENSIONS, compact, normalize
from app.storage import StorageFullError

DEEP_MODES = {"deepsearch", "deepstl", "deepstlonly", "deepmodels"}
SOURCE_ACCESS_ERRORS = (errors.ChannelInvalidError, errors.ChannelPrivateError, errors.UserNotParticipantError)
RETRY_SOURCE_ERRORS = (errors.FloodWaitError, *SOURCE_ACCESS_ERRORS)


class Jobs:
    def __init__(self, db, telegram, directory, settings, notify, *, network_lock=None):
        self.db, self.directory = db, directory
        self.readers = tuple(telegram.values()) if isinstance(telegram, Mapping) else ((telegram,) if telegram else ())
        self.settings, self.notify = settings, notify
        self.active = None
        self.network_lock = network_lock or asyncio.Lock()
        self.wake = asyncio.Event()
        self.db.write("UPDATE jobs SET state='queued' WHERE state='running'")

    def queue(self, mode, query, scope="both", stl_only=False, archives=True):
        if self.db.read("SELECT count(*) FROM jobs WHERE state IN ('queued','running','paused')")[0][0] >= 5:
            return None
        job_id = self.db.write("INSERT INTO jobs(mode,query,state,created,scope,stl_only,archives) VALUES(?,?,'queued',?,?,?,?)",
                               (mode, query, time.time(), scope, stl_only, archives))
        self.wake.set()
        return job_id

    def cancel(self):
        self.db.write("UPDATE jobs SET state='cancelled' WHERE state IN ('queued','running','paused')")
        if self.active:
            self.active.cancel()

    def dictionary(self):
        return yaml.safe_load(self.settings.keywords_path.read_text()) or {}

    def expand(self, query):
        dictionary = self.dictionary()
        terms = normalize(query)
        for group in dictionary.get("categories", []):
            if compact(query) in {compact(word) for word in group}:
                return list(dict.fromkeys([query, *group]))[:3]
        return [query, *([terms.split()[0]] if len(terms.split()) > 1 and len(terms.split()[0]) >= 3 else [])]

    def cooldowns(self, observed=None):
        stored = {row["provider"]: row["retry"] for row in self.db.read(
            "SELECT provider,retry FROM provider_health WHERE retry>?", (time.time(),)
        )}
        observed = observed or {}
        return {key: max(stored.get(key, 0), observed.get(key, 0)) for key in stored.keys() | observed.keys()}

    @staticmethod
    def provider_id(reader):
        return getattr(reader, "provider", "Telegram")

    def available_readers(self, observed=None, *, turn=0, joined=()):
        waits = self.cooldowns(observed)
        now = time.time()
        ready = [reader for reader in self.readers if waits.get(self.provider_id(reader), 0) <= now]
        if ready:
            start = turn % len(ready)
            ready = ready[start:] + ready[:start]
            ready.sort(key=lambda reader: getattr(reader, "reader", "primary") not in joined)
        return ready

    def postpone(self, observed):
        waits = self.cooldowns(observed)
        now = time.time()
        retry = min((waits[self.provider_id(reader)] for reader in self.readers
                     if waits.get(self.provider_id(reader), 0) > now), default=now + 1)
        raise errors.FloodWaitError(None, capture=max(1, math.ceil(retry - now)))

    async def run(self):
        while True:
            self.wake.clear()
            now = time.time()
            rows = self.db.read("""SELECT * FROM jobs WHERE state='queued' OR
                (state='paused' AND retry_at<=?) ORDER BY id LIMIT 1""", (now,))
            if not rows:
                delay = self.db.read("SELECT min(retry_at) FROM jobs WHERE state='paused'")[0][0]
                try:
                    if delay is None:
                        await self.wake.wait()
                    else:
                        await asyncio.wait_for(self.wake.wait(), max(0.1, delay - now))
                except TimeoutError:
                    pass
                continue
            job = rows[0]
            job_id = job["id"]
            self.db.write("UPDATE jobs SET state='running' WHERE id=?", (job_id,))

            async def perform():
                async with self.network_lock:
                    return await self.execute(job)

            self.active = asyncio.create_task(perform())
            try:
                result = await asyncio.shield(self.active)
                state = "partial" if result.get("errors") else "done"
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    self.active.cancel()
                    await asyncio.gather(self.active, return_exceptions=True)
                    raise
                continue
            except (errors.FloodWaitError, StorageFullError, sqlite3.OperationalError) as exc:
                if isinstance(exc, sqlite3.OperationalError) and getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_FULL:
                    raise
                seconds = max(1, exc.seconds) if isinstance(exc, errors.FloodWaitError) else 900
                reason = "Telegram cooldown" if isinstance(exc, errors.FloodWaitError) else "Storage budget reached"
                self.db.write("UPDATE jobs SET state='paused',retry_at=?,result=? WHERE id=?",
                              (time.time() + seconds, json.dumps({"errors": [reason], "limited": True}), job_id))
                continue
            except Exception as exc:
                state, result = "failed", {"errors": [type(exc).__name__], "limited": True}
            finally:
                self.active = None
            self.db.write("UPDATE jobs SET state=?,result=?,retry_at=0 WHERE id=?", (state, json.dumps(result), job_id))
            try:
                await self.notify(job, result)
            except Exception:
                pass  # The persisted result is available through /status.

    async def schedule_watches(self):
        while True:
            now = time.time()
            can_search = bool(self.available_readers())
            rows = self.db.read(
                """SELECT query,scope,stl_only,archives FROM saved_searches
                WHERE enabled AND next_run<=? AND (scope='private' OR ?)
                ORDER BY next_run LIMIT 1""", (now, can_search)
            )
            if rows:
                query = rows[0][0]
                queued = self.db.read(
                    "SELECT 1 FROM jobs WHERE state IN ('queued','running','paused') AND mode='watch' AND query=?", (query,)
                )
                if queued or self.queue("watch", *tuple(rows[0])):
                    self.db.write("UPDATE saved_searches SET next_run=? WHERE query=?",
                                  (now + self.settings.watch_interval_hours * 3600, query))
            await asyncio.sleep(900)

    async def execute(self, job):
        mode, query = job["mode"], job["query"]
        scope = job["scope"]
        left_chat = {"joined": 0, "unjoined": 1}.get(scope)
        targeted = mode in DEEP_MODES | {"watch"} and compact(query) not in EXTENSIONS
        report = {"providers": [], "discovered": 0, "scanned": 0, "inaccessible": 0,
                  "indexed": 0, "errors": [], "sources": [], "limited": True}
        if scope == "private":
            report["providers"] = ["Approved private index"]
            report["indexed_only"] = True
            return report
        if not self.readers:
            report["errors"].append("No Telegram reader is currently connected")
            return report
        storage = getattr(self.db, "storage", None)
        if storage:
            storage.require_space()
        prior = json.loads(job["progress"]) if job["progress"] else {}
        completed = set(prior.get("completed", []))
        report.update(prior.get("report", {}))
        candidates = dict(prior.get("candidates", {}))
        posts = prior.get("posts", {})
        prepared = prior.get("prepared", False)
        terms = self.expand(query) if mode not in {"index", "similar"} else []
        observed_waits = {}

        def remember_wait(reader, error):
            observed_waits[self.provider_id(reader)] = time.time() + max(1, error.seconds)

        async def resolved_by(choices, name, resolved):
            for reader in choices:
                provider_id = self.provider_id(reader)
                if provider_id not in resolved:
                    try:
                        resolved[provider_id] = await reader.resolve(name)
                    except errors.FloodWaitError as exc:
                        remember_wait(reader, exc)
                        resolved[provider_id] = exc
                    except errors.RPCError as exc:
                        resolved[provider_id] = exc
                yield reader, resolved[provider_id]

        def add(names, origin, depth=0):
            if not isinstance(names, dict):
                names = dict.fromkeys(names)
            for name, url in names.items():
                if USERNAME.fullmatch(name):
                    candidates.setdefault(name.lower(), (origin, url, depth))

        def provider(name):
            if name not in report["providers"]:
                report["providers"].append(name)

        def checkpoint():
            self.db.job_progress(job["id"], {"completed": sorted(completed), "report": report, "candidates": candidates,
                                               "posts": posts, "prepared": prepared})

        try:
            if prepared:
                pass
            elif mode in {"index", "similar"}:
                add([query.lstrip("@")], "manual")
            else:
                if mode in DEEP_MODES | {"watch"}:
                    add([doc["username"] for doc in self.db.results(query, limit=8, scope=scope)], "local matches")
                if targeted:
                    sources = self.db.read("""SELECT s.username FROM sources s JOIN documents d ON d.chat=s.id
                        WHERE s.accessible AND s.visibility='public' AND (? IS NULL OR s.left_chat=?)
                        GROUP BY s.id ORDER BY count(*) DESC LIMIT 3""", (left_chat, left_chat))
                    add([source["username"] for source in sources], "Indexed sources")
                query_terms = set(normalize(query).split())
                for seed in self.dictionary().get("public_sources", []):
                    if any(set(normalize(term).split()) <= query_terms for term in seed["terms"]):
                        provider("Curated public sources")
                        add([seed["username"]], "Curated public sources")
                provider("Telegram contacts.search")
                for turn, term in enumerate(terms):
                    for reader in self.available_readers(observed_waits, turn=turn):
                        try:
                            add(await reader.keywords(term), "Telegram contacts.search")
                            break
                        except errors.FloodWaitError as exc:
                            remember_wait(reader, exc)
                        except errors.RPCError as exc:
                            report["errors"].append(type(exc).__name__)
                            break
                    else:
                        self.postpone(observed_waits)
                if self.directory and scope != "joined":
                    for term in terms[:2]:
                        for endpoint in ("channels", "posts"):
                            name = f"TGDirectory {endpoint}"
                            provider(name)
                            try:
                                leads = await self.directory.lookup(endpoint, term)
                                if endpoint == "posts":
                                    for username, ids in leads.items():
                                        posts[username] = list(dict.fromkeys([*posts.get(username, []), *ids]))[:8]
                                    add(leads.keys(), name)
                                else:
                                    add(leads, name)
                            except RuntimeError as exc:
                                report["errors"].append(f"{name}: {exc}")
            prepared = True
            checkpoint()
            budget = self.settings.sources_per_job
            deferred = set()
            while (candidates.keys() - deferred and report["discovered"] < budget
                   and len(completed) + len(deferred) < 3 * budget):
                # Reserve part of the budget for graph leads instead of exhausting it on directory results.
                available = {name: candidate for name, candidate in candidates.items() if name not in deferred}
                count = len(completed)
                depth = 1 if count >= max(1, budget // 2) else 0
                preferred = "TGDirectory" if count % 2 else "Telegram"
                name = next((key for key, value in available.items()
                             if value[2] == depth and value[0] in {"Curated public sources", "local matches", "Indexed sources"}), None)
                if name is None:
                    name = next((key for key, value in available.items()
                                 if value[2] == depth and value[0].startswith(preferred)), None)
                if name is None:
                    name = next((key for key, value in available.items() if value[2] == depth),
                                next(iter(available)))
                origin, url, depth = available[name]
                if name in completed or self.db.read("SELECT 1 FROM blocked_sources WHERE username=?", (name,)):
                    candidates.pop(name)
                    continue
                joined = {row["reader"] for row in self.db.read("""SELECT m.reader FROM source_memberships m
                    JOIN sources s ON s.id=m.chat WHERE s.username=? AND m.joined""", (name,))}
                readers = self.available_readers(observed_waits, turn=count, joined=joined)
                if not readers:
                    self.postpone(observed_waits)
                recognized = False
                lookup_error = None
                resolved = {}
                async for reader, found in resolved_by(readers, name, resolved):
                    if isinstance(found, errors.FloodWaitError):
                        continue
                    try:
                        if isinstance(found, errors.RPCError):
                            raise found
                        chat = found
                        if not chat:
                            continue
                        recognized = True
                        if (self.db.read("SELECT 1 FROM blocked_sources WHERE chat=?", (chat.id,))
                                or any(source["id"] == chat.id for source in report["sources"])):
                            break
                        kind = "group" if chat.megagroup else "channel"
                        alias = getattr(reader, "reader", "primary")
                        self.db.source(chat.id, chat.username, chat.title, kind, bool(chat.left), origin, url, reader=alias)
                        combined_left = bool(self.db.read("SELECT left_chat FROM sources WHERE id=?", (chat.id,))[0][0])
                        if left_chat == 0 and combined_left:
                            continue  # A different reader may have joined and be able to scan.
                        if left_chat == 1 and combined_left:
                            others = (other for other in readers if other is not reader)
                            async for other, alternative in resolved_by(others, name, resolved):
                                if alternative and not isinstance(alternative, errors.RPCError) and alternative.id == chat.id:
                                    self.db.set_membership(chat.id, getattr(other, "reader", "primary"), not alternative.left)
                                    if not alternative.left:
                                        combined_left = False
                                        break
                        if left_chat == 1 and not combined_left:
                            break
                        source = {"id": chat.id, "username": chat.username, "title": chat.title, "left": combined_left,
                                  "kind": kind, "directory_url": url, "files": 0, "stl": 0, "reader": alias}
                        if mode != "similar" or depth:
                            provider("Telegram document search")
                            if name in posts:
                                provider("TGDirectory exact public posts")
                                try:
                                    report["indexed"] += await reader.fetch_documents(chat, posts[name])
                                except RETRY_SOURCE_ERRORS:
                                    raise
                                except errors.RPCError as exc:
                                    report["errors"].append(f"Public post lookup @{name}: {type(exc).__name__}")
                            if targeted:
                                provider("Telegram keyword search within public sources")
                                try:
                                    report["indexed"] += await reader.find_documents(chat, terms[:2])
                                except RETRY_SOURCE_ERRORS:
                                    raise
                                except errors.RPCError as exc:
                                    report["errors"].append(f"Keyword search @{name}: {type(exc).__name__}")
                            pages = 1 if targeted or mode == "channels" else self.settings.scan_pages
                            added, edges = await reader.scan(chat, pages)
                            report["scanned"] += 1
                            report["indexed"] += added
                            counts = self.db.read("SELECT count(*),sum(ext='stl') FROM documents WHERE chat=?", (chat.id,))[0]
                            source["files"], source["stl"] = counts[0], counts[1] or 0
                            for target, edge_kind in edges.items():
                                self.db.write("INSERT OR IGNORE INTO source_edges VALUES(?,?,?)",
                                              (chat.id, target, edge_kind))
                            if mode != "index" and depth == 0:
                                add(list(edges)[:5], "Telegram public references", 1)
                        if mode != "index" and depth == 0 and (mode == "similar" or count < 2):
                            provider("Telegram recommendations")
                            try:
                                add((await reader.similar(chat))[:5], "Telegram recommendations", 1)
                                for target in await reader.references(chat):
                                    self.db.write("INSERT OR IGNORE INTO source_edges VALUES(?,?,?)",
                                                  (chat.id, target, "description"))
                                    add([target], "Telegram public references", 1)
                            except errors.FloodWaitError as exc:
                                if mode == "similar" and depth == 0:
                                    raise
                                # Keep an already scanned source when an optional recommendation hits a wait.
                                remember_wait(reader, exc)
                            except SOURCE_ACCESS_ERRORS as exc:
                                if mode == "similar" and depth == 0:
                                    raise
                                report["errors"].append(f"Recommendations @{name}: {type(exc).__name__}")
                            except errors.RPCError as exc:
                                report["errors"].append(f"Recommendations @{name}: {type(exc).__name__}")
                        if mode != "similar" or depth:
                            report["sources"].append(source)
                        break
                    except errors.FloodWaitError as exc:
                        remember_wait(reader, exc)
                    except SOURCE_ACCESS_ERRORS as exc:
                        lookup_error = exc
                    except errors.RPCError as exc:
                        lookup_error = exc
                        report["errors"].append(f"@{name}: {type(exc).__name__}")
                        report["inaccessible"] += 1
                        if isinstance(exc, (errors.UsernameInvalidError, errors.UsernameNotOccupiedError)):
                            self.db.write("UPDATE sources SET accessible=0 WHERE username=?", (name,))
                        break
                else:
                    if len(self.available_readers(observed_waits)) < len(self.readers):
                        deferred.add(name)
                        continue
                    if not recognized or lookup_error:
                        if lookup_error:
                            report["errors"].append(f"@{name}: {type(lookup_error).__name__}")
                        report["inaccessible"] += 1
                        if not recognized:
                            self.db.write("UPDATE sources SET accessible=0 WHERE username=?", (name,))
                completed.add(name)
                candidates.pop(name)
                report["discovered"] = len(report["sources"])
                checkpoint()
            if deferred and report["discovered"] < budget and len(completed) < 3 * budget:
                self.postpone(observed_waits)
        except (errors.FloodWaitError, StorageFullError):
            checkpoint()
            raise
        report["sources"].sort(key=lambda source: (source["stl"], source["files"]), reverse=True)
        return report

import asyncio
import logging
import time

from telethon import errors, types, utils

from app.discovery.telegram import joined, public, source_id
from app.storage import StorageFullError


LOG = logging.getLogger(__name__)
MEMBERSHIP_LOST = {"ChannelPrivateError", "ChatIdInvalidError", "UserNotParticipantError"}


class Inventory:
    def __init__(self, db, readers, interval_seconds, allowed_private, *, network_lock=None,
                 storage=None, scan_interval_seconds=10, live_priority_chats=()):
        self.db = db
        self.readers = readers
        self.interval_seconds = interval_seconds
        self.allowed_private = allowed_private
        self.network_lock = network_lock if network_lock is not None else asyncio.Lock()
        self.can_write = storage if storage is not None else lambda: True
        self.scan_interval = scan_interval_seconds
        self.sources = {name: {} for name in readers}
        self.live_priority_chats = tuple(dict.fromkeys(value.strip().casefold() for value in live_priority_chats
                                                      if value.strip()))
        self._live_sources = {}
        self.refresh_lock = {name: asyncio.Lock() for name in readers}
        self.inventory_due = dict.fromkeys(readers, 0)
        self.recent_due = {}
        self.backfill_due = {}
        self.prefer_backfill = True

    def is_allowed(self, reader, chat):
        return public(chat) or reader in self.allowed_private.get(utils.get_peer_id(chat), ())

    def is_blocked(self, chat):
        return bool(self.db.read(
            "SELECT 1 FROM blocked_sources WHERE chat IN (?,?) OR (username<>'' AND username=?)",
            (source_id(chat), utils.get_peer_id(chat), getattr(chat, "username", None)),
        ))

    def select_live_priority_sources(self, chats, pinned):
        lookup = {}
        for peer, chat in chats.items():
            keys = {str(peer), chat.title.casefold()}
            if username := getattr(chat, "username", None):
                keys.add(f"@{username.casefold()}")
            for key in keys:
                lookup.setdefault(key, []).append(peer)
        selected = {}
        for priority, key in enumerate(self.live_priority_chats):
            peers = lookup.get(key, [])
            if len(peers) == 1:
                selected.setdefault(peers[0], priority)
        for position, peer in enumerate(pinned, start=len(self.live_priority_chats)):
            if peer in chats and getattr(chats[peer], "forum", False):
                selected.setdefault(peer, position)
        return [(priority, chats[peer]) for peer, priority in selected.items()]

    def live_priority_sources(self, reader):
        return [(priority, chat) for priority, chat in self._live_sources.get(reader, ())
                if not self.is_blocked(chat)]

    def record(self, reader, chat):
        kind = "group" if isinstance(chat, types.Chat) or chat.megagroup else "channel"
        chat_id = source_id(chat)
        private = not public(chat)
        self.db.source(chat_id, "" if private else chat.username, chat.title, kind,
                       False, "account inventory", reader=reader, private=private)
        self.sources[reader][chat_id] = chat

    async def refresh(self, reader):
        async with self.refresh_lock[reader]:
            seen = set()
            candidates = {}
            account = self.readers[reader]
            async for chat in account.dialogues(self.network_lock):
                if not joined(chat) or self.is_blocked(chat):
                    continue
                if self.live_priority_chats or getattr(chat, "forum", False):
                    candidates[utils.get_peer_id(chat)] = chat
                if self.is_allowed(reader, chat):
                    self.record(reader, chat)
                    seen.add(source_id(chat))
            self.db.finish_inventory(reader, seen)
            self.sources[reader] = {chat_id: self.sources[reader][chat_id] for chat_id in seen}
            self._live_sources[reader] = self.select_live_priority_sources(
                candidates, getattr(account, "pinned_chat_ids", ()),
            )

    async def allow(self, reader, title_or_id):
        if reader not in self.readers:
            raise ValueError("Unknown Telegram reader")
        target = title_or_id.strip()
        if not target:
            raise ValueError("Provide the exact Telegram title or marked chat ID")
        async with self.refresh_lock[reader]:
            matches = {}
            async for chat in self.readers[reader].dialogues(self.network_lock):
                marked_id = utils.get_peer_id(chat)
                if not public(chat) and (str(marked_id) == target or chat.title.casefold() == target.casefold()):
                    matches[marked_id] = chat
            if len(matches) != 1:
                raise ValueError("No unique joined private source matched. Use its marked Telegram chat ID.")
            chat_id, chat = next(iter(matches.items()))
            if self.is_blocked(chat):
                raise ValueError("The source is excluded")
            if isinstance(chat, types.Chat) and self.allowed_private.get(chat_id, set()) - {reader}:
                raise ValueError("This basic group already has a reader. Revoke its existing approval first.")
            self.db.allow_private(chat_id, reader)
            self.allowed_private.setdefault(chat_id, set()).add(reader)
            self.record(reader, chat)
            return chat.title

    async def revoke(self, reader, title_or_id):
        target = title_or_id.strip()
        rows = self.db.read("SELECT id,title FROM sources WHERE visibility='private'")
        matches = {row["id"]: row["title"] for row in rows if reader in self.allowed_private.get(row["id"], ())
                   and (str(row["id"]) == target or row["title"].casefold() == target.casefold())}
        try:
            chat_id = int(target)
        except ValueError:
            pass
        else:
            if reader in self.allowed_private.get(chat_id, ()):
                matches.setdefault(chat_id, str(chat_id))
        if len(matches) != 1:
            raise ValueError("No unique private approval matched. Use its marked Telegram chat ID.")
        chat_id, title = next(iter(matches.items()))
        async with self.network_lock:
            self.db.revoke_private(chat_id, reader)
            self.allowed_private[chat_id].discard(reader)
            if not self.allowed_private[chat_id]:
                del self.allowed_private[chat_id]
            self.sources.get(reader, {}).pop(chat_id, None)
        return title

    def cooldown(self, reader):
        waits = self.db.read("SELECT retry FROM provider_health WHERE provider=?",
                             (self.readers[reader].provider,))
        return max(0, waits[0][0] - time.time()) if waits else 0

    async def scan_next(self):
        if not self.can_write():
            return
        now = time.monotonic()
        sources = {}
        for reader, known in self.sources.items():
            if self.cooldown(reader):
                continue
            for chat_id, chat in known.items():
                grants = self.allowed_private.get(chat_id, ())
                if isinstance(chat, types.Chat) and grants and reader != min(grants):
                    continue
                if self.is_allowed(reader, chat):
                    sources.setdefault(chat_id, (reader, chat))
        if not sources:
            return
        cursors = {row["chat"]: row["exhausted"] for row in self.db.read("SELECT chat,exhausted FROM scan_state")}
        scans = {row["chat"]: row for row in self.db.read("SELECT * FROM inventory_scans")}
        for backfill in (self.prefer_backfill, not self.prefer_backfill):
            due = self.backfill_due if backfill else self.recent_due
            candidates = [chat_id for chat_id in sources if due.get(chat_id, 0) <= now
                          and (chat_id not in scans or scans[chat_id]["next_scan"] <= time.time())
                          and (not backfill or not cursors.get(chat_id))]
            if not candidates:
                continue
            last_scan = {id: (row["last_scan"] or 0) for id, row in scans.items()}
            chat_id = min(candidates, key=lambda id: (due.get(id, 0), last_scan.get(id, 0)))
            reader, chat = sources[chat_id]
            self.prefer_backfill = not backfill
            due[chat_id] = now + (self.scan_interval if backfill else self.interval_seconds)
            async with self.network_lock:
                if not self.is_allowed(reader, chat) or self.is_blocked(chat) or not self.can_write():
                    return
                try:
                    await self.readers[reader].scan(chat, 1, backfill=backfill)
                except errors.FloodWaitError as exc:
                    due[chat_id] = now
                    self.record_scan(chat_id, type(exc).__name__)
                except (errors.RPCError, TimeoutError, OSError, StorageFullError, TypeError, ValueError) as exc:
                    LOG.warning("Inventory scan on reader %s failed: %s", reader, type(exc).__name__)
                    self.record_scan(chat_id, type(exc).__name__)
                    if type(exc).__name__ in MEMBERSHIP_LOST:
                        self.db.set_membership(chat_id, reader, False)
                        self.sources[reader].pop(chat_id, None)
                else:
                    self.record_scan(chat_id)
            return

    def record_scan(self, chat_id, error=None):
        now = time.time()
        self.db.write("""INSERT INTO inventory_scans(chat,next_scan,last_scan,scan_error) VALUES(?,?,?,?)
                      ON CONFLICT(chat) DO UPDATE SET next_scan=excluded.next_scan,
                      last_scan=COALESCE(excluded.last_scan,inventory_scans.last_scan),
                      scan_error=excluded.scan_error""",
                      (chat_id, now + self.scan_interval, now if error is None else None, error))

    async def run(self):
        while True:
            for reader, due in self.inventory_due.items():
                if due > time.monotonic() or self.cooldown(reader) or not self.can_write():
                    continue
                try:
                    await self.refresh(reader)
                except errors.FloodWaitError as exc:
                    self.inventory_due[reader] = time.monotonic() + exc.seconds
                except (errors.RPCError, TimeoutError, OSError, RuntimeError, TypeError, ValueError) as exc:
                    LOG.warning("Inventory refresh on reader %s failed: %s", reader, type(exc).__name__)
                    self.inventory_due[reader] = time.monotonic() + min(self.interval_seconds, 300)
                else:
                    self.inventory_due[reader] = time.monotonic() + self.interval_seconds
            await self.scan_next()
            await asyncio.sleep(self.scan_interval)

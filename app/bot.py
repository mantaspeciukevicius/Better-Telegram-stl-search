import asyncio
import hmac
import json
import re
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass, field

from aiogram import BaseMiddleware, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telethon.errors import (
    ChannelInvalidError, ChannelPrivateError, ChatForwardsRestrictedError, ChatIdInvalidError, FloodWaitError,
    PeerIdInvalidError, RPCError, UserNotParticipantError,
)
from telethon import utils
from telethon.tl import types

from app.discovery.telegram import USERNAME, ContextFloodWait, basic_group_post_link
from app.jobs import DEEP_MODES
from app.search import ARCHIVES, CAPTION_MATCHES, live_query_terms, live_rank, normalize, query_variants, split_query

SCOPES = {"joined": "Joined", "unjoined": "Unjoined", "both": "Both", "private": "Private"}
PRIVATE_POST_LINK = re.compile(r"https://t\.me/c/(\d+)/(\d+)(?:[/?].*)?$")
BASIC_POST_LINK = re.compile(r"tg://openmessage\?chat_id=([0-9]+)&message_id=([0-9]+)$")
BASIC_SAVE_CALLBACK = re.compile(r"basic_save:([0-9]{1,19}):([0-9]{1,10}):([0-9a-f]{20})")
LIVE_FURTHER_LIMIT = 5
LIVE_PRIORITY_LIMIT = 3
LIVE_VIEW_IDLE_SECONDS = 15 * 60
LIVE_VIEW_REPLAY_SECONDS = 15
LIVE_CARD_HEADER = re.compile(r"(.+) · (?:[0-9]+/[0-9]+ accounts searched|Your Telegram groups) · Live \+ index")


@dataclass
class LiveEntry:
    number: int
    label: str
    action: InlineKeyboardButton | None
    archive: bool
    note: str = ""
    channel_post: tuple[int, int] | None = None


@dataclass
class SearchHit:
    row: tuple
    title: str
    rank: tuple
    match: str
    reader: object = None
    indexed: dict | None = None

    @property
    def identity(self):
        _, link, filename, _, _, size, _, _ = self.row
        return (normalize(filename), size) if size else (filename, link, self.title)


@dataclass
class UnifiedSearch:
    sender: int
    owner: bool
    query: str
    stl: bool
    readers: dict
    pending: dict
    expires: float
    hits: dict = field(default_factory=dict)
    searched: set = field(default_factory=set)
    failures: dict = field(default_factory=dict)
    checked_posts: set = field(default_factory=set)
    verified_posts: set = field(default_factory=set)
    context_pending: set = field(default_factory=set)
    priority_pending: dict = field(default_factory=dict)
    priority_total: int = 0
    priority_checked: int = 0
    further_rounds: int = 0

    @property
    def can_fetch(self):
        return self.further_rounds < LIVE_FURTHER_LIMIT and (
            any(self.pending.values()) or bool(self.context_pending) or any(self.priority_pending.values())
        )

HELP = """Private Telegram File Search

Use Joined, Unjoined or Both for public sources. Private searches only approved private groups.
Choose a scope button or put the scope before your query.
Example: /stl unjoined Tiny Legends

/search <query> · Search live joined groups and the file index
/stl <query> · Search STL filenames
/myfiles <query> · Search live joined groups and the file index
/deepsearch <query> · Expand source discovery and scan
/channels <query> · Find and sample public sources
/index @channel · Scan a public source
/similar @channel · Explore Telegram recommendations
/sources · List and manage indexed sources
/status · Recent job states and coverage
/cancel · Cancel active and queued jobs
/stats · Index counts and provider status
/watch <query> · Track matches found during scans
/watches · Manage tracked queries
/exclude @channel · Hide and skip a source
/allowprivate <reader> <title or ID> · Approve one private source
/revokeprivate <reader> <title or ID> · Remove private approval
/settings · Current limits and filter options"""


class OwnerOnly(BaseMiddleware):
    def __init__(self, owner, public_search_user=0):
        self.owner = owner
        self.public_search_user = public_search_user

    async def __call__(self, handler, event, data):
        if not isinstance(event, Update):
            return
        update = event.message or event.callback_query
        if not update:
            return
        message = event.message or event.callback_query.message
        if not update.from_user or not message or message.chat.type != "private":
            return
        if update.from_user.id == self.owner:
            return await handler(event, data)
        if update.from_user.id == self.public_search_user:
            return await handler(event, data)


def button(name, *, action=None, url=None):
    return InlineKeyboardButton(text=name, callback_data=action, url=url)


def keyboard(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


def result_action(number, filename, *, link="", switch_to=""):
    if link:
        return button(f"Open original post {number}", url=link), ""
    if switch_to:
        return InlineKeyboardButton(text=f"Copy filename {number}",
                                    copy_text=CopyTextButton(text=filename[:256])), f"Use {switch_to}"
    return None, "No post link available"


def clip(value, limit=150):
    return " ".join(str(value).split())[:limit]


def source_label(title, kind, left, visibility="public"):
    source_type = f"private {kind}" if visibility == "private" else kind
    return f"{clip(title, 80)} · {'Unjoined' if left else 'Joined'} {source_type}"


def size_label(value):
    if value >= 1_000_000_000:
        return f"{value / 1_000_000_000:.2f} GB"
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f} MB"
    return f"{value / 1000:.1f} KB"


def summary(report, matches=None):
    rows = [
        ("Coverage limited to the approved private index." if report.get("indexed_only") else
         "Coverage limited to configured providers and scan budgets."),
        "Providers: " + (", ".join(report.get("providers", [])) or "none completed"),
        f'Sources discovered {report.get("discovered", 0)} · scanned {report.get("scanned", 0)}'
        f' · inaccessible or failed {report.get("inaccessible", 0)}',
        f'New attachments indexed {report.get("indexed", 0)}',
    ]
    if matches is not None:
        rows.append(f"Matching attachments shown by local index: {matches}")
    rows.append("Additional API cost: 0")
    rows.extend(clip(error, 180) for error in report.get("errors", [])[:10])
    return "\n".join(rows)


class UI:
    def __init__(self, bot, db, settings):
        self.bot, self.db, self.settings = bot, db, settings
        self.router = Router()
        self.views = OrderedDict()
        self.live_views = OrderedDict()
        self.jobs = None
        self.inventory = None
        for command in ("start", "help", "search", "stl", "myfiles", "deepsearch", "channels", "index", "similar",
                        "sources", "status", "cancel", "stats", "watch", "watches", "exclude", "settings",
                        "allowprivate", "revokeprivate"):
            self.router.message.register(self.command, Command(command))
        self.router.callback_query.register(self.callback)

    def matching_rows(self, query, stl, archives, scope):
        rows = self.db.results(query, stl, archives, scope=scope)
        if stl and archives:
            return rows, self.db.results(query, scope=scope, archives_only=True)
        return rows, []

    def reader_alias(self, sender):
        if sender is None:
            return None
        readers = self.inventory.readers if self.inventory else {}
        return next((alias for alias, reader in readers.items() if getattr(reader, "account_id", None) == sender), None)

    def live_open_link(self, sender, row, reader):
        link = row[1]
        if not link or reader.account_id == sender:
            return link
        private_post = PRIVATE_POST_LINK.fullmatch(link)
        if private_post:
            alias = self.reader_alias(sender)
            peer = utils.get_peer_id(types.PeerChannel(int(private_post[1])))
            if alias and self.db.read(
                "SELECT 1 FROM source_memberships WHERE chat=? AND reader=? AND joined",
                (peer, alias),
            ):
                return link
        elif link.startswith("https://t.me/"):
            return link
        return ""

    def basic_save_signature(self, sender, chat, post):
        payload = f"basic-save:{sender}:{chat}:{post}".encode()
        return hmac.digest(self.bot.token.encode(), payload, "sha256").hex()[:20]

    def post_action(self, sender, number, filename, *, link="", switch_to=""):
        basic = BASIC_POST_LINK.fullmatch(link)
        if basic:
            chat, post = basic.groups()
            signature = self.basic_save_signature(sender, chat, post)
            return button(f"Save to Saved Messages {number}", action=f"basic_save:{chat}:{post}:{signature}"), ""
        return result_action(number, filename, link=link, switch_to=switch_to)

    def live_result_action(self, sender, number, row, reader):
        link = self.live_open_link(sender, row, reader)
        switch_to = clip(reader.account_label, 35) if not link and reader.account_id != sender else ""
        return self.post_action(sender, number, row[2], link=link, switch_to=switch_to)

    def indexed_result_action(self, sender, number, row):
        if row["visibility"] == "public":
            return result_action(number, row["filename"], link=row["link"])
        readers = self.inventory.readers if self.inventory else {}
        alias = self.reader_alias(sender)
        members = (row["joined_readers"] or "").split(", ")
        approved = (row["approved_readers"] or "").split(", ")
        chat_id, peer_type = utils.resolve_id(row["chat"])
        link = ""
        if peer_type is types.PeerChat and alias and approved == [alias]:
            link = basic_group_post_link(chat_id, row["message"])
        elif peer_type is types.PeerChannel and alias in members:
            link = row["link"] or f'https://t.me/c/{chat_id}/{row["message"]}'
        other = next((readers[name] for name in approved if name != alias and name in readers), None)
        label = clip(other.account_label, 35) if other else ""
        return self.post_action(sender, number, row["filename"], link=link, switch_to=label)

    def view(self, query, stl=False, archives=True, page=0, deep=False, scope="both", result_sets=None, *, public_only=False):
        requester = getattr(self.settings, "public_search_user_id" if public_only else "owner_id", None)
        primary, fallback = result_sets if result_sets is not None else self.matching_rows(query, stl, archives, scope)
        if stl:
            caption_matches = sum(row["match"] in CAPTION_MATCHES for row in primary)
            label = "STL filename"
            count = len(primary) - caption_matches
        else:
            caption_matches = 0
            label = "attachment"
            count = len(primary)
        lines = [f"{clip(query)} · {SCOPES[scope]} · {count} {label} matches"]
        if caption_matches:
            lines.append(f"STL attachments matched by caption ({caption_matches})")
        if fallback:
            lines.append(f"Matching archives ({len(fallback)}) · contents unverified")
        rows = primary + fallback
        if len(primary) == 100 or len(fallback) == 100:
            lines.append("Showing up to 100 matches per file category.")
        if stl and archives and not fallback:
            lines.append("0 archive filename matches")
        if not rows:
            coverage = "in the sources checked" if deep else "in the local index"
            empty_label = "STL or archive filename" if stl and archives else label
            lines.append(f"No {empty_label} matches {coverage}.")
        start = page * 5
        key = secrets.token_urlsafe(12)
        self.views[key] = (query, stl, archives, page, rows[start:start + 5], scope, (primary, fallback))
        if len(self.views) > 80:
            self.views.popitem(last=False)
        buttons = []
        if rows:
            lines.append(f"Results {start + 1}–{min(start + 5, len(rows))} of {len(rows)}")
        for i, row in enumerate(rows[start:start + 5], 1):
            ext = row["ext"]
            category = f"{ext.upper()} attachment"
            if ext in ARCHIVES:
                category += " · contents unverified"
            size = f'{row["size"]:,} bytes' if row["size"] is not None else "size unknown"
            number = start + i
            aliases = row["approved_readers"] if row["visibility"] == "private" else row["joined_readers"]
            readers = self.inventory.readers if self.inventory else {}
            accounts = ", ".join(clip(getattr(readers.get(alias), "account_label", alias), 35)
                                 for alias in aliases.split(", ")) if aliases else ""
            access = (f"Private access: {accounts}" if accounts else "Private access: unverified") if row["visibility"] == "private" else (
                f"Public post · joined as {accounts}" if accounts else "Public post · no reader recorded as joined"
            )
            action, note = self.indexed_result_action(requester, number, row)
            if note:
                access += f" · {note}"
            lines.append(f'{number}. {clip(row["filename"])}\n{category} · {size} · {row["uploaded"][:10]}'
                         f'\n{source_label(row["title"], row["kind"], row["left_chat"], row["visibility"])}'
                         f' · {row["match"]}\n{access}')
            actions = [action] if action else []
            actions.append(button("Find similar files", action=f"file:{key}:{i}"))
            buttons.append(actions)
        if start + 5 < len(rows):
            buttons.append([button("More results", action=f"more:{key}")])
        buttons.extend([
            [button(f"✓ {label}" if key_scope == scope else label, action=f"scope:{key}:{key_scope}")
             for key_scope, label in SCOPES.items() if not public_only or key_scope != "private"],
            *([] if public_only else [[button("Deep search", action=f"deep:{key}"),
                                      button("Watch this query", action=f"watch:{key}")]]),
            [button("All file types" if stl else "STL only", action=f"stl:{key}"),
             button("Hide archives" if archives else "Include archives", action=f"archive:{key}")],
        ])
        return "\n\n".join(lines), keyboard(buttons)

    def hit_action(self, sender, number, hit):
        if hit.indexed is not None:
            return self.indexed_result_action(sender, number, hit.indexed)
        return self.live_result_action(sender, number, hit.row, hit.reader)

    def merge_hits(self, state, hits, *, reorder=False):
        for hit in hits:
            previous = state.hits.get(hit.identity)
            if previous is None:
                state.hits[hit.identity] = hit
                continue
            if previous.indexed is not None and hit.indexed is None:
                public_live = hit.row[1].startswith("https://t.me/") and not PRIVATE_POST_LINK.fullmatch(hit.row[1])
                if previous.indexed["visibility"] == "private" and public_live:
                    state.hits[hit.identity] = hit
                    continue
            current_action, _ = self.hit_action(state.sender, 0, hit)
            previous_action, _ = self.hit_action(state.sender, 0, previous)
            direct, previous_direct = bool(current_action and current_action.url), bool(previous_action and previous_action.url)
            if (direct, hit.rank, hit.indexed is None) > (previous_direct, previous.rank, previous.indexed is None):
                state.hits[hit.identity] = hit
        if reorder:
            state.hits = dict(sorted(state.hits.items(),
                                     key=lambda result: (result[1].rank, result[1].row[7]), reverse=True))

    def indexed_search_hits(self, state):
        variants = query_variants(state.query)
        for scope in ("both", "private") if state.owner else ("both",):
            primary, archives = self.matching_rows(state.query, state.stl, True, scope)
            for record in primary + archives:
                rank, match = live_rank(variants, record["filename"], record["caption"], record["ext"])
                row = (record["message"], record["link"], record["filename"], record["ext"],
                       record["mime"], record["size"], "", record["uploaded"])
                indexed = {key: value for key, value in record.items() if key != "caption"}
                yield SearchHit(row, record["title"], rank, match, indexed=indexed)

    def blocked_live_sources(self):
        blocked = self.db.read("SELECT chat,username FROM blocked_sources")
        return ({row["chat"] for row in blocked},
                {row["username"].casefold() for row in blocked if row["username"]})

    @staticmethod
    def live_source_blocked(link, blocked_ids, blocked_names):
        channel, basic = PRIVATE_POST_LINK.fullmatch(link), BASIC_POST_LINK.fullmatch(link)
        if channel:
            peer = int(channel[1])
            return peer in blocked_ids or utils.get_peer_id(types.PeerChannel(peer)) in blocked_ids
        if basic:
            return -int(basic[1]) in blocked_ids
        if link.startswith("https://t.me/"):
            return link.removeprefix("https://t.me/").partition("/")[0].casefold() in blocked_names
        return False

    async def fetch_live_hits(self, state, *, initial=False, context_only=False, include_context=True, timeout=20):
        check_context = not initial and include_context
        group_query, _ = split_query(state.query)

        async def search(alias, reader):
            pending = state.pending[alias]
            groups = state.priority_pending.get(alias, [])
            continuation = []
            matches = []
            searched = False
            failure = None
            try:
                async with asyncio.timeout(timeout):
                    while not context_only and groups:
                        try:
                            hits = await reader.joined_files(groups[0], group_query or state.query)
                        except (ChannelInvalidError, ChannelPrivateError, ChatIdInvalidError,
                                PeerIdInvalidError, UserNotParticipantError):
                            groups.pop(0)
                        else:
                            groups.pop(0)
                            matches.extend(hits)
                            state.priority_checked += 1
                            searched = True
                    page_count = len(pending) if initial else min(1, len(pending))
                    for _ in range(0 if context_only else page_count):
                        term, cursor = pending[0]
                        page = getattr(reader, "personal_files_page", None)
                        if page:
                            hits, next_cursor = await page(term, cursor)
                        else:
                            hits, next_cursor = await reader.personal_files(term), None
                        pending.pop(0)
                        if next_cursor is not None:
                            continuation.append((term, next_cursor))
                        matches.extend(hits)
                        searched = True
                    if check_context and alias in state.context_pending:
                        matches.extend(await reader.context_files(state.query))
                        state.context_pending.discard(alias)
                        searched = True
            except FloodWaitError as error:
                if isinstance(error, ContextFloodWait):
                    matches.extend(error.hits)
                    searched = True
                failure = f"Telegram cooldown ({error.seconds}s)"
            except (RPCError, OSError, asyncio.TimeoutError):
                failure = "Telegram search unavailable"
            pending.extend(continuation)
            return alias, reader, matches, searched, failure

        aliases = [alias for alias in state.readers
                   if (not context_only and (state.pending[alias] or state.priority_pending.get(alias)))
                   or (check_context and alias in state.context_pending)]
        responses = await asyncio.gather(*(search(alias, state.readers[alias]) for alias in aliases))
        variants = query_variants(state.query)
        _, requested_extension = split_query(state.query)
        blocked = self.blocked_live_sources()
        hits = []
        for alias, reader, matches, searched, failure in responses:
            if searched:
                state.searched.add(alias)
            if failure:
                note = " · partial results" if alias in state.searched else ""
                state.failures[alias] = f"{reader.account_label}: {failure}{note}"
            else:
                state.failures.pop(alias, None)
            for row, title in matches:
                _, link, filename, extension, _, _, caption, uploaded = row
                if requested_extension and extension != requested_extension:
                    continue
                if state.stl and extension != "stl" and extension not in ARCHIVES:
                    continue
                if self.live_source_blocked(link, *blocked):
                    continue
                rank, match = live_rank(variants, filename, caption, extension)
                hits.append(SearchHit((*row[:6], "", uploaded), title, rank, match, reader=reader))
        hits.sort(key=lambda hit: (hit.rank, hit.row[7]), reverse=True)
        self.merge_hits(state, hits, reorder=initial)
        return any(response[3] for response in responses)

    def unified_entries(self, state):
        indexed_ids = [hit.indexed["rowid"] for hit in state.hits.values() if hit.indexed is not None]
        eligible = set()
        if indexed_ids:
            slots = ",".join("?" for _ in indexed_ids)
            eligible = {row[0] for row in self.db.read(
                f"""SELECT d.rowid FROM documents d JOIN sources s ON d.chat=s.id
                WHERE d.rowid IN ({slots}) AND s.accessible
                AND NOT EXISTS (SELECT 1 FROM blocked_sources b WHERE b.chat=s.id OR b.username=s.username)
                AND (s.visibility='public' OR (? AND EXISTS (
                    SELECT 1 FROM private_grants g JOIN source_memberships m
                    ON g.chat=m.chat AND g.reader=m.reader AND m.joined WHERE g.chat=s.id)))""",
                (*indexed_ids, state.owner),
            )}
        entries = []
        blocked = self.blocked_live_sources()
        for hit in state.hits.values():
            if hit.indexed is not None and hit.indexed["rowid"] not in eligible:
                continue
            _, link, filename, extension, _, _, _, uploaded = hit.row
            if hit.indexed is None and self.live_source_blocked(link, *blocked):
                continue
            number = len(entries) + 1
            action, note = self.hit_action(state.sender, number, hit)
            archive = extension in ARCHIVES
            category = f"{extension.upper()} archive" if archive else extension.upper()
            source = "Indexed" if hit.indexed is not None else "Live"
            label = (f"{number}. {clip(filename, 128)}\n{category} · {hit.match}"
                     f"\n{clip(hit.title, 64)} · {uploaded[:10]} · {source}")
            private_post = PRIVATE_POST_LINK.fullmatch(link)
            candidate = tuple(map(int, private_post.groups())) if private_post and action and not action.url else None
            if candidate in state.verified_posts:
                action, note = result_action(number, filename, link=link)
            elif candidate and hit.reader:
                note = f"Found via {clip(hit.reader.account_label, 35)}"
            entries.append(LiveEntry(number, label, action, archive, note, candidate))
        return entries

    async def unified_page(self, state, key, *, category="all", page=0, checking=False, notice=None, reloaded=False):
        entries = self.unified_entries(state)
        if state.owner:
            scope = f"{len(state.searched)}/{len(state.readers)} accounts searched"
        else:
            scope = "Your Telegram groups"
        header = [f"{clip(state.query, 160)} · {scope} · Live + index", *state.failures.values()]
        if state.priority_total:
            header.append(f"Direct group search · {state.priority_checked}/{state.priority_total} checked")
        if checking:
            header.append("Checking Telegram for more matches.")
        elif state.further_rounds >= LIVE_FURTHER_LIMIT:
            header.append("Live search reached its page limit.")
        elif state.readers:
            header.append("Live search is bounded. Search further also checks linked posts.")
        else:
            header.append("No live readers connected.")
        stls = sum(not entry.archive for entry in entries) if state.stl else 0
        archives = len(entries) - stls if state.stl else 0
        separate_categories = bool(stls and archives)
        if state.stl:
            header.append(f"Standalone STL files · {stls} | Archives · {archives}")
            if archives:
                header.append("Archive contents are unverified.")
        if category != "all" and not separate_categories:
            category = "all"
        if not entries:
            header.append("No matching files in the index or Telegram results checked.")
        visible = self.live_entries(entries, category)
        last_page = max(0, (len(visible) - 1) // 10)
        if reloaded:
            notice = "Reloaded this search. Result order may have changed."
            if page > last_page:
                notice += " The requested page is no longer available."
                if state.can_fetch:
                    notice += " Tap Search further to check for more matches."
        if notice:
            header.append(notice)
        page = min(page, last_page)
        if not checking:
            await self.verify_live_page(state, entries, category, page)
        return self.live_page(header, entries, key, separate_categories, category, page,
                              can_fetch=state.can_fetch and not checking)

    def priority_live_groups(self, sender, readers):
        lookup = getattr(self.inventory, "live_priority_sources", None)
        if lookup is None:
            return {}
        aliases = sorted(readers, key=lambda alias: readers[alias].account_id != sender)
        candidates = [(priority, alias, chat) for alias in aliases for priority, chat in lookup(alias)]
        selected = {}
        seen = set()
        for _, alias, chat in sorted(candidates, key=lambda item: item[0]):
            peer = utils.get_peer_id(chat)
            if peer in seen:
                continue
            seen.add(peer)
            selected.setdefault(alias, []).append(chat)
            if len(seen) == LIVE_PRIORITY_LIMIT:
                break
        return selected

    def new_live_search(self, sender, query, stl, *, key=None):
        owner = sender == getattr(self.settings, "owner_id", None)
        connected = self.inventory.readers if self.inventory else {}
        readers = {alias: reader for alias, reader in connected.items() if owner or reader.account_id == sender}
        terms = live_query_terms(query)
        key = key or secrets.token_urlsafe(12)
        state = UnifiedSearch(sender, owner, query, stl, readers,
                              {alias: [(term, None) for term in terms] for alias in readers},
                              time.monotonic() + LIVE_VIEW_IDLE_SECONDS)
        state.context_pending = {alias for alias, reader in readers.items() if hasattr(reader, "context_files")}
        state.priority_pending = self.priority_live_groups(sender, readers)
        state.priority_total = sum(map(len, state.priority_pending.values()))
        self.merge_hits(state, self.indexed_search_hits(state), reorder=True)
        self.remember_live_view(key, state)
        return key, state

    def remember_live_view(self, key, state):
        state.expires = time.monotonic() + LIVE_VIEW_IDLE_SECONDS
        self.live_views[key] = state
        self.live_views.move_to_end(key)
        if len(self.live_views) > 40:
            self.live_views.popitem(last=False)

    async def load_initial_live_results(self, state, *, include_context=True):
        if state.readers:
            await self.fetch_live_hits(state, initial=True)
            if include_context and not state.hits and state.context_pending:
                await self.fetch_live_hits(state, context_only=True)

    async def reload_live_results(self, state, category, page):
        await self.load_initial_live_results(state, include_context=False)
        if not page:
            return
        deadline = time.monotonic() + LIVE_VIEW_REPLAY_SECONDS
        while state.can_fetch and any(state.pending.values()) and not state.failures:
            remaining = deadline - time.monotonic()
            entries = self.live_entries(self.unified_entries(state), category)
            if remaining <= 0 or len(entries) > page * 10:
                break
            if not await self.fetch_live_hits(state, include_context=False, timeout=remaining):
                break
            state.further_rounds += 1

    def recover_live_query(self, event):
        # A visible card can be rebuilt after a restart without saving private
        # search results or Telegram cursors to disk.
        sender = event.from_user.id
        allowed = {getattr(self.settings, name, None) for name in ("owner_id", "public_search_user_id")}
        message = event.message
        chat = getattr(message, "chat", None)
        author = getattr(message, "from_user", None)
        bot_id = getattr(self.bot, "id", None)
        if (sender not in allowed or not chat or chat.type != "private" or chat.id != sender
                or not author or not bot_id or author.id != bot_id):
            return None
        lines = (getattr(message, "text", None) or "").splitlines()
        header = LIVE_CARD_HEADER.fullmatch(lines[0]) if lines else None
        if not header:
            return None
        query = header[1]
        if len(query) > 160 or not normalize(query):
            return None
        stl = any(line.startswith("Standalone STL files · ") for line in lines[1:])
        return query, stl

    async def personal_search(self, message, query, stl=False):
        key, state = self.new_live_search(message.from_user.id, query, stl)
        response = None
        if state.hits and state.readers:
            text, markup = await self.unified_page(state, key, checking=True)
            response = await message.answer(text, reply_markup=markup)
        await self.load_initial_live_results(state)
        text, markup = await self.unified_page(state, key)
        self.remember_live_view(key, state)
        if response is None:
            await message.answer(text, reply_markup=markup)
        else:
            await response.edit_text(text, reply_markup=markup)

    @staticmethod
    def live_entries(entries, category):
        if category == "all":
            return entries
        want_archives = category == "archives"
        return [entry for entry in entries if entry.archive == want_archives]

    async def verify_live_page(self, state, entries, category, page):
        alias = self.reader_alias(state.sender)
        reader = self.inventory.readers.get(alias) if alias else None
        verify = getattr(reader, "verify_live_channel_posts", None)
        if not verify:
            return
        has_channel = getattr(reader, "has_live_channel", None)
        start = page * 10
        current = self.live_entries(entries, category)[start:start + 10]
        pending = [entry for entry in current if entry.channel_post and entry.channel_post not in state.checked_posts
                   and (not has_channel or has_channel(entry.channel_post[0]))]
        channels = list(dict.fromkeys(entry.channel_post[0] for entry in pending))[:2]
        selected = [entry for entry in pending if entry.channel_post[0] in channels]
        if not selected:
            return
        try:
            verified = await asyncio.wait_for(verify([entry.channel_post for entry in selected]), timeout=6)
        except (RPCError, OSError, asyncio.TimeoutError):
            return
        state.checked_posts.update(entry.channel_post for entry in selected)
        state.verified_posts.update(verified)
        for entry in selected:
            if entry.channel_post in verified:
                channel, post = entry.channel_post
                entry.action = button(f"Open original post {entry.number}", url=f"https://t.me/c/{channel}/{post}")
                entry.note = ""
            entry.channel_post = None

    @classmethod
    def live_page(cls, header, entries, key, separate_categories, category="all", page=0, *, can_fetch=False):
        entries = cls.live_entries(entries, category)
        start = page * 10
        current = entries[start:start + 10]
        lines = list(header)
        categories = (("all", "All results"), ("stl", "STL files"), ("archives", "Archives"))
        if category != "all":
            lines.append(dict(categories)[category])
        if entries:
            lines.append(f"Results {start + 1}–{start + len(current)} of {len(entries)} collected")
        lines.extend(entry.label + (f" · {entry.note}" if entry.note else "") for entry in current)
        buttons = [[entry.action] for entry in current if entry.action]
        if separate_categories:
            buttons.append([button(f"✓ {label}" if kind == category else label, action=f"live_more:{key}:{kind}:0")
                            for kind, label in categories])
        previous = [button("Previous results", action=f"live_more:{key}:{category}:{page - 1}")] if start else []
        more = [button("More results", action=f"live_more:{key}:{category}:{page + 1}")] if start + 10 < len(entries) else []
        if previous or more:
            buttons.append(previous + more)
        if can_fetch:
            buttons.append([button("Search further", action=f"live_further:{key}:{category}:{page}")])
        return "\n\n".join(lines), keyboard(buttons) if buttons else None

    async def command(self, message):
        head, _, query = message.text.partition(" ")
        cmd = head[1:].split("@", 1)[0].lower()
        query = query.strip()[:160]
        scope = "both"
        first, _, rest = query.partition(" ")
        explicit_scope = cmd in {"search", "stl", "deepsearch", "channels", "watch"} and first.lower() in SCOPES and rest.strip()
        if explicit_scope:
            scope, query = first.lower(), rest.strip()
        public_only = getattr(getattr(message, "from_user", None), "id", None) == getattr(self.settings, "public_search_user_id", 0)
        if public_only and (cmd in {"start", "help"} or cmd not in {"search", "stl", "myfiles"} or scope == "private"):
            await message.answer("Use /search krieg or /stl krieg for your groups. Use /search both krieg for the public index.")
            return
        if normalize(query) and (cmd == "myfiles" or (cmd in {"search", "stl"} and not explicit_scope)):
            await self.personal_search(message, query, stl=cmd == "stl")
        elif cmd in {"start", "help"}:
            await message.answer(HELP, reply_markup=keyboard([
                [button("Sources", action="sources"), button("Job status", action="status")]
            ]))
        elif cmd in {"search", "stl"} and normalize(query):
            text, markup = self.view(query, cmd == "stl", scope=scope, public_only=public_only)
            await message.answer(text, reply_markup=markup)
        elif cmd in {"deepsearch", "channels", "index", "similar"} and normalize(query):
            if cmd == "channels" and scope == "private":
                await message.answer("Use /sources to see approved private groups.")
                return
            if cmd in {"index", "similar"} and not USERNAME.fullmatch(query.lstrip("@")):
                await message.answer("Use a public Telegram @username.")
                return
            if cmd == "deepsearch":
                text, markup = self.view(query, scope=scope)
                await message.answer(text, reply_markup=markup)
            await self.queue(message, cmd, query, scope)
        elif cmd == "watch" and normalize(query):
            self.watch(query, scope=scope)
            await message.answer("Watch saved. It will check for newly indexed matches on a schedule.")
        elif cmd == "watches":
            if query:
                with self.db.conn:
                    self.db.conn.execute(
                        "DELETE FROM notifications WHERE query=(SELECT query FROM saved_searches WHERE query=?)", (query,)
                    )
                    self.db.conn.execute("DELETE FROM saved_searches WHERE query=?", (query,))
                await message.answer("Watch removed if present.")
            else:
                rows = self.db.read("SELECT query,scope FROM saved_searches LIMIT 40")
                lines = [f"{clip(row['query'], 65)} · {SCOPES[row['scope']]}" for row in rows]
                await message.answer("\n".join([*lines, "Remove with /watches <query>"])[:3900])
        elif cmd == "exclude" and USERNAME.fullmatch(query.lstrip("@")):
            name = query.lstrip("@").lower()
            self.db.write("""INSERT OR REPLACE INTO blocked_sources VALUES
                (?,(SELECT id FROM sources WHERE username=? ORDER BY checked DESC LIMIT 1))""", (name, name))
            await message.answer(f"Excluded @{name}.")
        elif cmd in {"allowprivate", "revokeprivate"}:
            await self.manage_private(message, cmd, query)
        elif cmd in {"sources", "status", "cancel", "stats", "settings"}:
            await self.info(message, cmd)
        else:
            await message.answer(f"Usage: /{cmd} <query or public @username>")

    async def manage_private(self, message, command, query):
        reader, _, title = query.partition(" ")
        if not title.strip():
            await message.answer(f"Usage: /{command} primary <exact title or marked chat ID>")
            return
        if self.inventory is None:
            await message.answer("Private source management is unavailable.")
            return
        action = self.inventory.allow if command == "allowprivate" else self.inventory.revoke
        try:
            title = await action(reader, title.strip())
        except (ValueError, PermissionError) as exc:
            await message.answer(clip(exc, 220))
            return
        except FloodWaitError as exc:
            await message.answer(f"Telegram requested a cooldown. Try again in {exc.seconds} seconds.")
            return
        except (TimeoutError, OSError):
            await message.answer("Telegram did not respond. Try again later.")
            return
        if command == "allowprivate":
            await message.answer(f"Approved {clip(title, 110)} for {reader}. Results will appear under Private as indexing progresses.")
        else:
            await message.answer(f"Removed {reader}'s approval for {clip(title, 110)}.")

    async def queue(self, message, mode, query, scope="both"):
        job = self.jobs.queue(mode, query, scope)
        await message.answer(f"Queued job {job}" if job else "Queue is full.",
                             reply_markup=keyboard([[button("Cancel search", action="cancel")]]) if job else None)

    async def info(self, message, cmd):
        if cmd == "cancel":
            self.jobs.cancel()
            await message.answer("Active and queued jobs cancelled.")
        elif cmd == "status":
            jobs = self.db.read("SELECT * FROM jobs ORDER BY id DESC LIMIT 6")
            status = "\n".join(
                f'{job["id"]} · {job["mode"]} · {job["state"]} · {clip(job["query"], 80)}'
                + (f' · retry in {max(0, int(job["retry_at"] - time.time()))}s' if job["state"] == "paused" else "")
                for job in jobs
            )
            joined, scanned, complete = self.db.read("""
                SELECT count(*), count(i.last_scan),
                    count(CASE WHEN c.exhausted THEN 1 END)
                FROM (SELECT DISTINCT chat FROM source_memberships WHERE joined) m
                JOIN sources s ON s.id=m.chat AND s.visibility='public' AND s.accessible
                LEFT JOIN inventory_scans i ON i.chat=m.chat
                LEFT JOIN scan_state c ON c.chat=m.chat
            """)[0]
            attachments = self.db.read("SELECT count(*) FROM documents")[0][0]
            lines = ["Background indexing · joined public sources",
                     f"{joined} known · {scanned} checked in background · {complete} history scans complete",
                     f"{attachments} attachments in the local index", "API cost · $0"]
            if self.db.storage and self.db.storage.usage().blocked:
                lines.append("Indexing paused for storage.")
            if status:
                lines.extend(["", "Recent search jobs", status])
            await message.answer("\n".join(lines))
        elif cmd == "stats":
            lines = [f"{name}: {self.db.read(f'SELECT count(*) FROM {name}')[0][0]}"
                     for name in ("sources", "documents", "jobs", "saved_searches")]
            lines += [f"{row['provider']}: {row['error']}" for row in self.db.read("SELECT * FROM provider_health")]
            members = self.db.read("SELECT reader,count(*) AS sources FROM source_memberships WHERE joined GROUP BY reader")
            lines += [f"{row['reader']} · {row['sources']} joined sources" for row in members]
            if self.inventory:
                lines.append("Connected readers · " + (", ".join(self.inventory.readers) or "none"))
            scopes = self.db.read("""
                SELECT s.visibility, s.left_chat, count(*) AS known,
                    count(i.last_scan) AS scanned, count(i.scan_error) AS issues,
                    sum(CASE WHEN c.exhausted THEN 1 ELSE 0 END) AS backfilled
                FROM sources s LEFT JOIN inventory_scans i ON i.chat=s.id
                LEFT JOIN scan_state c ON c.chat=s.id
                WHERE s.accessible GROUP BY s.visibility,s.left_chat
            """)
            for row in scopes:
                scope = "Private" if row["visibility"] == "private" else "Unjoined" if row["left_chat"] else "Joined"
                lines.append(f"{scope} · {row['known']} sources · {row['scanned']} scanned"
                             f" · {row['backfilled']} history complete · {row['issues']} scan issues")
            dates = self.db.read(
                """SELECT min(d.uploaded),max(d.uploaded) FROM documents d
                JOIN sources s ON s.id=d.chat WHERE s.accessible AND s.visibility='public'"""
            )
            if dates[0][0]:
                lines.append(f"Public attachment dates · {dates[0][0][:10]} to {dates[0][1][:10]}")
            if self.db.storage:
                usage = self.db.storage.usage()
                lines.extend([
                    f"Storage budget · {size_label(usage.used_bytes)} / {size_label(usage.limit_bytes)}",
                    f"Index {size_label(usage.data_bytes)} · WAL {size_label(usage.wal_bytes)}"
                    f" · sessions {size_label(usage.session_bytes)} · backups {size_label(usage.backup_bytes)}",
                    f"Filesystem free · {size_label(usage.free_bytes)}",
                ])
                if usage.blocked:
                    lines.append("Indexing paused for storage.")
            await message.answer("\n".join(lines))
        elif cmd == "settings":
            await message.answer(f"Sources per job {self.settings.sources_per_job} · scan pages per source "
                                 f"{self.settings.scan_pages} · MTProto interval {self.settings.tg_delay}s. "
                                 "Use file-type buttons on local results. Deployment limits are set in .env.")
        else:
            rows = self.db.read("""SELECT s.*,count(d.rowid) files FROM sources s LEFT JOIN documents d ON d.chat=s.id
                GROUP BY s.id ORDER BY files DESC LIMIT 12""")
            lines = []
            for row in rows:
                name = row["title"] if row["visibility"] == "private" else f'@{row["username"]}'
                label = source_label(name, row["kind"], row["left_chat"], row["visibility"])
                state = "" if row["accessible"] else " · unavailable"
                lines.append(f'{label} · {row["files"]} files{state}')
            await message.answer("\n".join([*lines, "Use /index, /similar or /exclude with a public source username."]))

    def watch(self, query, stl=False, archives=True, scope="both"):
        next_run = time.time() + self.settings.watch_interval_hours * 3600
        primary, fallback = self.matching_rows(query, stl, archives, scope)
        with self.db.conn:
            watch = self.db.conn.execute(
                """INSERT INTO saved_searches(query,next_run,scope,stl_only,archives) VALUES(?,?,?,?,?)
                ON CONFLICT(query) DO UPDATE SET enabled=1, next_run=excluded.next_run, scope=excluded.scope,
                    stl_only=excluded.stl_only, archives=excluded.archives
                RETURNING query""", (query, next_run, scope, stl, archives),
            ).fetchone()
            self.db.conn.executemany("INSERT OR IGNORE INTO notifications VALUES(?,?)",
                                     [(watch["query"], row["rowid"]) for row in primary + fallback])

    async def save_basic_result(self, event, data):
        request = BASIC_SAVE_CALLBACK.fullmatch(data)
        sender = event.from_user.id
        message = event.message
        chat = getattr(message, "chat", None)
        author = getattr(message, "from_user", None)
        alias = self.reader_alias(sender)
        if (not request or not chat or chat.type != "private" or chat.id != sender
                or not author or author.id != self.bot.id or not alias):
            await event.answer("This file button is unavailable.", show_alert=True)
            return
        group, post, signature = request.groups()
        if (not hmac.compare_digest(signature, self.basic_save_signature(sender, group, post))
                or self.live_source_blocked(basic_group_post_link(group, post), *self.blocked_live_sources())):
            await event.answer("This file button is unavailable.", show_alert=True)
            return
        reader = self.inventory.readers[alias]
        try:
            saved = await asyncio.wait_for(reader.save_basic_post(int(group), int(post)), timeout=9)
        except ChatForwardsRestrictedError:
            status = "Telegram blocks forwarding from this group. Search for the filename there."
        except FloodWaitError as error:
            status = f"Telegram asked this account to wait {error.seconds}s before trying again."
        except asyncio.TimeoutError:
            status = "Could not confirm the save. Check Saved Messages before trying again."
        except (RPCError, OSError):
            status = "Could not save this file. Search for the filename in the group."
        else:
            status = ("Saved to your Saved Messages." if saved
                      else "This post is no longer available to your account.")
        await event.answer(status, show_alert=True)

    async def callback(self, event):
        data = event.data or ""
        if data.startswith("basic_save:"):
            await self.save_basic_result(event, data)
            return
        if data.startswith(("live_more:", "live_further:")):
            action, _, value = data.partition(":")
            key, _, requested = value.partition(":")
            category, _, raw_page = requested.partition(":")
            state = self.live_views.get(key)
            page = int(raw_page) if raw_page.isascii() and raw_page.isdigit() else -1
            if (category not in {"all", "stl", "archives"} or not 0 <= page < 1000
                    or (state and state.sender != event.from_user.id)):
                await event.answer("This view expired. Run the search again.", show_alert=True)
                return
            reloaded = not state or state.expires < time.monotonic()
            if reloaded:
                request = self.recover_live_query(event)
                if request is None:
                    await event.answer("This view expired. Run the search again.", show_alert=True)
                    return
                await event.answer("Reloading this search.")
                key, state = self.new_live_search(event.from_user.id, *request, key=key)
                await self.reload_live_results(state, category, page)
            else:
                self.remember_live_view(key, state)
                await event.answer()
            notice = None
            if not reloaded and action == "live_further" and state.can_fetch:
                previous_count = len(state.hits)
                if await self.fetch_live_hits(state):
                    state.further_rounds += 1
                    added = len(state.hits) - previous_count
                    notice = f"Added {added} more matches." if added else "No additional matches on the pages checked."
                else:
                    notice = "No new Telegram pages were checked."
            text, markup = await self.unified_page(
                state, key, category=category, page=page, notice=notice, reloaded=reloaded,
            )
            self.remember_live_view(key, state)
            try:
                await event.message.edit_text(text, reply_markup=markup)
            except TelegramBadRequest as error:
                if "message is not modified" not in str(error).lower():
                    raise
            return
        public_only = event.from_user.id == getattr(self.settings, "public_search_user_id", 0)
        if public_only:
            action, _, value = (event.data or "").partition(":")
            key, _, arg = value.partition(":")
            view = self.views.get(key)
            if (action not in {"more", "scope", "file", "stl", "archive"} or arg == "private"
                    or not view or view[5] == "private"):
                await event.answer("This button is available only to the owner.", show_alert=True)
                return
        await event.answer()
        data = event.data or ""
        if data in {"sources", "status", "cancel"}:
            await self.info(event.message, data)
            return
        action, _, value = data.partition(":")
        if action in {"index", "similar"} and USERNAME.fullmatch(value):
            await self.queue(event.message, action, value)
            return
        key, _, arg = value.partition(":")
        if key not in self.views:
            await event.message.answer("This view expired. Run the search again.")
            return
        query, stl, archives, page, rows, scope, result_sets = self.views[key]
        if action == "deep":
            mode = ("deepstl" if archives else "deepstlonly") if stl else ("deepsearch" if archives else "deepmodels")
            await self.queue(event.message, mode, query, scope)
        elif action == "watch":
            self.watch(query, stl=stl, archives=archives, scope=scope)
            await event.message.answer("Watch saved.")
        elif action == "file" and arg in {"1", "2", "3", "4", "5"} and int(arg) <= len(rows):
            row = rows[int(arg) - 1]
            text, markup = self.view(row["filename"].rsplit(".", 1)[0], stl, archives, scope=scope, public_only=public_only)
            await event.message.edit_text(text, reply_markup=markup)
        elif action == "scope" and arg in SCOPES:
            text, markup = self.view(query, stl, archives, scope=arg, public_only=public_only)
            await event.message.edit_text(text, reply_markup=markup)
        elif action == "more":
            text, markup = self.view(query, stl, archives, page + 1, scope=scope, result_sets=result_sets, public_only=public_only)
            await event.message.answer(text, reply_markup=markup)
        elif action in {"stl", "archive"}:
            text, markup = self.view(query, not stl if action == "stl" else stl,
                                     not archives if action == "archive" else archives,
                                     scope=scope, public_only=public_only)
            await event.message.edit_text(text, reply_markup=markup)

    async def notify(self, job, report):
        owner = self.settings.owner_id
        mode, query = job["mode"], job["query"]
        if mode in DEEP_MODES:
            text, markup = self.view(query, stl=mode in {"deepstl", "deepstlonly"},
                                     archives=mode in {"deepstl", "deepsearch"},
                                     deep=not report.get("indexed_only"), scope=job["scope"])
            await self.bot.send_message(owner, text + "\n\n" + summary(report), reply_markup=markup)
        elif mode != "watch":
            lines = [f'Job {job["id"]} · {mode}', summary(report)]
            links = []
            for source in report.get("sources", [])[:5]:
                name = source["username"]
                lines.append(f'@{name} · {source["files"]} indexed files ({source["stl"]} STL filenames)')
                links.append([button(f"Index @{name}", action=f"index:{name}"),
                              button("Find similar channels", action=f"similar:{name}")])
                if source["directory_url"]:
                    links.append([button("TGDirectory listing", url=source["directory_url"])])
            await self.bot.send_message(owner, "\n\n".join(lines), reply_markup=keyboard(links) if links else None)
        await self.notify_watches()

    async def notify_watches(self):
        lines = ["Saved search matches"]
        links = []
        notified = []
        for watch in self.db.read("SELECT query, scope, stl_only, archives FROM saved_searches WHERE enabled LIMIT 50"):
            query, scope, stl, archives = watch
            sent = {row[0] for row in self.db.read("SELECT document FROM notifications WHERE query=?", (query,))}
            primary, fallback = self.matching_rows(query, stl, archives, scope)
            matches = [row for row in primary + fallback if row["rowid"] not in sent][:10 - len(notified)]
            if not matches:
                continue
            lines.append(f"{clip(query, 70)} · {SCOPES[scope]}")
            for row in matches:
                number = len(notified) + 1
                label = source_label(row["title"], row["kind"], row["left_chat"], row["visibility"])
                attachment = clip(row["filename"], 100)
                archive = " · archive contents unverified" if row["ext"] in ARCHIVES else ""
                action, note = self.indexed_result_action(self.settings.owner_id, number, row)
                lines.append(f"{number}. {attachment}{archive}\n{label}" + (f" · {note}" if note else ""))
                if action:
                    links.append([action])
                notified.append((query, row["rowid"]))
            if len(notified) == 10:
                break
        if notified:
            await self.bot.send_message(self.settings.owner_id, "\n\n".join(lines),
                                        reply_markup=keyboard(links) if links else None)
            with self.db.conn:
                self.db.conn.executemany("INSERT OR IGNORE INTO notifications VALUES(?,?)", notified)

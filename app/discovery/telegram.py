import asyncio
import re
import time
from collections import OrderedDict
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import PurePath
from threading import Lock

from telethon import errors, functions, types, utils

from app.search import EXTENSIONS, compact, normalize, split_query

USERNAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}\Z")
REFERENCE = re.compile(r"(?:https?://t\.me/(?:s/)?|(?<![\w@])@)([\w]{4,32})(?![\w])", re.ASCII)
LIVE_CHANNEL_TTL = 15 * 60
LIVE_CHANNEL_LIMIT = 256
LIVE_POST_CHANNEL_LIMIT = 2
LIVE_POST_BATCH_LIMIT = 25
LIVE_SEARCH_PAGE_SIZE = 50
CONTEXT_SEED_LIMIT = 2
CONTEXT_WINDOW = 16


class ContextFloodWait(errors.FloodWaitError):
    """Keep useful context hits when Telegram pauses the remaining lookups."""

    def __init__(self, error, hits):
        super().__init__(error.request, capture=error.seconds)
        self.hits = hits


@dataclass(frozen=True, repr=False)
class _PersonalFilesCursor:
    owner: object
    query: str
    rate: int
    peer: types.TypeInputPeer
    anchor: tuple[int, int]
    anchors: frozenset[tuple[int, int]]
    hits: frozenset[tuple[int, int]]


def public(chat):
    return isinstance(chat, types.Channel) and bool(chat.username) and not chat.restricted


def joined(chat):
    return (
        isinstance(chat, types.Channel) and not (chat.left or chat.restricted or chat.min)
    ) or (
        isinstance(chat, types.Chat) and not (chat.left or chat.deactivated or chat.migrated_to)
    )


def source_id(chat):
    return chat.id if public(chat) else utils.get_peer_id(chat)


def basic_group_post_link(chat_id, message_id):
    return f"tg://openmessage?chat_id={chat_id}&message_id={message_id}"


def attachment_document(message):
    media = getattr(message, "media", None)
    if not isinstance(media, types.MessageMediaDocument) or not isinstance(media.document, types.Document):
        return None
    document = media.document
    name = next((a.file_name for a in document.attributes if isinstance(a, types.DocumentAttributeFilename)), "")
    ext = PurePath(name).suffix.lower().lstrip(".")
    if ext not in EXTENSIONS:
        return None
    return document, name, ext


def attachment(chat, message, *, basic_group_link=False):
    details = attachment_document(message)
    if details is None:
        return None
    document, name, ext = details
    username = getattr(chat, "username", None)
    if username:
        link = f"https://t.me/{username}/{message.id}"
    elif isinstance(chat, types.Channel):
        link = f"https://t.me/c/{chat.id}/{message.id}"
    elif basic_group_link and isinstance(chat, types.Chat):
        link = basic_group_post_link(chat.id, message.id)
    else:
        link = ""
    return (message.id, link, name, ext, document.mime_type, document.size,
            (message.message or "") if username else "", message.date.isoformat())


def direct_reply_to(message):
    header = getattr(message, "reply_to", None)
    if not isinstance(header, types.MessageReplyHeader):
        return None
    peer = header.reply_to_peer_id
    if peer is not None and peer != message.peer_id:
        return None
    if header.forum_topic and header.reply_to_top_id in (None, header.reply_to_msg_id):
        return None
    return header.reply_to_msg_id


def context_match(seed, message):
    if seed.id == message.id or seed.peer_id != message.peer_id:
        return None
    if seed.grouped_id and seed.grouped_id == message.grouped_id:
        return "Album caption"
    if direct_reply_to(seed) == message.id or direct_reply_to(message) == seed.id:
        return "Linked reply"
    return None


class Telegram:
    def __init__(self, client, db, delay, *, reader="primary"):
        self.client = client
        self.db = db
        self.delay = delay
        self.last = 0
        self.reader = reader
        self.provider = "Telegram" if reader == "primary" else f"Telegram:{reader}"
        self.request_lock = asyncio.Lock()
        self._search_identity = object()
        self._live_channels = OrderedDict()
        self._live_channels_lock = Lock()
        self.pinned_chat_ids = ()

    async def call(self, request, *, cache_entities=True):
        async with self.request_lock:
            waits = self.db.read("SELECT retry FROM provider_health WHERE provider=?", (self.provider,))
            if waits and waits[0][0] > time.time():
                raise errors.FloodWaitError(request, capture=int(waits[0][0] - time.time()) + 1)
            await asyncio.sleep(max(0, self.last + self.delay - time.monotonic()))
            self.last = time.monotonic()
            session = None if cache_entities else self.client.session
            old_cache = None
            if session is not None:
                old_cache = session.save_entities
                session.save_entities = False
            try:
                return await self.client(request)
            except errors.FloodWaitError as exc:
                self.db.write("INSERT OR REPLACE INTO provider_health VALUES(?,'FloodWait',?)",
                              (self.provider, time.time() + exc.seconds))
                raise
            finally:
                if session is not None:
                    session.save_entities = old_cache

    async def personal_files(self, query):
        """One bounded document search using this reader's own Telegram account."""
        hits, _ = await self.personal_files_page(query)
        return hits

    async def context_files(self, query):
        """Find attachments explicitly linked to text hits in a bounded Telegram search."""
        stem, _ = split_query(query)
        terms = normalize(stem).split()
        if not terms:
            return []
        response = await self.call(functions.messages.SearchGlobalRequest(
            q=stem, filter=types.InputMessagesFilterEmpty(), min_date=None, max_date=None,
            offset_rate=0, offset_peer=types.InputPeerEmpty(), offset_id=0, limit=20,
        ), cache_entities=False)
        sources = {utils.get_peer_id(chat): chat for chat in response.chats if joined(chat)}
        blocked = self.db.read("SELECT chat,username FROM blocked_sources")
        blocked_ids = {row["chat"] for row in blocked}
        blocked_names = {(row["username"] or "").casefold() for row in blocked if row["username"]}
        self._remember_live_channels(sources.values())
        results = {}
        checked = 0
        seeds = [message for message in response.messages if isinstance(message, types.Message)
                 and message.message and all(term in compact(message.message) for term in terms)]
        seeds.sort(key=lambda message: bool(message.grouped_id or direct_reply_to(message) or message.replies),
                   reverse=True)
        for seed in seeds:
            source = sources.get(utils.get_peer_id(seed.peer_id))
            if source is None or source_id(source) in blocked_ids or utils.get_peer_id(source) in blocked_ids:
                continue
            if (getattr(source, "username", None) or "").casefold() in blocked_names:
                continue
            checked += 1
            try:
                async for message in self._context_messages(source, seed):
                    relation = context_match(seed, message)
                    row = attachment(source, message, basic_group_link=True) if relation else None
                    if row:
                        key = (utils.get_peer_id(message.peer_id), message.id)
                        caption = results[key][0][6] if key in results else (message.message or "")
                        section = f"\n[{relation}]\n{seed.message[:2000]}"
                        if section not in caption:
                            caption += section
                        results[key] = ((*row[:6], caption, row[7]), source.title)
            except errors.FloodWaitError as error:
                if results:
                    raise ContextFloodWait(error, list(results.values())) from error
                raise
            if checked >= CONTEXT_SEED_LIMIT:
                break
        return list(results.values())

    async def _context_messages(self, source, seed):
        try:
            peer = utils.get_input_peer(source)
        except (TypeError, ValueError):
            return
        parent = direct_reply_to(seed)
        requests = [(None, functions.messages.GetHistoryRequest(
            peer=peer, offset_id=seed.id, offset_date=None, add_offset=-CONTEXT_WINDOW,
            limit=2 * CONTEXT_WINDOW + 1, max_id=0, min_id=0, hash=0,
        ))]
        if parent:
            ids = [types.InputMessageID(parent)]
            request = (functions.channels.GetMessagesRequest(utils.get_input_channel(source), ids)
                       if isinstance(source, types.Channel) else functions.messages.GetMessagesRequest(ids))
            requests.append((parent, request))
        # A channel's linked discussion is a separate chat. Only query threads
        # with replies in the same supergroup as the text hit.
        replies = seed.replies
        if isinstance(source, types.Channel) and source.megagroup and replies and replies.replies and not replies.comments:
            requests.append((None, functions.messages.GetRepliesRequest(
                peer=peer, msg_id=seed.id, offset_id=0, offset_date=None, add_offset=0,
                limit=2 * CONTEXT_WINDOW, max_id=0, min_id=0, hash=0,
            )))
        seen = set()
        for requested_id, request in requests:
            if requested_id in seen:
                continue
            try:
                response = await self.call(request, cache_entities=False)
            except errors.FloodWaitError:
                raise
            except (errors.RPCError, OSError):
                continue
            for message in response.messages:
                if (isinstance(message, types.Message) and message.peer_id == seed.peer_id
                        and message.id not in seen):
                    seen.add(message.id)
                    yield message

    async def personal_files_page(self, query, cursor=None):
        """Return one page and an optional continuation for the same reader and query."""
        if cursor is not None and (not isinstance(cursor, _PersonalFilesCursor)
                                   or cursor.owner is not self._search_identity or cursor.query != query):
            raise ValueError("This Telegram search cursor belongs to a different reader or query")
        result = await self.call(functions.messages.SearchGlobalRequest(
            q=query, filter=types.InputMessagesFilterDocument(), min_date=None, max_date=None,
            offset_rate=cursor.rate if cursor else 0,
            offset_peer=cursor.peer if cursor else types.InputPeerEmpty(),
            offset_id=cursor.anchor[1] if cursor else 0, limit=LIVE_SEARCH_PAGE_SIZE,
        ), cache_entities=False)
        self._remember_live_channels(result.chats)
        chats = {utils.get_peer_id(chat): chat for chat in result.chats if joined(chat)}
        seen_hits = set(cursor.hits) if cursor else set()
        rows = []
        for message in result.messages:
            peer = getattr(message, "peer_id", None)
            if peer is None:
                continue
            peer_id = utils.get_peer_id(peer)
            chat = chats.get(peer_id)
            key = (peer_id, message.id)
            if chat is None or key in seen_hits:
                continue
            row = attachment(chat, message, basic_group_link=True)
            if row:
                # Rank live hits against captions without saving private captions in the index.
                live_row = (*row[:6], message.message or "", row[7])
                rows.append((live_row, chat.title))
                seen_hits.add(key)
        return rows, self._personal_files_continuation(query, result, cursor, seen_hits)

    def _personal_files_continuation(self, query, result, cursor, seen_hits):
        if not isinstance(result, types.messages.MessagesSlice):
            return None
        # Telegram's continuation is based on the raw results, including posts
        # the bot doesn't display. A filtered page can still lead to older hits.
        entities = {utils.get_peer_id(entity): entity for entity in (*result.users, *result.chats)}
        anchors = cursor.anchors if cursor else frozenset()
        for message in reversed(result.messages):
            peer = getattr(message, "peer_id", None)
            date = getattr(message, "date", None)
            if peer is None or (date is None and result.next_rate is None):
                continue
            peer_id = utils.get_peer_id(peer)
            anchor = (peer_id, message.id)
            try:
                if cursor and cursor.anchor[0] == peer_id:
                    input_peer = cursor.peer
                else:
                    input_peer = utils.get_input_peer(entities.get(peer_id, peer))
            except (TypeError, ValueError):
                continue
            if isinstance(input_peer, types.InputPeerEmpty):
                continue
            if anchor in anchors:
                break
            rate = result.next_rate if result.next_rate is not None else int(date.timestamp())
            return _PersonalFilesCursor(
                self._search_identity, query, rate, input_peer, anchor, anchors | {anchor}, frozenset(seen_hits),
            )
        return None

    def _remember_live_channels(self, chats):
        expires = time.monotonic() + LIVE_CHANNEL_TTL
        with self._live_channels_lock:
            for chat in chats:
                if isinstance(chat, types.ChannelForbidden):
                    self._live_channels.pop(chat.id, None)
                elif isinstance(chat, types.Channel):
                    if chat.left or chat.restricted:
                        self._live_channels.pop(chat.id, None)
                    elif joined(chat) and chat.access_hash is not None:
                        self._live_channels[chat.id] = (utils.get_input_channel(chat), expires)
                        self._live_channels.move_to_end(chat.id)
            while len(self._live_channels) > LIVE_CHANNEL_LIMIT:
                self._live_channels.popitem(last=False)

    def has_live_channel(self, channel_id):
        with self._live_channels_lock:
            ref = self._live_channels.get(channel_id)
            return bool(ref and ref[1] > time.monotonic())

    async def save_basic_post(self, chat_id, post_id):
        """Forward a verified basic-group file to this account's Saved Messages."""
        if type(chat_id) is not int or chat_id <= 0 or type(post_id) is not int or post_id <= 0:
            return False
        response = await self.call(functions.messages.GetMessagesRequest([types.InputMessageID(post_id)]),
                                   cache_entities=False)
        peer = types.PeerChat(chat_id)
        if not any(isinstance(message, types.Message) and message.id == post_id and message.peer_id == peer
                   and attachment_document(message) is not None for message in getattr(response, "messages", ())):
            return False
        await self.call(functions.messages.ForwardMessagesRequest(
            from_peer=types.InputPeerChat(chat_id), id=[post_id], to_peer=types.InputPeerSelf(),
        ), cache_entities=False)
        return True

    async def verify_live_channel_posts(self, posts):
        """Check exact documents using channel references seen by this account."""
        now = time.monotonic()
        batches = {}
        with self._live_channels_lock:
            for channel_id, message_id in posts:
                ref = self._live_channels.get(channel_id)
                if not ref or ref[1] <= now or type(message_id) is not int or message_id <= 0:
                    continue
                if channel_id not in batches:
                    if len(batches) >= LIVE_POST_CHANNEL_LIMIT:
                        continue
                    batches[channel_id] = (ref[0], set())
                ids = batches[channel_id][1]
                if len(ids) < LIVE_POST_BATCH_LIMIT:
                    ids.add(message_id)

        verified = set()
        for channel_id, (channel, ids) in batches.items():
            try:
                response = await self.call(functions.channels.GetMessagesRequest(
                    channel, [types.InputMessageID(message_id) for message_id in sorted(ids)],
                ), cache_entities=False)
            except errors.FloodWaitError:
                break
            except (errors.RPCError, OSError):
                continue
            verified.update(
                (channel_id, message.id) for message in response.messages
                if isinstance(message, types.Message) and message.id in ids
                and isinstance(message.peer_id, types.PeerChannel) and message.peer_id.channel_id == channel_id
                and isinstance(message.media, types.MessageMediaDocument)
                and isinstance(message.media.document, types.Document)
            )
        return verified

    async def dialogues(self, network_lock=None):
        """List joined chat entities, ignoring bundled message text and user data."""
        offset_date, offset_id, offset_peer = None, 0, types.InputPeerEmpty()
        seen_offsets = set()
        pins = {}
        while True:
            async with network_lock if network_lock is not None else nullcontext():
                result = await self.call(functions.messages.GetDialogsRequest(
                    offset_date, offset_id, offset_peer, 100, 0, exclude_pinned=bool(offset_id),
                ), cache_entities=False)
            if not isinstance(result, (types.messages.Dialogs, types.messages.DialogsSlice)):
                raise RuntimeError("Telegram did not return the dialogue inventory")
            entities = {utils.get_peer_id(chat): chat for chat in result.chats}
            for dialog in result.dialogs:
                if not isinstance(dialog, types.Dialog):
                    continue
                peer_id = utils.get_peer_id(dialog.peer)
                chat = entities.get(peer_id)
                if joined(chat):
                    if dialog.pinned:
                        pins[peer_id] = None
                    yield chat
            if not isinstance(result, types.messages.DialogsSlice) or len(result.dialogs) < 100:
                self.pinned_chat_ids = tuple(pins)
                return
            entities.update((user.id, user) for user in result.users)
            # Only the last dialog's timestamp and message ID are used to paginate.
            messages = {(utils.get_peer_id(message.peer_id), message.id): message.date
                        for message in result.messages if getattr(message, "peer_id", None)
                        and getattr(message, "date", None)}
            for dialog in reversed(result.dialogs):
                if not isinstance(dialog, types.Dialog):
                    continue
                peer = utils.get_peer_id(dialog.peer)
                day = messages.get((peer, dialog.top_message))
                if day is not None and peer in entities:
                    try:
                        offset_peer = utils.get_input_peer(entities[peer])
                    except (TypeError, ValueError):
                        continue
                    offset_date, offset_id = day, dialog.top_message
                    key = (peer, dialog.top_message)
                    if key in seen_offsets:
                        raise RuntimeError("Telegram dialogue pagination repeated an offset")
                    seen_offsets.add(key)
                    break
            else:
                raise RuntimeError("Telegram dialogue pagination has no usable offset")

    async def keywords(self, query):
        result = await self.call(functions.contacts.SearchRequest(query, 12))
        return [chat.username for chat in result.chats if public(chat)]

    async def resolve(self, username):
        result = await self.call(functions.contacts.ResolveUsernameRequest(username))
        return next((chat for chat in result.chats if public(chat) and chat.id == result.peer.channel_id), None) \
            if isinstance(result.peer, types.PeerChannel) else None

    async def similar(self, chat):
        result = await self.call(functions.channels.GetChannelRecommendationsRequest(utils.get_input_channel(chat)))
        return [entry.username for entry in getattr(result, "chats", []) if public(entry)]

    async def references(self, chat):
        details = await self.call(functions.channels.GetFullChannelRequest(utils.get_input_channel(chat)))
        return [name.lower() for name in REFERENCE.findall(details.full_chat.about or "")[:8]]

    async def _search_chat_documents(self, chat, query, *, cache_entities):
        peer_id = utils.get_peer_id(chat)
        result = await self.call(functions.messages.SearchRequest(
            peer=utils.get_input_peer(chat), q=query, filter=types.InputMessagesFilterDocument(),
            min_date=None, max_date=None, offset_id=0, add_offset=0, limit=30, max_id=0, min_id=0, hash=0,
        ), cache_entities=cache_entities)
        return [message for message in getattr(result, "messages", [])
                if isinstance(message, types.Message) and message.peer_id is not None
                and utils.get_peer_id(message.peer_id) == peer_id]

    async def joined_files(self, chat, query):
        """Check one known peer for this reader without adding it to the index."""
        if not joined(chat):
            return []
        messages = await self._search_chat_documents(chat, query, cache_entities=False)
        self._remember_live_channels((chat,))
        return [((*row[:6], message.message or "", row[7]), chat.title)
                for message in messages if (row := attachment(chat, message, basic_group_link=True))]

    async def find_documents(self, chat, queries):
        added = 0
        for query in queries:
            messages = await self._search_chat_documents(chat, query, cache_entities=public(chat))
            documents = [document for message in messages if (document := attachment(chat, message))]
            added += self.db.store_page(source_id(chat), documents)
        return added

    async def fetch_documents(self, chat, message_ids):
        if not public(chat):
            return 0
        ids = {message_id for message_id in message_ids if type(message_id) is int and message_id > 0}
        if not ids:
            return 0
        result = await self.call(functions.channels.GetMessagesRequest(
            utils.get_input_channel(chat), [types.InputMessageID(id) for id in sorted(ids)[:25]],
        ))
        documents = [document for message in getattr(result, "messages", [])
                     if isinstance(message, types.Message) and message.id in ids
                     and utils.get_peer_id(message.peer_id) == utils.get_peer_id(chat)
                     and (document := attachment(chat, message))]
        return self.db.store_page(source_id(chat), documents)

    async def scan(self, chat, pages, *, backfill=None):
        peer = utils.get_input_peer(chat)
        peer_id = utils.get_peer_id(peer)
        chat_id = source_id(chat)
        state = self.db.read("SELECT * FROM scan_state WHERE chat=?", (chat_id,))
        oldest, newest, exhausted, catchup_offset, catchup_head = tuple(state[0])[1:] if state else (0, 0, 0, 0, 0)
        added, links = 0, {}
        for page in range(pages):
            if backfill is None:
                recent = bool(state) and (page == 0 or bool(catchup_offset))
            else:
                recent = not backfill and bool(state)
            if exhausted and not recent:
                break
            offset = catchup_offset if recent else oldest
            response = await self.call(functions.messages.SearchRequest(
                peer=peer, q="", filter=types.InputMessagesFilterDocument(), min_date=None, max_date=None,
                offset_id=offset, add_offset=0, limit=50, max_id=0,
                min_id=max(0, newest - 1) if recent else 0, hash=0,
            ), cache_entities=public(chat))
            messages = [message for message in getattr(response, "messages", [])
                        if isinstance(message, types.Message) and utils.get_peer_id(message.peer_id) == peer_id]
            documents = []
            forwarded = {item.id: item.username for item in getattr(response, "chats", []) if public(item)}
            for message in messages:
                doc = attachment(chat, message)
                if doc:
                    documents.append(doc)
                if doc and public(chat):
                    for name in REFERENCE.findall(message.message or "")[:8]:
                        links[name.lower()] = "mention"
                    origin = getattr(message.fwd_from, "from_id", None)
                    if isinstance(origin, types.PeerChannel) and origin.channel_id in forwarded:
                        links[forwarded[origin.channel_id].lower()] = "forward"
            if messages:
                high = max(message.id for message in messages)
                low = min(message.id for message in messages)
                if recent:
                    catchup_head = max(catchup_head, high)
                    catchup_offset = low
                else:
                    newest = max(newest, high)
                    oldest = low
            if recent and (len(messages) < 50 or catchup_offset <= newest):
                newest = max(newest, catchup_head)
                catchup_offset = catchup_head = 0
            elif not recent:
                exhausted = len(messages) < 50
            added += self.db.store_page(chat_id, documents, oldest, newest, exhausted, catchup_offset, catchup_head)
            if backfill is False and recent and not catchup_offset:
                break
        await self.verify(chat)
        return added, links

    async def verify(self, chat):
        chat_id = source_id(chat)
        stale = self.db.read(
            "SELECT message FROM documents WHERE chat=? AND verified<? ORDER BY verified LIMIT 25",
            (chat_id, time.time() - 7 * 86400),
        )
        if not stale:
            return
        ids = [row[0] for row in stale]
        messages = [types.InputMessageID(id) for id in ids]
        request = (functions.channels.GetMessagesRequest(utils.get_input_channel(chat), messages)
                   if isinstance(chat, types.Channel) else functions.messages.GetMessagesRequest(messages))
        result = await self.call(request, cache_entities=public(chat))
        for message in getattr(result, "messages", []):
            if message.id not in ids:
                continue
            if isinstance(message, types.Message) and utils.get_peer_id(message.peer_id) == utils.get_peer_id(chat):
                if document := attachment(chat, message):
                    self.db.store_page(chat_id, [document])
                else:
                    self.db.write("DELETE FROM documents WHERE chat=? AND message=?", (chat_id, message.id))
            elif isinstance(message, types.MessageEmpty):
                self.db.write("DELETE FROM documents WHERE chat=? AND message=?", (chat_id, message.id))

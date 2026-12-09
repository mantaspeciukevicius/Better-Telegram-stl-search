import json
import sqlite3
import time
from pathlib import Path

from app.search import ARCHIVES, EXTENSIONS, compact, normalize, query_variants, rank, split_query

SCHEMA = """
CREATE TABLE sources (
 id INTEGER PRIMARY KEY, username TEXT NOT NULL COLLATE NOCASE,
 title TEXT NOT NULL, kind TEXT NOT NULL, directory_url TEXT, accessible INTEGER DEFAULT 1,
 left_chat INTEGER NOT NULL, checked REAL NOT NULL, visibility TEXT NOT NULL DEFAULT 'public'
);
CREATE INDEX source_names ON sources(username);
CREATE TABLE source_origins (
 source INTEGER REFERENCES sources(id), origin TEXT, PRIMARY KEY(source, origin)
);
CREATE TABLE source_edges (
 source INTEGER REFERENCES sources(id), target TEXT, kind TEXT,
 PRIMARY KEY(source,target,kind)
);
CREATE TABLE documents (
 rowid INTEGER PRIMARY KEY AUTOINCREMENT, chat INTEGER REFERENCES sources(id), message INTEGER,
 original_link TEXT NOT NULL, filename TEXT NOT NULL, normalized TEXT NOT NULL,
 compact TEXT NOT NULL, ext TEXT NOT NULL, mime TEXT, size INTEGER, caption TEXT NOT NULL,
 uploaded TEXT NOT NULL, indexed REAL NOT NULL, verified REAL NOT NULL,
 UNIQUE(chat,message)
);
CREATE VIRTUAL TABLE documents_fts USING fts5(normalized, caption, content='documents');
CREATE VIRTUAL TABLE documents_tri USING fts5(compact, content='documents', tokenize='trigram');
CREATE INDEX documents_compact ON documents(compact);
CREATE TRIGGER docs_insert AFTER INSERT ON documents BEGIN
 INSERT INTO documents_fts(rowid,normalized,caption) VALUES(new.rowid,new.normalized,new.caption);
 INSERT INTO documents_tri(rowid,compact) VALUES(new.rowid,new.compact);
END;
CREATE TRIGGER docs_delete AFTER DELETE ON documents BEGIN
 INSERT INTO documents_fts(documents_fts,rowid,normalized,caption) VALUES('delete',old.rowid,old.normalized,old.caption);
 INSERT INTO documents_tri(documents_tri,rowid,compact) VALUES('delete',old.rowid,old.compact);
END;
CREATE TRIGGER docs_update AFTER UPDATE OF normalized,caption,compact ON documents BEGIN
 INSERT INTO documents_fts(documents_fts,rowid,normalized,caption) VALUES('delete',old.rowid,old.normalized,old.caption);
 INSERT INTO documents_tri(documents_tri,rowid,compact) VALUES('delete',old.rowid,old.compact);
 INSERT INTO documents_fts(rowid,normalized,caption) VALUES(new.rowid,new.normalized,new.caption);
 INSERT INTO documents_tri(rowid,compact) VALUES(new.rowid,new.compact);
END;
CREATE TABLE scan_state (chat INTEGER PRIMARY KEY, oldest INTEGER, newest INTEGER, exhausted INTEGER DEFAULT 0, catchup_offset INTEGER DEFAULT 0, catchup_head INTEGER DEFAULT 0);
CREATE TABLE jobs (id INTEGER PRIMARY KEY, mode TEXT, query TEXT, state TEXT, progress TEXT, created REAL, result TEXT, scope TEXT NOT NULL DEFAULT 'both', retry_at REAL NOT NULL DEFAULT 0, stl_only INTEGER NOT NULL DEFAULT 0, archives INTEGER NOT NULL DEFAULT 1);
CREATE TABLE provider_cache (provider TEXT, query TEXT, body TEXT, until REAL, PRIMARY KEY(provider,query));
CREATE TABLE provider_health (provider TEXT PRIMARY KEY, error TEXT, retry REAL);
CREATE TABLE blocked_sources (username TEXT PRIMARY KEY COLLATE NOCASE, chat INTEGER);
CREATE TABLE saved_searches (query TEXT PRIMARY KEY COLLATE NOCASE, enabled INTEGER DEFAULT 1, next_run REAL NOT NULL DEFAULT 0, scope TEXT NOT NULL DEFAULT 'both', stl_only INTEGER NOT NULL DEFAULT 0, archives INTEGER NOT NULL DEFAULT 1);
CREATE TABLE notifications (query TEXT, document INTEGER, PRIMARY KEY(query,document));
"""

ACCOUNT_SCHEMA = """
CREATE TABLE source_memberships (
 chat INTEGER NOT NULL REFERENCES sources(id), reader TEXT NOT NULL, joined INTEGER NOT NULL,
 PRIMARY KEY(chat,reader)
);
CREATE TABLE private_grants (chat INTEGER NOT NULL, reader TEXT NOT NULL, PRIMARY KEY(chat,reader));
CREATE TABLE private_backup_block (id INTEGER PRIMARY KEY CHECK(id=1));
CREATE TABLE inventory_scans (
 chat INTEGER PRIMARY KEY REFERENCES sources(id) ON DELETE CASCADE,
 next_scan REAL NOT NULL DEFAULT 0, last_scan REAL, scan_error TEXT
);
"""


class Database:
    def __init__(self, path, storage=None):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA secure_delete=ON")
        self.storage = storage
        if storage:
            storage.configure_connection(self.conn)
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            self.conn.executescript("BEGIN;\n" + SCHEMA + ACCOUNT_SCHEMA + "\nPRAGMA user_version=5;\nCOMMIT;")
        if version == 1:
            self.conn.executescript("""BEGIN;
            ALTER TABLE scan_state ADD COLUMN catchup_offset INTEGER DEFAULT 0;
            ALTER TABLE scan_state ADD COLUMN catchup_head INTEGER DEFAULT 0;
            PRAGMA user_version=2;
            COMMIT;""")
        if version in {1, 2}:
            self.conn.executescript("""BEGIN;
            ALTER TABLE saved_searches ADD COLUMN next_run REAL NOT NULL DEFAULT 0;
            PRAGMA user_version=3;
            COMMIT;""")
        if version in {1, 2, 3}:
            self.conn.executescript("""BEGIN;
            ALTER TABLE jobs ADD COLUMN scope TEXT NOT NULL DEFAULT 'both';
            PRAGMA user_version=4;
            COMMIT;""")
        if 1 <= version <= 4:
            self.conn.executescript("""BEGIN;
            ALTER TABLE sources ADD COLUMN visibility TEXT NOT NULL DEFAULT 'public';
            ALTER TABLE jobs ADD COLUMN retry_at REAL NOT NULL DEFAULT 0;
            ALTER TABLE jobs ADD COLUMN stl_only INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE jobs ADD COLUMN archives INTEGER NOT NULL DEFAULT 1;
            ALTER TABLE saved_searches ADD COLUMN scope TEXT NOT NULL DEFAULT 'both';
            ALTER TABLE saved_searches ADD COLUMN stl_only INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE saved_searches ADD COLUMN archives INTEGER NOT NULL DEFAULT 1;
            CREATE INDEX documents_compact ON documents(compact);
            """ + ACCOUNT_SCHEMA + """
            INSERT INTO source_memberships SELECT id,'primary',NOT left_chat FROM sources;
            PRAGMA user_version=5;
            COMMIT;""")
        elif version not in {0, 5}:
            raise RuntimeError("Unsupported database schema")

    def read(self, sql, args=()):
        return self.conn.execute(sql, args).fetchall()

    def write(self, sql, args=()):
        with self.conn:
            return self.conn.execute(sql, args).lastrowid

    def source(self, chat, username, title, kind, left, origin, directory_url=None, *, reader=None, private=False):
        if private and not self.read("SELECT 1 FROM private_grants WHERE chat=? AND reader=?", (chat, reader)):
            raise PermissionError("Private source requires approval")
        with self.conn:
            if username:
                self.conn.execute("UPDATE sources SET accessible=0 WHERE username=? AND id<>?", (username, chat))
            if private and chat < -1_000_000_000_000:
                public_id = -chat - 1_000_000_000_000
                self.conn.execute("UPDATE sources SET accessible=0 WHERE id=?", (public_id,))
            self.conn.execute(
                """INSERT INTO sources VALUES(?,?,?,?,?,1,?,?,?)
                ON CONFLICT(id) DO UPDATE SET username=excluded.username,title=excluded.title,
                accessible=1,checked=excluded.checked,left_chat=excluded.left_chat,
                visibility=excluded.visibility,kind=excluded.kind,
                directory_url=COALESCE(excluded.directory_url,sources.directory_url)""",
                (chat, username or "", title, kind, directory_url, left, time.time(), "private" if private else "public"),
            )
            self.conn.execute("INSERT OR IGNORE INTO source_origins VALUES (?,?)", (chat, origin))
            if reader is not None:
                self._set_membership(chat, reader, not left)

    def _set_membership(self, chat, reader, joined):
        self.conn.execute("INSERT OR REPLACE INTO source_memberships VALUES(?,?,?)", (chat, reader, joined))
        self.conn.execute("""UPDATE sources SET left_chat=NOT EXISTS
            (SELECT 1 FROM source_memberships WHERE chat=? AND joined) WHERE id=?""", (chat, chat))

    def set_membership(self, chat, reader, joined):
        with self.conn:
            self._set_membership(chat, reader, joined)

    def finish_inventory(self, reader, seen_ids):
        previous = self.read("SELECT chat FROM source_memberships WHERE reader=? AND joined", (reader,))
        with self.conn:
            for row in previous:
                if row["chat"] not in seen_ids:
                    self._set_membership(row["chat"], reader, False)

    def hide_disconnected_private_readers(self, connected):
        rows = self.read("""SELECT m.chat,m.reader FROM source_memberships m
            JOIN sources s ON s.id=m.chat WHERE s.visibility='private' AND m.joined""")
        with self.conn:
            for row in rows:
                if row["reader"] not in connected:
                    self._set_membership(row["chat"], row["reader"], False)

    def allow_private(self, chat, reader):
        if chat >= 0:
            raise ValueError("A private grant requires a marked peer ID")
        with self.conn:
            self.conn.execute("INSERT OR IGNORE INTO private_backup_block VALUES(1)")
            self.conn.execute("INSERT OR IGNORE INTO private_grants VALUES(?,?)", (chat, reader))

    def revoke_private(self, chat, reader):
        with self.conn:
            self.conn.execute("DELETE FROM private_grants WHERE chat=? AND reader=?", (chat, reader))
            if self.read("SELECT 1 FROM private_grants WHERE chat=?", (chat,)):
                self.conn.execute("DELETE FROM source_memberships WHERE chat=? AND reader=?", (chat, reader))
                return
            self.conn.execute("DELETE FROM notifications WHERE document IN (SELECT rowid FROM documents WHERE chat=?)", (chat,))
            for table, field in (("documents", "chat"), ("scan_state", "chat"), ("source_edges", "source"),
                                 ("source_origins", "source"), ("source_memberships", "chat"), ("sources", "id")):
                self.conn.execute(f"DELETE FROM {table} WHERE {field}=?", (chat,))
            if not self.read("SELECT 1 FROM private_grants"):
                self.conn.execute("DELETE FROM notifications WHERE query IN (SELECT query FROM saved_searches WHERE scope='private')")
                self.conn.execute("DELETE FROM saved_searches WHERE scope='private'")
                self.conn.execute("DELETE FROM jobs WHERE scope='private' AND state<>'running'")

    def prune(self, now):
        with self.conn:
            self.conn.execute("DELETE FROM provider_cache WHERE until<=?", (now,))
            self.conn.execute("""DELETE FROM jobs WHERE state IN ('done','partial','failed','cancelled') AND
                (created<? OR id NOT IN (SELECT id FROM jobs ORDER BY id DESC LIMIT 1000))""", (now - 30 * 86400,))
            self.conn.execute("DELETE FROM notifications WHERE document NOT IN (SELECT rowid FROM documents)")

    def store_page(self, chat, documents, oldest=None, newest=0, exhausted=False, catchup_offset=0, catchup_head=0):
        if self.storage:
            self.storage.require_space()
        added = 0
        with self.conn:
            if oldest is not None:
                self.conn.execute(
                    """INSERT INTO scan_state VALUES(?,?,?,?,?,?) ON CONFLICT(chat) DO UPDATE SET
                    oldest=excluded.oldest,newest=excluded.newest,exhausted=excluded.exhausted,
                    catchup_offset=excluded.catchup_offset,catchup_head=excluded.catchup_head""",
                    (chat, oldest, newest, exhausted, catchup_offset, catchup_head),
                )
            for message, link, name, ext, mime, size, caption, uploaded in documents:
                now = time.time()
                fields = (link, name, normalize(name), compact(name), ext, mime, size, caption, uploaded, now)
                cursor = self.conn.execute(
                    """INSERT OR IGNORE INTO documents(chat,message,original_link,filename,normalized,compact,
                    ext,mime,size,caption,uploaded,verified,indexed) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (chat, message, *fields, now),
                )
                added += cursor.rowcount
                if not cursor.rowcount:
                    self.conn.execute(
                        """UPDATE documents SET original_link=?,filename=?,normalized=?,compact=?,ext=?,
                        mime=?,size=?,caption=?,uploaded=?,verified=? WHERE chat=? AND message=?""",
                        (*fields, chat, message),
                    )
        return added

    def results(self, query, stl_only=False, archives=True, limit=100, scope="both", archives_only=False):
        stem, requested_extension = split_query(query)
        terms = normalize(stem).split()
        if limit <= 0 or (not terms and not requested_extension):
            return []
        if scope not in {"both", "joined", "unjoined", "private"}:
            raise ValueError(f"Unknown search scope: {scope}")
        extensions = EXTENSIONS
        if requested_extension:
            extensions = extensions & {requested_extension}
        if stl_only:
            extensions = extensions & {"stl"}
        if not archives:
            extensions = extensions - ARCHIVES
        if archives_only:
            extensions = extensions & ARCHIVES
        if not extensions:
            return []

        extensions = sorted(extensions)
        left_chat = {"joined": 0, "unjoined": 1}.get(scope)
        visibility = "private" if scope == "private" else "public"
        join = "JOIN sources s ON d.chat=s.id"
        extension_slots = ", ".join("?" for _ in extensions)
        eligible = f"""s.accessible AND s.visibility=? AND (? IS NULL OR s.left_chat=?)
            AND d.ext IN ({extension_slots}) AND NOT EXISTS
            (SELECT 1 FROM blocked_sources b WHERE b.chat=s.id OR b.username=s.username)"""
        if scope == "private":
            eligible += """ AND EXISTS (
                SELECT 1 FROM source_memberships m
                JOIN private_grants g ON g.chat=m.chat AND g.reader=m.reader
                WHERE m.chat=s.id AND m.joined
            )"""
        eligibility_args = (visibility, left_chat, left_chat, *extensions)
        variants = query_variants(query)
        candidates = set()
        for variant in variants:
            variant_stem, _ = split_query(variant)
            terms = normalize(variant_stem).split()
            target = "".join(terms)
            if not target:
                continue
            exact = [target + ext for ext in extensions]
            exact_slots = ", ".join("?" for _ in exact)
            candidates.update(row[0] for row in self.read(
                f"""SELECT d.rowid FROM documents d {join}
                WHERE {eligible} AND d.compact IN ({exact_slots})
                ORDER BY d.uploaded DESC, d.rowid DESC LIMIT ?""",
                (*eligibility_args, *exact, limit),
            ))
            for table, pattern in (
                ("documents_fts", " OR ".join(f'"{term}"*' for term in terms)),
                ("documents_tri", f'"{target}"'),
            ):
                candidates.update(row[0] for row in self.read(
                    f"""SELECT d.rowid FROM {table} JOIN documents d ON d.rowid={table}.rowid {join}
                    WHERE {table} MATCH ? AND {eligible} ORDER BY {table}.rank LIMIT 1000""",
                    (pattern, *eligibility_args),
                ))
        # A bounded recent pass catches spelling errors and short substrings without FTS matches.
        candidates.update(row[0] for row in self.read(
            f"""SELECT d.rowid FROM documents d {join}
            WHERE {eligible} ORDER BY d.rowid DESC LIMIT 2000""",
            eligibility_args,
        ))
        if not candidates:
            return []
        placeholders = ",".join("?" for _ in candidates)
        rows = self.read(
            f"""SELECT d.*,s.username,s.title,s.kind,s.left_chat,s.visibility,
                CASE WHEN s.visibility='private' THEN (
                    SELECT group_concat(g.reader, ', ') FROM private_grants g
                    JOIN source_memberships m ON m.chat=g.chat AND m.reader=g.reader AND m.joined
                    WHERE g.chat=s.id
                ) END AS approved_readers,
                (SELECT group_concat(m.reader, ', ') FROM source_memberships m
                 WHERE m.chat=s.id AND m.joined) AS joined_readers
            FROM documents d {join} WHERE {eligible} AND d.rowid IN ({placeholders})""",
            (*eligibility_args, *candidates),
        )
        results = []
        for row in rows:
            matches = []
            for index, variant in enumerate(variants):
                match = rank(variant, row["filename"], row["caption"], row["ext"],
                             alias_search=len(variants) > 1)
                if match:
                    score, label = match
                    matches.append(((score[0], index == 0, *score[1:]), -index, label))
            if matches:
                score, index, label = max(matches)
                if index and score[0]:
                    label = "Alternate name: " + label.lower()
                link = row["original_link"] if row["visibility"] == "private" else (
                    f'https://t.me/{row["username"]}/{row["message"]}')
                results.append((score, row["uploaded"], row["rowid"], dict(row, match=label, link=link)))
        results.sort(key=lambda result: result[:3], reverse=True)
        unique = {}
        for _, _, _, row in results:
            if row["size"] and row["size"] > 0:
                identity = (row["left_chat"], row["ext"], normalize(row["filename"]), row["size"])
            else:
                identity = (row["rowid"],)
            unique.setdefault(identity, row)
            if len(unique) == limit:
                break
        return list(unique.values())

    def job_progress(self, job_id, progress):
        self.write("UPDATE jobs SET progress=? WHERE id=?", (json.dumps(progress), job_id))

import argparse
import fcntl
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from app.database import ACCOUNT_SCHEMA, SCHEMA
from app.storage import StorageFullError

SNAPSHOT = re.compile(r"index-\d{4}-\d{2}-\d{2}\.sqlite$")
STAGING = re.compile(r"index-\d{4}-\d{2}-\d{2}(?:\.sqlite)?\.tmp(?:-journal|-wal|-shm)?$")


@contextmanager
def backup_lock(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / ".lock").open("a") as lock:
        os.fchmod(lock.fileno(), 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def snapshots(directory):
    return sorted(
        (path for path in directory.iterdir() if SNAPSHOT.fullmatch(path.name)
         and path.is_file() and not path.is_symlink()),
        reverse=True,
    )


def clear_staging(directory):
    for path in directory.iterdir():
        if STAGING.fullmatch(path.name):
            path.unlink(missing_ok=True)


def sync_directory(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def purge_backups(directory):
    """Remove only index snapshots and staging files belonging to this application."""
    with backup_lock(directory):
        paths = snapshots(directory)
        for path in paths:
            path.unlink()
        clear_staging(directory)
        sync_directory(directory)
        return len(paths)


def contains_private_data(source):
    tables = {
        row[0] for row in source.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
            "('private_grants','private_backup_block','sources')"
        )
    }
    for table in ("private_grants", "private_backup_block"):
        if table in tables and source.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
            return True
    if "sources" in tables:
        columns = {row[1] for row in source.execute("PRAGMA table_info(sources)")}
        if "visibility" in columns:
            return bool(source.execute("SELECT 1 FROM sources WHERE visibility='private' LIMIT 1").fetchone())
    return False


def prune_backups(directory, retain):
    for path in snapshots(directory)[retain:]:
        path.unlink()


def reserve_backup_space(directory, guard, next_size):
    if guard is None:
        return
    budget = guard.backup_budget_bytes
    if next_size > budget:
        raise StorageFullError("One backup exceeds the configured backup budget")
    paths = snapshots(directory)
    while True:
        usage = guard.usage()
        if usage.backup_bytes + next_size <= budget and usage.available_bytes >= next_size:
            return
        if len(paths) < 2:
            # Keep the last known-good snapshot if the service cannot stage a replacement.
            raise StorageFullError("Insufficient space to stage a backup while keeping the last snapshot")
        paths.pop().unlink()


# Fixed columns keep private query, graph, and approval data out of v5 snapshots.
# Public source membership only records local reader aliases.
PUBLIC_TABLES = (
    ("sources", ("id", "username", "title", "kind", "directory_url", "accessible", "left_chat", "checked")),
    ("source_memberships", ("chat", "reader", "joined")),
    ("documents", ("chat", "message", "original_link", "filename", "normalized", "compact",
                   "ext", "mime", "size", "caption", "uploaded", "indexed", "verified")),
    ("scan_state", ("chat", "oldest", "newest", "exhausted", "catchup_offset", "catchup_head")),
    ("inventory_scans", ("chat", "next_scan", "last_scan")),
)


def copy_public_index(source, target, reserve_bytes):
    # Rebuild the public FTS from selected documents. No source database pages,
    # freelists, shadow tables, user search text, or private rows reach staging.
    page_size = target.execute("PRAGMA page_size").fetchone()[0]
    target.execute(f"PRAGMA max_page_count={reserve_bytes // page_size}")
    target.execute("PRAGMA foreign_keys=ON")
    target.executescript(SCHEMA + ACCOUNT_SCHEMA + "\nPRAGMA user_version=5;")
    for table, names in PUBLIC_TABLES:
        columns = ", ".join(names)
        parameters = ", ".join("?" for _ in names)
        if table == "sources":
            select = f"SELECT {columns} FROM sources WHERE visibility='public'"
        else:
            qualified = ", ".join(f"r.{field}" for field in names)
            select = (
                f"SELECT {qualified} FROM {table} AS r JOIN sources AS s ON r.chat=s.id "
                "WHERE s.visibility='public'"
            )
        insert = f"INSERT INTO {table} ({columns}) VALUES ({parameters})"
        rows = source.execute(select)
        while batch := rows.fetchmany(512):
            with target:
                target.executemany(insert, batch)
    # Copy exclusions only when independently associated with a public source.
    # This preserves hiding rules for indexed sources without copying unmatched
    # user input or the identifier of an approved private group.
    known_blocks = source.execute("""
        SELECT b.username, CASE WHEN b.chat=s.id THEN s.id END
        FROM blocked_sources AS b JOIN sources AS s ON
            (b.chat=s.id OR (b.chat IS NULL AND b.username=s.username))
        WHERE s.visibility='public'
    """)
    with target:
        target.executemany("INSERT OR IGNORE INTO blocked_sources(username,chat) VALUES(?,?)", known_blocks)


def backup(source, directory, *, guard=None, retain=14):
    if retain < 1:
        raise ValueError("Retain at least one backup")
    stamp = datetime.now(timezone.utc).date().isoformat()
    dest = directory / f"index-{stamp}.sqlite"
    tmp = dest.with_suffix(".tmp")
    with backup_lock(directory):
        clear_staging(directory)
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as src:
            # Inspection and copying share one read snapshot so newly granted
            # private data cannot appear between the privacy check and the copy.
            src.execute("BEGIN")
            version = src.execute("PRAGMA user_version").fetchone()[0]
            logical = version == 5
            if version > 5 or (not logical and contains_private_data(src)):
                return None
            if dest.is_file() and not dest.is_symlink():
                prune_backups(directory, retain)
                return dest
            page_size = src.execute("PRAGMA page_size").fetchone()[0]
            copy_bytes = page_size * src.execute("PRAGMA page_count").fetchone()[0]
            # Rebuilding public tables can pack pages differently. Cap staging at
            # this estimate even if some generated indexes are larger than expected.
            staging_bytes = copy_bytes + (max(131_072, copy_bytes // 8) if logical else 0)
            reserve_backup_space(directory, guard, staging_bytes + 4096)
            try:
                fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(fd)
                with closing(sqlite3.connect(tmp)) as target:
                    # Staging is disposable. Only the validated, synced file is installed.
                    target.execute("PRAGMA journal_mode=OFF")
                    if logical:
                        copy_public_index(src, target, staging_bytes)
                    else:
                        src.backup(target)
                    if target.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                        raise RuntimeError("SQLite backup integrity check failed")
                with tmp.open("rb") as handle:
                    os.fsync(handle.fileno())
                tmp.replace(dest)
                prune_backups(directory, retain)
                sync_directory(directory)
            finally:
                tmp.unlink(missing_ok=True)
        return dest


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, default=Path("data/index.sqlite"))
    parser.add_argument("--directory", type=Path, default=Path("backups"))
    arguments = parser.parse_args()
    path = backup(arguments.source, arguments.directory)
    print(path if path is not None else "Backup skipped")

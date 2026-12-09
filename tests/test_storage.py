import sqlite3

import pytest

from app.storage import StorageFullError, StorageGuard
from scripts.backup import backup, purge_backups


def directories(tmp_path):
    folders = [tmp_path / name for name in ("data", "sessions", "backups")]
    for folder in folders:
        folder.mkdir()
    return folders


def sparse(path, size):
    with path.open("wb") as file:
        file.truncate(size)


def test_storage_counts_wal_sessions_and_backups_under_50_gb(tmp_path, monkeypatch):
    data, sessions, backups = directories(tmp_path)
    guard = StorageGuard(data, sessions, backups)
    monkeypatch.setattr("app.storage.filesystem_free", lambda _: 60_000_000_000)
    sparse(data / "index.sqlite", 17_000_000_000)
    sparse(data / "index.sqlite-wal", 16_000_000_000)
    sparse(sessions / "indexer.session", 64_000)
    sparse(backups / "index-2020-01-01.sqlite", 6_000_000_000)
    usage = guard.require_space(10_000_000_000)
    assert usage.data_bytes == 17_000_000_000
    assert usage.wal_bytes == 16_000_000_000
    assert usage.session_bytes == 64_000
    assert usage.backup_bytes == 6_000_000_000
    assert usage.used_bytes == 39_032_064_000
    with pytest.raises(StorageFullError):
        guard.require_space(11_000_000_000)


def test_filesystem_reserve_can_block_a_small_index(tmp_path, monkeypatch):
    guard = StorageGuard(*directories(tmp_path))
    monkeypatch.setattr("app.storage.filesystem_free", lambda _: 999_999_999)
    assert guard.usage().blocked
    with pytest.raises(StorageFullError):
        guard.require_space()


def test_sqlite_page_limit_is_configured_on_each_connection(tmp_path):
    data, sessions, backups = directories(tmp_path)
    guard = StorageGuard(data, sessions, backups, limit_bytes=108_000, reserve_bytes=2_000,
                         backup_budget_bytes=10_000, log_reserve_bytes=0)
    path = data / "index.sqlite"
    for _ in range(2):
        with sqlite3.connect(path) as db:
            limit = guard.configure_connection(db)
            assert db.execute("PRAGMA max_page_count").fetchone()[0] == limit
            assert limit * db.execute("PRAGMA page_size").fetchone()[0] <= guard.database_budget_bytes
            db.execute("CREATE TABLE IF NOT EXISTS items (payload BLOB)")
            with pytest.raises(sqlite3.OperationalError, match="database or disk is full"):
                db.execute("INSERT INTO items VALUES (zeroblob(100000))")


def test_budgeted_backup_prunes_older_snapshots_and_preserves_unrelated_files(tmp_path, monkeypatch):
    data, sessions, backups = directories(tmp_path)
    monkeypatch.setattr("app.storage.filesystem_free", lambda _: 500_000)
    guard = StorageGuard(data, sessions, backups, limit_bytes=400_000, reserve_bytes=5_000,
                         backup_budget_bytes=26_000, log_reserve_bytes=0)
    source = data / "index.sqlite"
    with sqlite3.connect(source) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
        db.execute("INSERT INTO items VALUES (44)")
    sparse(backups / "index-2020-01-01.sqlite", 9_000)
    sparse(backups / "index-2020-01-02.sqlite", 8_000)
    sparse(backups / "user-file.txt", 1024)
    result = backup(source, backups, guard=guard)
    assert result is not None
    with sqlite3.connect(result) as snapshot:
        assert snapshot.execute("SELECT id FROM items").fetchone() == (44,)
    assert not (backups / "index-2020-01-01.sqlite").exists()
    assert (backups / "index-2020-01-02.sqlite").exists()
    assert purge_backups(backups) == 2
    assert (backups / "user-file.txt").exists()


@pytest.mark.parametrize("private_sql", [
    "CREATE TABLE private_grants(chat_id); INSERT INTO private_grants VALUES(3);",
    "CREATE TABLE sources(visibility); INSERT INTO sources VALUES('private');",
    "CREATE TABLE private_backup_block(id); INSERT INTO private_backup_block VALUES(1);",
])
def test_backups_skip_databases_with_private_index_state(tmp_path, private_sql):
    data, _, backups = directories(tmp_path)
    source = data / "index.sqlite"
    with sqlite3.connect(source) as db:
        db.executescript(private_sql)
    assert backup(source, backups) is None
    assert list(backups.glob("*.sqlite")) == []


def test_preserves_latest_snapshot_when_budget_cannot_fit_replacement(tmp_path):
    data, sessions, backups = directories(tmp_path)
    source = data / "index.sqlite"
    with sqlite3.connect(source) as db:
        db.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
    previous = backups / "index-2020-01-01.sqlite"
    sparse(previous, 12_000)
    guard = StorageGuard(data, sessions, backups, limit_bytes=400_000, reserve_bytes=5_000,
                         backup_budget_bytes=23_000, log_reserve_bytes=0)
    with pytest.raises(StorageFullError, match="keeping the last snapshot"):
        backup(source, backups, guard=guard)
    assert previous.exists()
    assert list(backups.glob("*.tmp")) == []


def test_v5_backup_keeps_public_searchable_and_never_copies_private_bytes(tmp_path):
    from app.database import Database

    data, sessions, snapshots = directories(tmp_path)
    source = data / "index.sqlite"
    db = Database(source)
    db.source(101, "public_space", "Public Space", "channel", False, "test", reader="primary")
    db.write("INSERT INTO private_grants(chat,reader) VALUES (?,?)", (-171, "private-reader-identifier"))
    db.source(-171, None, "PRIVATE TITLE SENTINEL", "group", False, "test",
              reader="private-reader-identifier", private=True)

    def store(chat, name, link, caption):
        db.store_page(chat, [(7, link, name, "stl", None, 25, caption, "2026-01-01")], 7, 7, True)

    store(101, "public-attachment.stl", "https://t.me/public_space/7", "public text")
    store(-171, "PRIVATE FILENAME SENTINEL.stl", "", "PRIVATE CAPTION SENTINEL")
    db.write("INSERT INTO jobs(mode,query,scope) VALUES ('deep','PRIVATE JOB SENTINEL','private')")
    db.write("INSERT INTO saved_searches(query,scope) VALUES ('PRIVATE WATCH SENTINEL','private')")
    db.write("INSERT INTO provider_cache VALUES ('test','PRIVATE CACHE SENTINEL','{}',0)")
    db.write("INSERT OR IGNORE INTO private_backup_block VALUES (1)")

    guard = StorageGuard(data, sessions, snapshots, limit_bytes=4_000_000, reserve_bytes=50_000,
                         backup_budget_bytes=1_000_000, log_reserve_bytes=0)
    snapshot = backup(source, snapshots, guard=guard)
    raw = snapshot.read_bytes()
    assert b"PRIVATE" not in raw
    assert b"private-reader-identifier" not in raw

    restored = Database(snapshot)
    assert [row["filename"] for row in restored.results("public-attachment")] == ["public-attachment.stl"]
    assert restored.read("SELECT chat,newest FROM scan_state")[0][:] == (101, 7)
    assert not restored.read("SELECT 1 FROM private_grants")
    assert not restored.read("SELECT 1 FROM source_memberships WHERE chat=-171")
    assert not restored.read("SELECT 1 FROM saved_searches")
    assert not restored.read("SELECT 1 FROM jobs")
    assert not restored.read("SELECT 1 FROM provider_cache")
    assert [row[0] for row in restored.read("PRAGMA integrity_check")] == ["ok"]
    restored.conn.close()
    db.conn.close()

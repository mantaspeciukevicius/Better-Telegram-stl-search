import os
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path

DEFAULT_LIMIT_BYTES = 50_000_000_000
DEFAULT_RESERVE_BYTES = 1_000_000_000
DEFAULT_BACKUP_BUDGET_BYTES = 10_000_000_000
DEFAULT_LOG_RESERVE_BYTES = 32_000_000
# Start checkpointing frequently and discard nonessential WAL space after a checkpoint.
WAL_RETAIN_BYTES = 16_777_216


class StorageFullError(RuntimeError):
    """The configured budget or filesystem free-space floor would be exceeded."""


@dataclass(frozen=True)
class StorageUsage:
    data_bytes: int
    wal_bytes: int
    session_bytes: int
    backup_bytes: int
    log_reserve_bytes: int
    free_bytes: int
    limit_bytes: int
    reserve_bytes: int

    @property
    def used_bytes(self):
        return self.data_bytes + self.wal_bytes + self.session_bytes + self.backup_bytes + self.log_reserve_bytes

    @property
    def available_bytes(self):
        return max(0, min(self.limit_bytes - self.used_bytes, self.free_bytes - self.reserve_bytes))

    @property
    def blocked(self):
        return self.available_bytes == 0


def directory_usage(directory):
    total = wal = 0

    def on_error(error):
        # A concurrent cleanup may remove a file or directory between listing and stat.
        if not isinstance(error, FileNotFoundError):
            raise error

    for root, _, files in os.walk(directory, followlinks=False, onerror=on_error):
        for name in files:
            try:
                info = (Path(root) / name).stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            size = max(info.st_size, info.st_blocks * 512)
            if name.endswith("-wal"):
                wal += size
            else:
                total += size
    return total, wal


def filesystem_free(directory):
    # A configured bind mount might not exist yet during setup or restore.
    while not directory.exists():
        directory = directory.parent
    return shutil.disk_usage(directory).free


class StorageGuard:
    def __init__(
        self, data_dir, session_dir, backup_dir, *,
        limit_bytes=DEFAULT_LIMIT_BYTES,
        reserve_bytes=DEFAULT_RESERVE_BYTES,
        backup_budget_bytes=DEFAULT_BACKUP_BUDGET_BYTES,
        log_reserve_bytes=DEFAULT_LOG_RESERVE_BYTES,
    ):
        self.data_dir = Path(data_dir).resolve()
        self.session_dir = Path(session_dir).resolve()
        self.backup_dir = Path(backup_dir).resolve()
        self.limit_bytes = limit_bytes
        self.reserve_bytes = reserve_bytes
        self.backup_budget_bytes = backup_budget_bytes
        self.log_reserve_bytes = log_reserve_bytes
        # Reserve a second database-sized share for the active WAL plus metadata and
        # image headroom. The backup budget and host low-water mark are independent.
        self.database_budget_bytes = (limit_bytes - backup_budget_bytes - log_reserve_bytes - 4 * reserve_bytes) // 2
        if min(reserve_bytes, backup_budget_bytes, log_reserve_bytes) < 0 or self.database_budget_bytes < 4096:
            raise ValueError("Storage limit is too small for the configured reserves")

    def usage(self):
        data, wal = directory_usage(self.data_dir)
        sessions = sum(directory_usage(self.session_dir))
        backups = sum(directory_usage(self.backup_dir))
        free = min(filesystem_free(directory) for directory in (self.data_dir, self.session_dir, self.backup_dir))
        return StorageUsage(data, wal, sessions, backups, self.log_reserve_bytes, free,
                            self.limit_bytes, self.reserve_bytes)

    def require_space(self, additional_bytes=0):
        usage = self.usage()
        if usage.blocked or additional_bytes > usage.available_bytes:
            raise StorageFullError("Storage budget or filesystem reserve reached")
        return usage

    def configure_connection(self, conn):
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        page_limit = self.database_budget_bytes // page_size
        if not page_limit:
            raise ValueError("Storage budget cannot fit one SQLite page")
        effective_limit = conn.execute(f"PRAGMA max_page_count={page_limit}").fetchone()[0]
        conn.execute(f"PRAGMA journal_size_limit={WAL_RETAIN_BYTES}")
        conn.execute("PRAGMA wal_autocheckpoint=1000")
        return effective_limit

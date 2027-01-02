"""The SQLite database: its connection, its transactions, its tables, and their upgrade.

The server and localmason-admin are two processes that have it open at the same time. So whatever
reads something and then writes because of it does both in one transaction().
"""

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

DATABASE_NAME = "localmason.db"  # in the data folder
PATIENCE = 30  # seconds to wait for another process that is writing

# AUTOINCREMENT: the ID of a deleted build is never given to a new one, which matters
# because logs and containers are named after it. So it is with keys, as builds name theirs.
# request and command are JSON. request is all that the client sent.
_BUILDS = """
CREATE TABLE IF NOT EXISTS builds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL UNIQUE,
    request TEXT NOT NULL,
    project TEXT NOT NULL,
    command TEXT NOT NULL,
    state TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    repo TEXT,
    "commit" TEXT,
    tree TEXT,
    dirty INTEGER NOT NULL,
    config_version TEXT NOT NULL,
    client TEXT NOT NULL,
    waiting_reason TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    exit_code INTEGER,
    reason TEXT,
    step TEXT,
    progress INTEGER,
    progress_message TEXT,
    log_size INTEGER NOT NULL DEFAULT 0,
    log_cut INTEGER NOT NULL DEFAULT 0,
    step_index INTEGER NOT NULL DEFAULT 0,
    step_log_offset INTEGER NOT NULL DEFAULT 0,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    cpus REAL,
    memory INTEGER,
    timeout INTEGER,
    stop_cause TEXT,
    stopping INTEGER NOT NULL DEFAULT 0
)
"""
# Each entry leads to the next version, the first one from version 0. That is a database from before
# accounts, or a new one, which gets the same tables first so that both take the same way.
# An entry never changes once it is released.
_UPGRADES = (
    (
        _BUILDS,
        "CREATE INDEX IF NOT EXISTS builds_state ON builds (state, id)",
        "CREATE TABLE IF NOT EXISTS keys "
        "(name TEXT PRIMARY KEY, hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL)",
        "ALTER TABLE builds ADD COLUMN user_id INTEGER",
        # The key that sent it, which may be revoked by now. NULL for a sign-in, or if not known.
        "ALTER TABLE builds ADD COLUMN key_id INTEGER",
        """
        CREATE TABLE users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE COLLATE NOCASE,
            role TEXT NOT NULL,
            password TEXT NOT NULL,
            must_change INTEGER NOT NULL,
            disabled INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE user_projects (
            user_id INTEGER NOT NULL,
            project TEXT NOT NULL,
            PRIMARY KEY (user_id, project)
        )
        """,
        """
        CREATE TABLE sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            hash TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        )
        """,
        "ALTER TABLE keys RENAME TO old_keys",
        """
        CREATE TABLE keys (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            name TEXT NOT NULL,
            hash TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL,
            last_used TEXT
        )
        """,
        "CREATE UNIQUE INDEX keys_name ON keys (COALESCE(user_id, 0), name)",
        "INSERT INTO keys (name, hash, created_at) "
        "SELECT name, hash, created_at FROM old_keys ORDER BY created_at, rowid",
        "DROP TABLE old_keys",
        # A build that is older than the key was sent with an earlier key of the same name.
        "UPDATE builds SET key_id = (SELECT keys.id FROM keys "
        "WHERE keys.name = builds.client AND keys.created_at <= builds.created_at)",
    ),
    (
        # Builds start by rank and then by ID. Only one that is moved gets a rank, below all others.
        "ALTER TABLE builds ADD COLUMN rank INTEGER NOT NULL DEFAULT 0",
        "CREATE INDEX builds_queue ON builds (state, rank, id)",
        # A row means that the queue is paused, by whom and since when.
        "CREATE TABLE pause "
        "(id INTEGER PRIMARY KEY CHECK (id = 1), user TEXT NOT NULL, since TEXT NOT NULL)",
    ),
    (
        # That the command of a build passed, stored before its files are collected.
        "ALTER TABLE builds ADD COLUMN passed INTEGER NOT NULL DEFAULT 0",
        # There may be a zip of this name, whole or not, until this is NULL again. The others are
        # set once the zip is whole, and stay when it is deleted.
        "ALTER TABLE builds ADD COLUMN artifact_name TEXT",
        "ALTER TABLE builds ADD COLUMN artifact_size INTEGER",
        "ALTER TABLE builds ADD COLUMN artifact_files INTEGER",
        "ALTER TABLE builds ADD COLUMN artifact_skipped INTEGER",
        "ALTER TABLE builds ADD COLUMN artifact_sha256 TEXT",
        "ALTER TABLE builds ADD COLUMN artifact_expires_at TEXT",
        # Why there are no files, or not any more.
        "ALTER TABLE builds ADD COLUMN artifacts_reason TEXT",
    ),
    # How often a server has begun to collect the files of a build.
    ("ALTER TABLE builds ADD COLUMN artifact_attempts INTEGER NOT NULL DEFAULT 0",),
    # Whether a build uses the package cache. NULL until that is decided, before its first step.
    ("ALTER TABLE builds ADD COLUMN packages INTEGER",),
    (
        # What an admin asked to clear, until that is done: see storage.py for the targets.
        "CREATE TABLE cleanups (target TEXT PRIMARY KEY, asked_at TEXT NOT NULL)",
        # When a build that used a project's package cache last ended.
        "CREATE TABLE cache_uses (project TEXT PRIMARY KEY, last_used TEXT NOT NULL)",
        # The images that the configuration named when the server last started, as JSON. No row if
        # it has not started since there is this table.
        "CREATE TABLE loaded (id INTEGER PRIMARY KEY CHECK (id = 1), images TEXT NOT NULL)",
        # Which run of the machine the last step of a build started in, as Linux names it. NULL if
        # that is not known, as for builds from before there was this column.
        "ALTER TABLE builds ADD COLUMN boot_id TEXT",
    ),
)


def utc(value: datetime) -> str:
    """Fixed-width UTC text, so that times also compare correctly as text."""
    if value.tzinfo is None:
        raise ValueError("a time needs a time zone")
    return value.astimezone(UTC).isoformat(timespec="microseconds")


class Database:
    """Safe to share between threads."""

    def __init__(self, path: Path):
        # Another process may have it open, hence the busy timeout.
        self._db = sqlite3.connect(path, timeout=PATIENCE, autocommit=True, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        try:
            self.rows("PRAGMA journal_mode = WAL")
            self._upgrade()
        except BaseException:
            self.close()
            raise

    def _upgrade(self) -> None:
        """All in one transaction, so that the old database stays as it is if anything fails."""
        with self.transaction():
            # Read in here, as another process may just have upgraded it.
            [[version]] = self.rows("PRAGMA user_version")
            if version > len(_UPGRADES):
                raise sqlite3.DatabaseError("it was made by a newer version of LocalMason")
            if version == len(_UPGRADES):
                return
            for statements in _UPGRADES[version:]:
                for sql in statements:
                    self.execute(sql)
            self.execute(f"PRAGMA user_version = {len(_UPGRADES)}")

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def execute(self, sql: str, params: tuple = ()) -> int:
        """Run a statement and return how many rows it changed."""
        with self._lock:
            return self._db.execute(sql, params).rowcount

    def execute_now(self, sql: str, params: tuple = ()) -> int:
        """The same, but raise OperationalError at once if another process is writing.

        To wait for that would hold up all other threads as well.
        """
        with self._lock:
            self._db.execute("PRAGMA busy_timeout = 0")
            try:
                return self.execute(sql, params)
            finally:
                self._db.execute(f"PRAGMA busy_timeout = {PATIENCE * 1000}")

    def rows(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """All that is done in it happens, or nothing. No other thread or process writes meanwhile.

        One inside of another is part of that one, and ends with it.
        """
        with self._lock:
            if self._db.in_transaction:
                yield
                return
            # IMMEDIATE: what is read in it cannot be out of date by the time of the first write.
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield
                self._db.execute("COMMIT")
            except BaseException:
                if self._db.in_transaction:  # SQLite ends it itself after some errors
                    self._db.execute("ROLLBACK")
                raise

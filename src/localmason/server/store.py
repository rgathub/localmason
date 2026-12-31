"""Builds and API keys, kept in SQLite."""

import builtins
import hashlib
import json
import re
import secrets
import sqlite3
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from localmason.protocol import FINAL, BuildRequest, BuildView, State
from localmason.server.config import NAME_PATTERN

DATABASE_NAME = "localmason.db"  # in the data folder

# AUTOINCREMENT: the ID of a deleted build is never given to a new one, which matters
# because logs and containers are named after it.
_COLUMNS = {
    "id": "INTEGER PRIMARY KEY AUTOINCREMENT",
    "request_id": "TEXT NOT NULL UNIQUE",
    "request": "TEXT NOT NULL",  # JSON: all that the client sent
    "project": "TEXT NOT NULL",
    "command": "TEXT NOT NULL",  # JSON
    "state": "TEXT NOT NULL",
    "source_kind": "TEXT NOT NULL",
    "repo": "TEXT",
    "commit": "TEXT",
    "tree": "TEXT",
    "dirty": "INTEGER NOT NULL",
    "config_version": "TEXT NOT NULL",
    "client": "TEXT NOT NULL",
    "waiting_reason": "TEXT",
    "created_at": "TEXT NOT NULL",
    "started_at": "TEXT",
    "finished_at": "TEXT",
    "exit_code": "INTEGER",
    "reason": "TEXT",
    "step": "TEXT",
    "progress": "INTEGER",
    "progress_message": "TEXT",
    "log_size": "INTEGER NOT NULL DEFAULT 0",
    "log_cut": "INTEGER NOT NULL DEFAULT 0",
    "step_index": "INTEGER NOT NULL DEFAULT 0",
    "step_log_offset": "INTEGER NOT NULL DEFAULT 0",
    "cancel_requested": "INTEGER NOT NULL DEFAULT 0",
    "cpus": "REAL",
    "memory": "INTEGER",
    "timeout": "INTEGER",
    "stop_cause": "TEXT",
    "stopping": "INTEGER NOT NULL DEFAULT 0",
}
# What may change while a build goes on. Its request is fixed, and only finish() records the end.
_UPDATABLE = frozenset(
    (
        "state tree started_at step step_index step_log_offset cancel_requested "
        "waiting_reason progress progress_message log_size log_cut cpus memory timeout stop_cause "
        "stopping"
    ).split()
)
_FINAL_SQL = ", ".join(f"'{state}'" for state in sorted(FINAL))
# position counts the queue from 1, the next build to run.
_SELECT = """
SELECT *, CASE WHEN state = 'queued' THEN
    (SELECT COUNT(*) FROM builds AS other WHERE other.state = 'queued' AND other.id <= builds.id)
END AS position FROM builds
"""


@dataclass(frozen=True)
class InternalRow:
    """What the engine keeps about a build and clients never see."""

    step_index: int
    step_log_offset: int
    cancel_requested: bool
    # The project's limits when the build left the queue. Its containers keep them.
    cpus: float | None = None
    memory: int | None = None
    timeout: int | None = None
    # The limit that a build went over, stored before it is stopped for it.
    stop_cause: str | None = None
    # Whether a step was about to be stopped for it, so that how it exited says nothing.
    stopping: bool = False


def _utc(value: datetime) -> str:
    """Fixed-width UTC text, so that times also compare correctly as text."""
    if value.tzinfo is None:
        raise ValueError("a time needs a time zone")
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


class Store:
    """Safe to share between threads."""

    def __init__(self, path: Path):
        # The admin command opens the database while the server has it, hence the busy timeout.
        self._db = sqlite3.connect(path, timeout=30, autocommit=True, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._execute("PRAGMA journal_mode = WAL")
        columns = ", ".join(f'"{name}" {kind}' for name, kind in _COLUMNS.items())
        self._execute(f"CREATE TABLE IF NOT EXISTS builds ({columns})")
        self._execute("CREATE INDEX IF NOT EXISTS builds_state ON builds (state, id)")
        self._execute(
            "CREATE TABLE IF NOT EXISTS keys "
            "(name TEXT PRIMARY KEY, hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL)"
        )

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _execute(self, sql: str, params: tuple = ()) -> int:
        """Run a statement and return how many rows it changed."""
        with self._lock:
            return self._db.execute(sql, params).rowcount

    def _rows(self, sql: str, params: tuple = ()) -> builtins.list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def _views(self, clauses: str, params: tuple = ()) -> builtins.list[BuildView]:
        return [
            BuildView.model_validate(dict(row) | {"command": json.loads(row["command"])})
            for row in self._rows(f"{_SELECT} {clauses}", params)
        ]

    def add(
        self,
        request: BuildRequest,
        *,
        client: str,
        config_version: str,
        commit: str | None,
        tree: str | None,
    ) -> tuple[BuildView, bool]:
        """Queue a build. A repeated request_id returns the first build and False."""
        source = request.source
        values = {
            "request_id": str(request.request_id),
            "request": request.model_dump_json(),
            "project": request.project,
            "command": json.dumps(request.command),
            "state": State.QUEUED,
            "source_kind": source.kind,
            "repo": source.repo if source.kind == "github" else None,
            "commit": commit,
            "tree": tree,
            "dirty": source.dirty if source.kind == "files" else False,
            "config_version": config_version,
            "client": client,
            "created_at": _utc(datetime.now(UTC)),
        }
        columns = ", ".join(f'"{name}"' for name in values)
        marks = ", ".join("?" * len(values))
        with self._lock:
            added = self._execute(
                f"INSERT INTO builds ({columns}) VALUES ({marks}) "
                "ON CONFLICT (request_id) DO NOTHING",
                tuple(values.values()),
            )
            [view] = self._views("WHERE request_id = ?", (values["request_id"],))
        return view, added == 1

    def get(self, build_id: int) -> BuildView | None:
        views = self._views("WHERE id = ?", (build_id,))
        return views[0] if views else None

    def by_request_id(self, request_id: UUID) -> BuildView | None:
        views = self._views("WHERE request_id = ?", (str(request_id),))
        return views[0] if views else None

    def request(self, build_id: int) -> dict:
        """What the client sent to submit the build, as JSON.

        It is not checked again: the limits for new requests may be lower by now.
        """
        rows = self._rows("SELECT request FROM builds WHERE id = ?", (build_id,))
        if not rows:
            raise KeyError(build_id)
        return json.loads(rows[0]["request"])

    def list(
        self, project: str | None = None, state: State | None = None, limit: int = 20
    ) -> builtins.list[BuildView]:
        """Newest first."""
        filters = {"project": project, "state": state}
        wanted = {name: value for name, value in filters.items() if value is not None}
        where = " AND ".join(f"{name} = ?" for name in wanted)
        return self._views(
            f"{'WHERE ' + where if where else ''} ORDER BY id DESC LIMIT ?",
            (*wanted.values(), limit),
        )

    def queued(self) -> builtins.list[BuildView]:
        """In the order received."""
        return self._views("WHERE state = 'queued' ORDER BY id")

    def active(self) -> builtins.list[BuildView]:
        """Preparing or running, in the order received."""
        return self._views("WHERE state IN ('preparing', 'running') ORDER BY id")

    def internal(self, build_id: int) -> InternalRow:
        rows = self._rows(
            "SELECT step_index, step_log_offset, cancel_requested, cpus, memory, timeout, "
            "stop_cause, stopping "
            "FROM builds WHERE id = ?",
            (build_id,),
        )
        if not rows:
            raise KeyError(build_id)
        step_index, step_log_offset, cancel_requested, *rest, stopping = rows[0]
        return InternalRow(
            step_index, step_log_offset, bool(cancel_requested), *rest, bool(stopping)
        )

    def update(self, build_id: int, **fields) -> BuildView:
        """Change columns of a build and return it as it is afterwards.

        A final state is refused, as only finish() may set one. A finished build keeps its
        state: a call that tries to change it applies nothing.
        """
        if unknown := fields.keys() - _UPDATABLE:
            raise ValueError(f"cannot update {', '.join(sorted(unknown))}")
        if "state" in fields and State(fields["state"]) in FINAL:
            raise ValueError("only finish() can put a build in a final state")
        if fields:
            changes = ", ".join(f'"{name}" = ?' for name in fields)
            unless_final = f"AND state NOT IN ({_FINAL_SQL})" if "state" in fields else ""
            values = (_utc(v) if isinstance(v, datetime) else v for v in fields.values())
            self._execute(
                f"UPDATE builds SET {changes} WHERE id = ? {unless_final}", (*values, build_id)
            )
        view = self.get(build_id)
        if view is None:
            raise KeyError(build_id)
        return view

    def finish(
        self,
        build_id: int,
        state: State,
        *,
        exit_code: int | None = None,
        reason: str | None = None,
    ) -> bool:
        """Put a build in a final state. False if it already was in one."""
        if state not in FINAL:
            raise ValueError(f"{state} is not a final state")
        # One conditional statement, so that only one of two callers can win.
        changed = self._execute(
            "UPDATE builds SET state = ?, exit_code = ?, reason = ?, finished_at = ?, "
            f"waiting_reason = NULL WHERE id = ? AND state NOT IN ({_FINAL_SQL})",
            (state, exit_code, reason, _utc(datetime.now(UTC)), build_id),
        )
        return changed == 1

    def find_pass(
        self, project: str, tree: str, command: builtins.list[str], config_version: str
    ) -> BuildView | None:
        """The newest passed build of exactly these files, command and configuration."""
        views = self._views(
            "WHERE state = 'passed' AND project = ? AND tree = ? AND command = ? "
            "AND config_version = ? ORDER BY id DESC LIMIT 1",
            (project, tree, json.dumps(command), config_version),
        )
        return views[0] if views else None

    def tree_of_commit(self, commit: str) -> str | None:
        """The tree of a commit, if a build has fetched it."""
        rows = self._rows(
            'SELECT tree FROM builds WHERE "commit" = ? AND tree IS NOT NULL LIMIT 1', (commit,)
        )
        return rows[0]["tree"] if rows else None

    def delete_older_than(self, when: datetime) -> builtins.list[int]:
        """Delete builds that finished before then, and return their IDs."""
        rows = self._rows(
            f"DELETE FROM builds WHERE state IN ({_FINAL_SQL}) "
            "AND COALESCE(finished_at, created_at) < ? RETURNING id",
            (_utc(when),),
        )
        return sorted(row["id"] for row in rows)

    def create_key(self, name: str) -> str:
        """Return a new key. Only its hash is stored, so it cannot be read back."""
        if not re.fullmatch(NAME_PATTERN, name):
            raise ValueError(
                "a key name is up to 64 letters, digits, '.', '_' and '-', "
                "starting with a letter or digit"
            )
        key = "lm_" + secrets.token_urlsafe(32)
        try:
            self._execute(
                "INSERT INTO keys (name, hash, created_at) VALUES (?, ?, ?)",
                (name, _hash(key), _utc(datetime.now(UTC))),
            )
        except sqlite3.IntegrityError:
            raise ValueError(f"there is already a key named {name}") from None
        return key

    def key_name(self, key: str) -> str | None:
        rows = self._rows("SELECT name FROM keys WHERE hash = ?", (_hash(key),))
        return rows[0]["name"] if rows else None

    def list_keys(self) -> builtins.list[tuple[str, datetime]]:
        """Names and creation times, oldest first."""
        rows = self._rows("SELECT name, created_at FROM keys ORDER BY created_at, rowid")
        return [(row["name"], datetime.fromisoformat(row["created_at"])) for row in rows]

    def revoke_key(self, name: str) -> bool:
        return self._execute("DELETE FROM keys WHERE name = ?", (name,)) == 1

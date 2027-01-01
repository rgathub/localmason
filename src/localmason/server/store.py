"""Builds, kept in the database."""

import builtins
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from localmason.protocol import FINAL, BuildRequest, BuildView, State
from localmason.server.accounts import Accounts
from localmason.server.database import Database, utc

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


class Store:
    """Safe to share between threads."""

    def __init__(self, path: Path):
        self.db = Database(path)
        self.accounts = Accounts(self.db)

    def close(self) -> None:
        self.db.close()

    def _views(self, clauses: str, params: tuple = ()) -> builtins.list[BuildView]:
        return [
            BuildView.model_validate(dict(row) | {"command": json.loads(row["command"])})
            for row in self.db.rows(f"{_SELECT} {clauses}", params)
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
            "created_at": utc(datetime.now(UTC)),
        }
        columns = ", ".join(f'"{name}"' for name in values)
        marks = ", ".join("?" * len(values))
        with self.db.transaction():
            added = self.db.execute(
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
        rows = self.db.rows("SELECT request FROM builds WHERE id = ?", (build_id,))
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
        rows = self.db.rows(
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
            values = (utc(v) if isinstance(v, datetime) else v for v in fields.values())
            self.db.execute(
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
        changed = self.db.execute(
            "UPDATE builds SET state = ?, exit_code = ?, reason = ?, finished_at = ?, "
            f"waiting_reason = NULL WHERE id = ? AND state NOT IN ({_FINAL_SQL})",
            (state, exit_code, reason, utc(datetime.now(UTC)), build_id),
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
        rows = self.db.rows(
            'SELECT tree FROM builds WHERE "commit" = ? AND tree IS NOT NULL LIMIT 1', (commit,)
        )
        return rows[0]["tree"] if rows else None

    def delete_older_than(self, when: datetime) -> builtins.list[int]:
        """Delete builds that finished before then, and return their IDs."""
        rows = self.db.rows(
            f"DELETE FROM builds WHERE state IN ({_FINAL_SQL}) "
            "AND COALESCE(finished_at, created_at) < ? RETURNING id",
            (utc(when),),
        )
        return sorted(row["id"] for row in rows)

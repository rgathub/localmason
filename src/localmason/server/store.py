"""Builds, and whether their queue is paused, kept in the database.

What a client asks for is always asked for a Caller, who sees only some of the builds. The other
methods, which see all, are for the engine.
"""

import builtins
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from localmason.protocol import FINAL, BuildRequest, BuildView, State
from localmason.server.accounts import Accounts, Caller, Role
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
# position counts the queue from 1, the next build to run. It takes two counts, as SQLite would use
# only the rank of the index for (rank, id) <= (...).
_SELECT = """
SELECT *, (SELECT name FROM users WHERE users.id = builds.user_id) AS user,
CASE WHEN state = 'queued' THEN
    (SELECT COUNT(*) FROM builds AS other WHERE other.state = 'queued'
        AND other.rank < builds.rank)
    + (SELECT COUNT(*) FROM builds AS other WHERE other.state = 'queued'
        AND other.rank = builds.rank AND other.id <= builds.id)
END AS position FROM builds
"""


class NotAllowed(Exception):
    """The caller may not send this build, or not any more. The message is for the client."""


class RequestTaken(Exception):
    """The request ID belongs to a build of another user."""


def unknown_project(project: str) -> str:
    """The same text for both, as it is nobody's business which projects there are."""
    return f"there is no project {project!r} on this server, or you may not use it"


def _seen_by(caller: Caller, *, own: bool = False) -> tuple[str, tuple]:
    """The SQL condition, with its parameters, for the builds that a caller may see.

    own leaves out those of other users, which a signed-in admin sees as well. The projects are
    those of now, but the role and the user are those of when the caller was made. So a caller that
    is kept must be renewed with Accounts.again().
    """
    if caller.user_id is None or (caller.sees_all and not own):
        return "TRUE", ()
    if caller.projects is None:
        return "user_id = ?", (caller.user_id,)
    allowed = "SELECT project FROM user_projects WHERE user_projects.user_id = builds.user_id"
    return f"user_id = ? AND project IN ({allowed})", (caller.user_id,)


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


@dataclass(frozen=True)
class Pause:
    user: str  # the name of who paused the queue
    since: datetime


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
        caller: Caller,
        config_version: str,
        commit: str | None,
        tree: str | None,
    ) -> tuple[BuildView, bool]:
        """Queue a build. A repeated request_id returns the first build and False.

        Raises NotAllowed and RequestTaken, as earlier() does.
        """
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
            "client": caller.client,
            "created_at": utc(datetime.now(UTC)),
        }
        with self.db.transaction():
            # Uploads and GitHub take a while, in which the account may have changed.
            caller = self._check_rights(request, caller)
            if first := self._earlier(request, caller):
                return first, False
            values["user_id"] = caller.user_id
            values["key_id"] = None if caller.signed_in else caller.credential[1]
            columns = ", ".join(f'"{name}"' for name in values)
            marks = ", ".join("?" * len(values))
            self.db.execute(
                f"INSERT INTO builds ({columns}) VALUES ({marks})", tuple(values.values())
            )
            return self._earlier(request, caller), True

    def earlier(self, request: BuildRequest, caller: Caller) -> BuildView | None:
        """The build that was made for the same request_id, if there is one.

        Raises NotAllowed if the caller may not send the request now, and RequestTaken if the
        build is another user's. The caller and the build are read at two moments, so a repeated
        request can be refused if the first admin is made in between.
        """
        return self._earlier(request, self._check_rights(request, caller))

    def _check_rights(self, request: BuildRequest, caller: Caller) -> Caller:
        """Return the caller as it is now."""
        now = self.accounts.again(caller)
        if now is None:
            raise NotAllowed("the key or sign-in is no longer valid")
        if not now.may_use(request.project):
            raise NotAllowed(unknown_project(request.project))
        return now

    def _earlier(self, request: BuildRequest, caller: Caller) -> BuildView | None:
        request_id = str(request.request_id)
        rows = self.db.rows("SELECT id, user_id FROM builds WHERE request_id = ?", (request_id,))
        if not rows:
            return None
        if rows[0]["user_id"] != caller.user_id:
            raise RequestTaken
        return self.get(rows[0]["id"])

    def get(self, build_id: int) -> BuildView | None:
        views = self._views("WHERE id = ?", (build_id,))
        return views[0] if views else None

    def visible(self, build_id: int, caller: Caller) -> BuildView | None:
        """A build, unless the caller may not see it."""
        seen, params = _seen_by(caller)
        views = self._views(f"WHERE id = ? AND {seen}", (build_id, *params))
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
        self,
        caller: Caller,
        project: str | None = None,
        state: State | None = None,
        limit: int = 20,
        finished: bool = False,
        user: str | None = None,
    ) -> builtins.list[BuildView]:
        """Those that the caller may see, newest first.

        finished leaves out those that have not ended, and user those of all others.
        """
        filters = {"project": project, "state": state}
        wanted = {name: value for name, value in filters.items() if value is not None}
        seen, params = _seen_by(caller)
        conditions = [seen, *(f"{name} = ?" for name in wanted)]
        params = (*params, *wanted.values())
        if finished:
            conditions.append(f"state IN ({_FINAL_SQL})")
        if user is not None:
            conditions.append("user_id = (SELECT id FROM users WHERE name = ?)")
            params = (*params, user)
        where = " AND ".join(conditions)
        return self._views(f"WHERE {where} ORDER BY id DESC LIMIT ?", (*params, limit))

    def queue(self, caller: Caller) -> tuple[builtins.list[BuildView], builtins.list[BuildView]]:
        """The builds that run and the queued ones, in their order, that the caller may see.

        From one query, so that a build which starts meanwhile is in exactly one of the two.
        """
        seen, params = _seen_by(caller)
        views = self._views(
            f"WHERE {seen} AND state IN ('queued', 'preparing', 'running') ORDER BY rank, id",
            params,
        )
        queued = [view for view in views if view.state is State.QUEUED]
        running = [view for view in views if view.state is not State.QUEUED]
        return sorted(running, key=lambda view: view.id), queued

    def queued(self) -> builtins.list[BuildView]:
        """In the order in which they are to start."""
        return self._views("WHERE state = 'queued' ORDER BY rank, id")

    def move_first(self, build_id: int) -> bool:
        """Put a queued build before all others. False if it is not queued."""
        changed = self.db.execute(
            "UPDATE builds SET rank = (SELECT MIN(rank) FROM builds WHERE state = 'queued') - 1 "
            "WHERE id = ? AND state = 'queued'",
            (build_id,),
        )
        return changed == 1

    def pause(self, user: str) -> None:
        """Pause the queue. One that is paused already keeps its first pause."""
        self.db.execute(
            "INSERT INTO pause (id, user, since) VALUES (1, ?, ?) ON CONFLICT (id) DO NOTHING",
            (user, utc(datetime.now(UTC))),
        )

    def resume(self) -> None:
        self.db.execute("DELETE FROM pause")

    def paused(self) -> Pause | None:
        rows = self.db.rows("SELECT user, since FROM pause")
        return Pause(rows[0]["user"], datetime.fromisoformat(rows[0]["since"])) if rows else None

    def unwelcome(self) -> builtins.list[tuple[BuildView, str]]:
        """Queued builds whose owner may not send them any more, and why, in their order."""
        reasons = {
            row["id"]: (
                f"the account {row['name']} is disabled"
                if row["disabled"]
                else f"{row['name']} may no longer use the project {row['project']}"
            )
            for row in self.db.rows(
                "SELECT builds.id, project, name, disabled "
                "FROM builds JOIN users ON users.id = builds.user_id "
                "WHERE state = 'queued' AND (disabled OR (role != ? AND project NOT IN "
                "(SELECT project FROM user_projects WHERE user_id = users.id)))",
                (Role.ADMIN,),
            )
        }
        if not reasons:
            return []
        return [(view, reasons[view.id]) for view in self.queued() if view.id in reasons]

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
        self,
        caller: Caller,
        project: str,
        tree: str,
        command: builtins.list[str],
        config_version: str,
    ) -> BuildView | None:
        """The caller's newest passed build of exactly these files, command and configuration."""
        own, params = _seen_by(caller, own=True)
        views = self._views(
            f"WHERE {own} AND state = 'passed' AND project = ? AND tree = ? AND command = ? "
            "AND config_version = ? ORDER BY id DESC LIMIT 1",
            (*params, project, tree, json.dumps(command), config_version),
        )
        return views[0] if views else None

    def tree_of_commit(self, caller: Caller, commit: str) -> str | None:
        """The tree of a commit, if a build of the caller has fetched it."""
        own, params = _seen_by(caller, own=True)
        rows = self.db.rows(
            f'SELECT tree FROM builds WHERE {own} AND "commit" = ? AND tree IS NOT NULL LIMIT 1',
            (*params, commit),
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

"""Builds, and whether their queue is paused, kept in the database.

What a client asks for is always asked for a Caller, who sees only some of the builds. The other
methods, which see all, are for the engine.
"""

import builtins
import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from localmason.protocol import FINAL, Artifacts, BuildRequest, BuildView, State
from localmason.server.accounts import PAGE, Accounts, Caller, Role
from localmason.server.database import Database, utc

# What may change while a build goes on. Its request is fixed, and only finish() records the end.
_UPDATABLE = frozenset(
    (
        "state tree started_at step step_index step_log_offset cancel_requested "
        "waiting_reason progress progress_message log_size log_cut cpus memory timeout stop_cause "
        "stopping artifact_name artifact_attempts packages boot_id"
    ).split()
)
COLLECTING = "collecting files"
NOT_KEPT = "the server had trouble with the files, which is described in its own log"
DID_NOT_PASS = "the build did not pass, and only files of a build that passed are kept"
_FINAL_SQL = ", ".join(f"'{state}'" for state in sorted(FINAL))
# position counts the queue from 1, the next build to run. It takes two counts, as SQLite would use
# only the rank of the index for (rank, id) <= (...).
_SELECT = """
SELECT *, json_extract(request, '$.artifacts') AS artifacts_requested,
(SELECT name FROM users WHERE users.id = builds.user_id) AS user,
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


class QueueFull(Exception):
    """Too many builds wait already. The message is for the client, which is to try again."""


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
    # Whether its command passed, which nothing changes any more.
    passed: bool = False
    artifact_name: str | None = None  # of its zip, which may not be whole or not be there
    artifact_attempts: int = 0  # to make it, each counted before it began
    packages: bool | None = None  # whether it uses the package cache, once that is decided
    # Of the run of the machine in which its last step started. None for a build from before this
    # was stored, and where the machine has no such ID.
    boot_id: str | None = None


@dataclass(frozen=True)
class Zip:
    """The files of a build in the artifacts folder."""

    build_id: int
    user_id: int | None
    name: str | None  # None once it is deleted
    size: int | None  # None if it is not whole
    expires_at: datetime | None
    reason: str | None  # why it is deleted, or is about to be


@dataclass(frozen=True)
class Pause:
    user: str  # the name of who paused the queue
    since: datetime


def _view(row: sqlite3.Row) -> BuildView:
    fields = dict(row)
    # Not by the name alone, as an older server let a key have that one. A build of such a key that
    # was revoked before there were accounts has no key_id and shows as from the page: accepted.
    fields["from_page"] = row["client"] == PAGE and row["key_id"] is None
    state, reason = row["state"], row["artifacts_reason"]
    fields["command"] = json.loads(row["command"])
    fields["artifacts_requested"] = json.loads(row["artifacts_requested"] or "[]")
    fields["artifacts"] = fields["artifacts_reason"] = None
    if fields["artifacts_requested"]:
        if row["artifact_size"] is not None and row["artifact_name"] and not reason:
            names = Artifacts.model_fields
            fields["artifacts"] = {name: row[f"artifact_{name}"] for name in names}
        elif state in FINAL:
            passed = state == State.PASSED
            fields["artifacts_reason"] = (reason or NOT_KEPT) if passed else DID_NOT_PASS
        elif row["passed"]:
            fields["progress_message"] = COLLECTING
    return BuildView.model_validate(fields)


class Store:
    """Safe to share between threads."""

    def __init__(self, path: Path):
        self.db = Database(path)
        self.accounts = Accounts(self.db)

    def close(self) -> None:
        self.db.close()

    def _views(self, clauses: str, params: tuple = ()) -> builtins.list[BuildView]:
        return [_view(row) for row in self.db.rows(f"{_SELECT} {clauses}", params)]

    def add(
        self,
        request: BuildRequest,
        *,
        caller: Caller,
        config_version: str,
        commit: str | None,
        tree: str | None,
        max_queued: int,
        max_queued_each: int,
    ) -> tuple[BuildView, bool]:
        """Queue a build. A repeated request_id returns the first build and False.

        Raises NotAllowed and RequestTaken, as earlier() does, and QueueFull if that many wait,
        in all or of the caller's user.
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
            self._check_room(caller, max_queued, max_queued_each)
            values["user_id"] = caller.user_id
            values["key_id"] = None if caller.signed_in else caller.credential[1]
            columns = ", ".join(f'"{name}"' for name in values)
            marks = ", ".join("?" * len(values))
            self.db.execute(
                f"INSERT INTO builds ({columns}) VALUES ({marks})", tuple(values.values())
            )
            return self._earlier(request, caller), True

    def _check_room(self, caller: Caller, most: int, most_each: int) -> None:
        """In the transaction that adds the build, so that requests at once cannot all get in."""
        [[waiting, own]] = self.db.rows(
            "SELECT COUNT(*), COUNT(*) FILTER (WHERE user_id = ?) FROM builds "
            "WHERE state = 'queued'",
            (caller.user_id,),  # keys without a user are nobody's, and not one user's
        )
        if waiting >= most:
            builds = "build is" if waiting == 1 else "builds are"
            raise QueueFull(f"the queue is full: {waiting} {builds} waiting")
        if own >= most_each:
            builds = "build" if own == 1 else "builds"
            raise QueueFull(
                f"you have {own} {builds} waiting already, which is the most for one user"
            )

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

    def ask_cleanup(self, target: str) -> bool:
        """Note what is to be cleared, until forget_cleanup(). False if that was asked already."""
        changed = self.db.execute(
            "INSERT INTO cleanups (target, asked_at) VALUES (?, ?) ON CONFLICT DO NOTHING",
            (target, utc(datetime.now(UTC))),
        )
        return changed == 1

    def cleanups(self) -> set[str]:
        return {row["target"] for row in self.db.rows("SELECT target FROM cleanups")}

    def forget_cleanup(self, target: str) -> None:
        self.db.execute("DELETE FROM cleanups WHERE target = ?", (target,))

    def note_cache_use(self, project: str, when: datetime) -> None:
        self.db.execute(
            "INSERT INTO cache_uses (project, last_used) VALUES (?, ?) "
            "ON CONFLICT DO UPDATE SET last_used = excluded.last_used",
            (project, utc(when)),
        )

    def adopt_caches(self, projects: Iterable[str], when: datetime) -> None:
        """Count caches of which no use is known, as from before an upgrade, as used then."""
        with self.db.transaction():
            for project in projects:
                self.db.execute(
                    "INSERT INTO cache_uses (project, last_used) VALUES (?, ?) "
                    "ON CONFLICT DO NOTHING",
                    (project, utc(when)),
                )

    def cache_uses(self) -> dict[str, datetime]:
        """When each project's cache was last used."""
        rows = self.db.rows("SELECT project, last_used FROM cache_uses")
        return {row["project"]: datetime.fromisoformat(row["last_used"]) for row in rows}

    def forget_cache_use(self, project: str) -> None:
        self.db.execute("DELETE FROM cache_uses WHERE project = ?", (project,))

    def note_loaded_images(self, images: Iterable[str]) -> None:
        """Store which images the configuration of a server that starts names, for
        localmason-admin: it reads the file, which may have changed since."""
        self.db.execute(
            "INSERT INTO loaded (id, images) VALUES (1, ?) "
            "ON CONFLICT (id) DO UPDATE SET images = excluded.images",
            (json.dumps(sorted(set(images))),),
        )

    def loaded_images(self) -> set[str] | None:
        """None if no server has told."""
        rows = self.db.rows("SELECT images FROM loaded")
        return set(json.loads(rows[0]["images"])) if rows else None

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
            "stop_cause, stopping, passed, artifact_name, artifact_attempts, packages, boot_id "
            "FROM builds WHERE id = ?",
            (build_id,),
        )
        if not rows:
            raise KeyError(build_id)
        values = dict(rows[0])
        for name in ("cancel_requested", "stopping", "passed"):
            values[name] = bool(values[name])
        if values["packages"] is not None:
            values["packages"] = bool(values["packages"])
        return InternalRow(**values)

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
        files: Artifacts | None = None,
        files_reason: str | None = None,
    ) -> bool:
        """Put a build in a final state. False if it already was in one.

        One whose pass is stored ends as passed, whatever is asked for.
        """
        if state not in FINAL:
            raise ValueError(f"{state} is not a final state")
        # One conditional statement, so that only one of two callers can win.
        changed = self.db.execute(
            "UPDATE builds SET state = iif(passed, 'passed', ?), exit_code = iif(passed, 0, ?), "
            "reason = iif(passed, NULL, ?), finished_at = ?, waiting_reason = NULL, "
            "artifact_size = ?, artifact_files = ?, artifact_skipped = ?, artifact_sha256 = ?, "
            "artifact_expires_at = ?, artifacts_reason = ? "
            f"WHERE id = ? AND state NOT IN ({_FINAL_SQL})",
            (
                *(state, exit_code, reason, utc(datetime.now(UTC))),
                *((files.size, files.files, files.skipped, files.sha256) if files else [None] * 4),
                *(utc(files.expires_at) if files else None, files_reason),
                build_id,
            ),
        )
        return changed == 1

    def keep_pass(self, build_id: int) -> bool:
        """Store that the command of a build that runs has passed. False if it does not run.

        The build goes on until finish(), which can then only end it as passed.
        """
        changed = self.db.execute(
            "UPDATE builds SET passed = 1, exit_code = 0, stop_cause = NULL, stopping = 0 "
            "WHERE id = ? AND state = 'running'",
            (build_id,),
        )
        return changed == 1

    def _zips(self, condition: str, params: tuple = ()) -> builtins.list[Zip]:
        """In the order in which their builds ended."""
        return [
            Zip(
                build_id=row["id"],
                user_id=row["user_id"],
                name=row["artifact_name"],
                size=row["artifact_size"],
                expires_at=(at := row["artifact_expires_at"]) and datetime.fromisoformat(at),
                reason=row["artifacts_reason"],
            )
            for row in self.db.rows(
                "SELECT id, user_id, artifact_name, artifact_size, artifact_expires_at, "
                f"artifacts_reason FROM builds WHERE {condition} ORDER BY finished_at, id",
                params,
            )
        ]

    def zip_of(self, build_id: int) -> Zip | None:
        """The zip that a build has or had."""
        zips = self._zips("id = ? AND artifact_size IS NOT NULL", (build_id,))
        return zips[0] if zips else None

    def zips(self) -> builtins.list[Zip]:
        """All that take room, also those that are about to be deleted."""
        return self._zips("artifact_name IS NOT NULL AND artifact_size IS NOT NULL")

    def zips_to_delete(self, now: datetime, before: datetime) -> builtins.list[Zip]:
        """Those that have expired, were given up or are not whole, and those of builds that
        finished before then, whose records are to be deleted."""
        return self._zips(
            f"artifact_name IS NOT NULL AND state IN ({_FINAL_SQL}) AND (artifact_size IS NULL "
            "OR artifacts_reason IS NOT NULL OR artifact_expires_at <= ? OR finished_at < ?)",
            (utc(now), utc(before)),
        )

    def give_up_zip(self, build_id: int, reason: str) -> None:
        """Say why a zip is deleted, before that is done. The first reason stays."""
        self.db.execute(
            "UPDATE builds SET artifacts_reason = ? WHERE id = ? AND artifact_size IS NOT NULL "
            "AND artifacts_reason IS NULL",
            (reason, build_id),
        )

    def forget_zip(self, build_id: int) -> None:
        """Note that the zip of a build is deleted, after which its record may go as well."""
        self.db.execute("UPDATE builds SET artifact_name = NULL WHERE id = ?", (build_id,))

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
        """Delete builds that finished before then, and return their IDs.

        Not those that may still have a zip, as nothing else knows its name.
        """
        rows = self.db.rows(
            f"DELETE FROM builds WHERE state IN ({_FINAL_SQL}) "
            "AND COALESCE(finished_at, created_at) < ? AND artifact_name IS NULL RETURNING id",
            (utc(when),),
        )
        return sorted(row["id"] for row in rows)

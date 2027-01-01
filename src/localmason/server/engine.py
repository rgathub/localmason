"""The queue and the builds: scheduling, running, cancelling, recovery and cleaning up.

One lock guards what builds are going on, and every change of a build's state is made under it.
Nothing that can take long, such as a call to Docker, is done while holding it. Each build has
two threads: a worker, which runs it and is the only one to end it, and a guard, which watches
its time and disk use and stops its containers. A cancel, timeout or disk limit only leaves its
result in _Run.cause, where it wins over whatever the worker finds. It is stored before anything
is stopped, because the exit code of a stopped step says nothing about why it was stopped.

One more thread looks after the package caches, so that nothing else waits for that. While it
has not measured a cache since a build used it, or has to clear it, the project's next build
stays in the queue.
"""

import asyncio
import logging
import os
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from localmason.protocol import FINAL, BuildRequest, BuildView, State
from localmason.server.accounts import Caller
from localmason.server.config import Config, Project
from localmason.server.github import GitHub
from localmason.server.logs import LogFile
from localmason.server.runner import BuildNetwork, Runner, RunnerError, StepResult
from localmason.server.store import NotAllowed, RequestTaken, Store, unknown_project
from localmason.server.workspace import (
    Folders,
    delete,
    give_to_build_user,
    over_limit,
    path_hider,
)
from localmason.source import Entry, SourceError, read_zip, unpack

PAUSED = "the queue is paused"
LOW_DISK = "low disk space on the server"
NO_DOCKER = "waiting for Docker to answer"
UNKNOWN_DISK = "the server cannot read its free disk space"
MEASURING = "waiting until the project's package cache is measured"
CLEARING = "waiting until the project's package cache is cleared, as it is over its limit"
STUCK = "the server cannot clear the project's package cache, which is over its limit"
INTERRUPTED = "interrupted by a server restart"
INTERNAL_ERROR = "the build server had an internal error, which is described in its own log"
# How a container exits when it is stopped or killed, and what Docker gives one that it finds
# dead when it starts, as after a power cut.
KILLED = frozenset((137, 143, 255))

logger = logging.getLogger(__name__)


class RequestError(ValueError):
    """A build that cannot be accepted. The message is for the client."""


class ConflictError(Exception):
    """The request does not fit what is already there. The message is for the client."""


@dataclass(frozen=True)
class Timing:
    """Seconds. Tests use shorter ones."""

    poll: float = 1  # between looks at the queue, which free disk space may have opened
    tick: float = 1  # between looks at a build's time, and between updates of its record
    disk: float = 5  # between measurements of a build's folders
    cache: float = 30  # and of a project's cache, which can be large
    retry: float = 5  # before trying again what Docker or the disk refused
    sweep: float = 600  # between deletions of leftovers and old builds
    settle: float = 5  # for a shutdown of the whole machine to reach this server, too
    close: float = 3  # for threads to end when the server stops


@dataclass(frozen=True)
class Usage:
    """What the builds that run have reserved, and all there is for builds. Sizes are in bytes."""

    cpus: float
    all_cpus: float
    memory: int
    all_memory: int
    free_disk: int | None  # None if it cannot be read


@dataclass(frozen=True)
class _Outcome:
    state: State
    exit_code: int | None = None
    reason: str | None = None


CANCELLED = _Outcome(State.CANCELLED)
TIMED_OUT = _Outcome(State.TIMED_OUT)
OVER_DISK_LIMIT = _Outcome(State.FAILED, reason="disk limit")
# As they are stored. A cancel is stored as the request that it is.
STORED_CAUSES = {"timeout": TIMED_OUT, "disk limit": OVER_DISK_LIMIT}


class _Unusable(Exception):
    """The build cannot go on, for a reason that is fit for the client."""


class _Stopped(Exception):
    """The build has a cause to end."""


class _Closed(Exception):
    """The engine is closing. The build is left for the next one to recover."""


@dataclass(eq=False)
class _Run:
    """A build that holds a share of the CPUs and memory, until its containers are gone."""

    id: int
    project: str
    cpus: float
    memory: int
    log: LogFile
    upload: Path | None = None
    deadline: datetime | None = None
    # Once a step has ended, which is judged by when it did, and until the next one starts. Also
    # while it is not known whether a step from before a restart has ended.
    clock_stopped: bool = False
    step: int = 0  # the last one started
    cause: _Outcome | None = None  # why it is to stop: the first one counts
    cause_stored: bool = False
    stopping: bool = False  # a step was about to be stopped, so the cause is there to stay
    cancelled: bool = False  # a cancel was accepted, though it may not be the cause
    done: bool = False  # the worker has a result, so only a cancel can still change it
    ended: bool = False  # its final state is stored
    progress: tuple[int, str] | None = None
    stored: dict = field(default_factory=dict)  # what the store was last told of the log
    wake: threading.Event = field(default_factory=threading.Event)  # for its guard


@dataclass(eq=False)
class _CacheHold:
    """Why the next build of a project has to wait for its package cache."""

    reason: str = MEASURING
    over: bool = False  # its limit, so it has to be cleared


def read_boot_time(stat: Path = Path("/proc/stat")) -> datetime | None:
    """When this machine started, which a container is told of as well. None if unknown."""
    try:
        for line in stat.read_text().splitlines():
            if line.startswith("btime "):
                return datetime.fromtimestamp(int(line.split()[1]), UTC)
    except (OSError, ValueError):
        pass
    return None


class Engine:
    def __init__(
        self,
        config: Config,
        store: Store,
        runner: Runner,
        github: GitHub,
        free_disk: Callable[[], int],
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        boot_time: Callable[[], datetime | None] = read_boot_time,
        timing: Timing = Timing(),  # noqa: B008 - it is immutable
    ):
        self._config = config
        self._store = store
        self._runner = runner
        self._github = github
        self._free_disk = free_disk
        self._now = now
        self._boot_time = boot_time
        self._timing = timing
        self._folders = Folders(config.data_dir)
        self._hide_paths = path_hider(str(config.data_dir), config.host_data_dir)

        # As of the last sweep that could read it. None until there was one.
        self.build_network: BuildNetwork | None = None

        self._lock = threading.RLock()
        self._runs: dict[int, _Run] = {}
        self._cache_holds: dict[str, _CacheHold] = {}  # by project
        self._told: dict[str, str] = {}  # trouble that is in the log and goes on
        self._containers_known = False  # until then, unknown ones may be using the share
        self._closed = threading.Event()
        self._wake = threading.Event()  # for the scheduler
        self._cache_wake = threading.Event()  # for the thread that looks after the caches
        self._threads: list[threading.Thread] = []

    # For the API

    async def start(self) -> None:
        """Take over the builds of the last server, and start running the queue."""
        await asyncio.to_thread(self._recover)

    async def close(self) -> None:
        """Leave the builds as they are, with their containers running, for the next start()."""
        await asyncio.to_thread(self._shut_down)

    def submit(
        self, request: BuildRequest, caller: Caller, upload: Path | None
    ) -> tuple[BuildView, bool]:
        """Queue a build. Returns it, and whether it is new.

        A repeated request returns the build it made the first time.

        This may wait for GitHub. The upload, which must be on the data disk, belongs to the
        engine from here on, also if this raises RequestError or ConflictError.
        """
        kept = False
        try:
            if earlier := self._earlier(request, caller):
                return earlier, False
            project = self._check_request(request, upload)
            commit = tree = None
            if request.source.kind == "github":
                try:
                    commit = self._github.resolve(request.source.repo, request.source.ref)
                except SourceError as error:
                    raise RequestError(str(error)) from error
            else:
                tree = request.source.tree
            with self._lock:
                # The same request may have come in twice at once.
                if earlier := self._earlier(request, caller):
                    return earlier, False
                if upload:
                    stored = self._folders.upload(request.request_id)
                    os.replace(upload, stored)
                    upload = stored
                view, is_new = self._store.add(
                    request, caller=caller, config_version=project.version, commit=commit, tree=tree
                )
                kept = True
        except NotAllowed as error:
            raise RequestError(str(error)) from error
        except RequestTaken as error:
            raise _conflict(request) from error
        finally:
            if upload and not kept:
                delete(upload)
        self._wake.set()
        return view, is_new

    def _earlier(self, request: BuildRequest, caller: Caller) -> BuildView | None:
        view = self._store.earlier(request, caller)
        if view and self._store.request(view.id) != request.model_dump(mode="json"):
            raise _conflict(request)
        return view

    def _check_request(self, request: BuildRequest, upload: Path | None) -> Project:
        project = self._config.projects.get(request.project)
        if project is None:
            raise RequestError(unknown_project(request.project))
        if not request.command or not request.command[0]:
            raise RequestError("the command is empty")
        if request.source.kind == "files":
            if upload is None:
                raise RequestError("a build of files needs their zip")
            return project
        if upload is not None:
            raise RequestError("a build from GitHub takes no zip")
        repo = request.source.repo
        if project.github is None or repo.lower() != project.github.lower():
            raise RequestError(f"{repo!r} is not the GitHub repository of project {project.name}")
        return project

    def cancel(self, build_id: int, caller: Caller) -> BuildView:
        """Cancel a build. One that runs is cancelled once its containers have stopped.

        Raises KeyError for a build that is unknown, or that the caller may not see, and
        ConflictError for one that has finished.
        """
        with self._lock:
            view = self._store.visible(build_id, caller)
            if view is None:
                raise KeyError(build_id)
            if view.state in FINAL:
                raise ConflictError(f"build {build_id} has already finished: {view.state}")
            if view.state is State.QUEUED:
                self._end_queued(view, CANCELLED)
                self._wake.set()
                return self._store.get(build_id)
            view = self._store.update(build_id, cancel_requested=True)
            if run := self._runs.get(build_id):
                run.cancelled = True
                self._stop(run, CANCELLED)
            return view

    def move_first(self, build_id: int, check: Callable[[], object]) -> BuildView:
        """Put a queued build before all others that wait.

        Raises KeyError for an unknown build, and ConflictError for one that is not queued. As for
        pause() and resume(), check is called in the transaction of the change, and raises if the
        caller may not make it any more.
        """
        with self._lock, self._store.db.transaction():
            check()
            moved = self._store.move_first(build_id)
            view = self._store.get(build_id)
            if view is None:
                raise KeyError(build_id)
            if not moved:
                raise ConflictError(f"build {build_id} is not queued any more: {view.state}")
        self._wake.set()
        return view

    def pause(self, user: str, check: Callable[[], object]) -> bool:
        """Start no more builds until resume(), also after a restart. Those that run go on.

        Returns False if the queue was paused already.
        """
        with self._lock, self._store.db.transaction():
            check()
            changed = self._store.paused() is None
            self._store.pause(user)
        self._wake.set()
        return changed

    def resume(self, check: Callable[[], object]) -> bool:
        """Returns False if the queue was not paused."""
        with self._lock, self._store.db.transaction():
            check()
            changed = self._store.paused() is not None
            self._store.resume()
        self._wake.set()
        return changed

    def usage(self) -> Usage:
        try:
            free_disk = self._free_disk()
        except Exception:  # which the scheduler logs
            free_disk = None
        with self._lock:
            runs = list(self._runs.values())
        return Usage(
            cpus=sum(run.cpus for run in runs),
            all_cpus=self._config.build_cpus,
            memory=sum(run.memory for run in runs),
            all_memory=self._config.build_memory,
            free_disk=free_disk,
        )

    def look_again(self) -> None:
        """Look at the queue now, as after an account was changed."""
        self._wake.set()

    def log(self, build_id: int) -> LogFile:
        """The log of a build, for reading."""
        with self._lock:
            run = self._runs.get(build_id)
        return run.log if run else self._open_log(build_id)

    def _open_log(self, build_id: int) -> LogFile:
        return LogFile(self._folders.log(build_id), self._config.log_cap)

    @property
    def closing(self) -> bool:
        """Whether close() was called, after which nothing more is recorded."""
        return self._closed.is_set()

    def low_disk(self) -> bool:
        """Whether builds wait for free disk space. Raises OSError if that cannot be read."""
        return self._free_disk() < self._config.min_free_disk

    def docker_works(self) -> bool:
        """This may take as long as Docker does."""
        return self._runner.healthy()

    # Threads

    def _spawn(self, name: str, target: Callable[..., None], *args) -> None:
        # Daemons, as a call to Docker can hang for minutes and must not keep the server alive.
        thread = threading.Thread(target=target, args=args, name=name, daemon=True)
        with self._lock:
            self._threads = [other for other in self._threads if other.is_alive()]
            thread.start()
            self._threads.append(thread)

    def _tell(self, about: str, error: Exception, trace: bool = False) -> None:
        """Log trouble that will be met again and again, but only once until it changes."""
        said = f"{type(error).__name__}: {error}"
        if self._told.get(about) != said and not self._closed.is_set():
            self._told[about] = said
            logger.warning("%s: %s", about, said, exc_info=error if trace else None)

    def _recover(self) -> None:
        with self._lock:
            self._cache_holds = {
                folder.name: _CacheHold() for folder in self._folders.caches.iterdir()
            }
            needed = set()
            for view in self._store.queued():
                needed.add(self._upload_of(view.id))
            for view in self._store.active():
                row = self._store.internal(view.id)
                run = self._hold(view.id, view.project, row.cpus, row.memory)
                run.deadline = view.started_at + timedelta(seconds=row.timeout)
                run.clock_stopped = row.step_index > 0
                run.step = row.step_index
                run.cancelled = row.cancel_requested
                run.cause = STORED_CAUSES.get(row.stop_cause)
                if run.cause is None and run.cancelled:
                    run.cause = CANCELLED
                run.cause_stored = run.cause is not None
                run.stopping = row.stopping
                needed.add(run.upload)
                self._spawn(f"build {run.id}", self._work, run, row.step_index, row.step_log_offset)
            # Only now, as later the API may be receiving files here.
            for path in self._folders.uploads.iterdir():
                if path not in needed:
                    delete(path)
        self._spawn("scheduler", self._schedule)
        self._spawn("caches", self._look_after_caches)
        self._spawn("sweeper", self._sweep_regularly)

    def _shut_down(self) -> None:
        with self._lock:  # so that nothing is written once this is set
            self._closed.set()
            for run in self._runs.values():
                run.wake.set()
                try:
                    run.log.close()
                except Exception as error:  # as on a full disk
                    logger.warning("build %s: could not close its log: %s", run.id, error)
            threads = list(self._threads)
        self._wake.set()
        self._cache_wake.set()
        deadline = time.monotonic() + self._timing.close
        for thread in threads:
            thread.join(max(0, deadline - time.monotonic()))

    def _check_open(self) -> None:
        if self._closed.is_set():
            raise _Closed

    # The queue

    def _schedule(self) -> None:
        while not self._closed.is_set():
            self._wake.clear()
            try:
                self._start_ready()
                self._told.pop("the queue", None)
            except Exception as error:
                self._tell("the queue", error, trace=True)
            self._wake.wait(self._timing.poll)

    def _start_ready(self) -> None:
        """Start builds in the order of the queue, up to the first that has to wait."""
        no_disk = None
        try:
            if self.low_disk():
                no_disk = LOW_DISK
            self._told.pop("free disk space", None)
        except Exception as error:
            self._tell("free disk space", error)
            no_disk = UNKNOWN_DISK
        with self._lock:
            if self._closed.is_set():
                return
            # An admin may have changed an account, also from another process.
            for view, reason in self._store.unwelcome():
                self._end_queued(view, _Outcome(State.CANCELLED, reason=reason))
            held = PAUSED if self._store.paused() else no_disk  # what all of them wait for
            waiting = 0
            for view in self._store.queued():
                try:
                    project = self._project(view)
                except _Unusable as error:
                    self._end_queued(view, _Outcome(State.ERROR, reason=str(error)))
                    continue
                hold = self._cache_holds.get(project.name)
                if not (waiting or held or hold) and self._fits(view.id, project):
                    self._launch(view, project)
                    continue
                waiting += 1
                reason = held or _waiting_for(waiting)
                if not (held or self._containers_known):
                    reason = NO_DOCKER
                elif hold and waiting == 1 and not held:
                    reason = hold.reason
                if view.waiting_reason != reason:
                    self._store.update(view.id, waiting_reason=reason)

    def _project(self, view: BuildView) -> Project:
        """The project of a build, with the settings that the build was submitted for."""
        project = self._config.projects.get(view.project)
        if project is None:
            raise _Unusable(
                f"project {view.project} is no longer set up on this server: "
                "submit the build again once it is"
            )
        if project.version != view.config_version:
            raise _Unusable(
                f"the settings of project {view.project} have changed since this build was "
                "submitted: submit the build again"
            )
        return project

    def _fits(self, build_id: int, project: Project) -> bool:
        runs = self._runs.values()
        return (
            self._containers_known
            and build_id not in self._runs  # whose old containers are being removed
            and len(runs) < self._config.max_running
            # A little more, as 0.1 + 0.2 is more than 0.3.
            and sum(run.cpus for run in runs) + project.cpus <= self._config.build_cpus + 1e-9
            and sum(run.memory for run in runs) + project.memory <= self._config.build_memory
        )

    def _end_queued(self, view: BuildView, outcome: _Outcome) -> None:
        self._store.finish(view.id, outcome.state, reason=outcome.reason)
        delete(self._upload_of(view.id))

    def _upload_of(self, build_id: int) -> Path:
        return self._folders.upload(UUID(self._store.request(build_id)["request_id"]))

    def _hold(
        self, build_id: int, project: str, cpus: float | None = None, memory: int | None = None
    ) -> _Run:
        """Reserve a share for a build: all there is, if it is not known what it may use."""
        known = self._store.get(build_id) is not None
        run = self._runs[build_id] = _Run(
            id=build_id,
            project=project,
            cpus=self._config.build_cpus if cpus is None else cpus,
            memory=self._config.build_memory if memory is None else memory,
            log=self._open_log(build_id),
            upload=self._upload_of(build_id) if known else None,
        )
        return run

    def _launch(self, view: BuildView, project: Project) -> None:
        run = self._hold(view.id, project.name, project.cpus, project.memory)
        started_at = self._now()
        run.deadline = started_at + timedelta(seconds=project.timeout)
        try:
            self._store.update(
                view.id,
                state=State.PREPARING,
                started_at=started_at,
                waiting_reason=None,
                cpus=project.cpus,
                memory=project.memory,
                timeout=project.timeout,
            )
            logger.info("build %s of %s starts", view.id, view.user or view.client)
            self._spawn(f"build {run.id}", self._work, run, 0, 0)
        except Exception:
            del self._runs[view.id]
            self._end_queued(view, _Outcome(State.ERROR, reason=INTERNAL_ERROR))
            raise

    # One build: its worker

    def _work(self, run: _Run, step: int, offset: int) -> None:
        """Run a build to its end and clean up. A step above 0 was started by an earlier server."""
        try:
            self._finish(run, self._result(run, step, offset))
        except _Closed:
            pass
        except Exception:
            logger.exception("build %s: could not clean up", run.id)

    def _result(self, run: _Run, step: int, offset: int) -> _Outcome:
        try:
            self._spawn(f"guard {run.id}", self._guard, run)
            return self._run(run, step, offset)
        except _Closed:
            raise
        except _Stopped:
            return run.cause
        except _Unusable as error:
            reason = str(error)
        except SourceError as error:
            reason = self._hide_paths(str(error), False)
        except RunnerError as error:
            run.clock_stopped = True
            self._settle()
            logger.warning("build %s: %s", run.id, error)
            # Only what Docker itself said has a cause.
            reason = self._hide_paths(str(error), error.__cause__ is not None)
        except Exception:
            self._check_open()  # the store may be closed by now, which is no error
            logger.exception("build %s: unexpected error", run.id)
            reason = INTERNAL_ERROR
        return _Outcome(State.ERROR, reason=reason)

    def _run(self, run: _Run, step: int, offset: int) -> _Outcome:
        view = self._store.get(run.id)
        result, is_command = None, False
        if step:
            is_command = view.state is State.RUNNING
            result = self._resume(run, step, offset)
        else:
            self._fetch(run, view, self._project(view))
        while True:
            if result and result.exit_code != 0:
                reason = "out of memory" if result.oom else None
                return _Outcome(State.FAILED, result.exit_code, reason)
            if result and is_command:
                return _Outcome(State.PASSED, result.exit_code)
            step += 1
            project = self._project(view)
            is_command = step > len(project.setup)
            command = view.command if is_command else project.setup[step - 1]
            result = self._step(run, step, project, command, is_command)

    def _fetch(self, run: _Run, view: BuildView, project: Project) -> None:
        """Put the source into a new workspace. After a restart this begins anew."""
        self._check(run)
        if not self._folders.clear(run.id):
            raise OSError(f"the old folders of build {run.id} are in the way")
        with self._lock:
            self._check_open()
            run.log.rewind(0)
        src = self._folders.create(run.id, project.name)
        scratch = self._folders.fetch(run.id)
        if view.source_kind == "github":
            entries = self._github.entries(
                view.repo, view.commit, scratch, lambda: self._interrupted(run)
            )
        elif run.upload.exists():
            entries = read_zip(run.upload, self._config.unpacked_limit)
        else:
            raise _Unusable("the uploaded files are gone from the server: submit the build again")
        with closing(entries):
            tree = unpack(self._until_stopped(run, entries), src)
        if view.source_kind == "github":
            self._update(run, tree=tree)
        elif tree != view.tree:
            raise _Unusable(
                f"the uploaded files do not match the submitted fingerprint: they are {tree}"
            )
        delete(scratch)
        give_to_build_user(self._folders.workspace(run.id))

    def _until_stopped(self, run: _Run, entries: Iterator[Entry]) -> Iterator[Entry]:
        for entry in entries:
            self._check(run)
            yield entry
            del entry  # not to hold one file while the next is produced

    def _step(
        self, run: _Run, step: int, project: Project, command: Sequence[str], is_command: bool
    ) -> StepResult:
        with self._lock:
            run.clock_stopped = False
            run.step = step
            self._check(run)
            # Stored first, so that a server started after a crash knows what may be running.
            self._update(
                run,
                state=State.RUNNING if is_command else State.PREPARING,
                step="command" if is_command else f"setup {step}",
                step_index=step,
                step_log_offset=run.log.size,
            )
        self._runner.start(run.id, step, project, command)
        # A stop during the start may have been too early to see the container.
        if self._interrupted(run):
            self._halt(run)
        self._remove_steps_before(run, step)
        result = self._follow(run, step)
        self._settle_if_killed(run, result)
        return result

    def _remove_steps_before(self, run: _Run, step: int) -> None:
        """Else the containers of a build's steps would all be listed until it ends.

        Not before this step is stored: until then a server that starts again needs the result of
        the one before, which only its container has. Docker may take long, and the output of this
        step should not wait for that.
        """

        def remove():
            try:
                self._runner.remove_before(run.id, step)
            except Exception as error:  # they go at the next step, or at the end
                logger.warning("build %s: %s", run.id, error)

        if step > 1:
            self._spawn(f"build {run.id}, steps before {step}", remove)

    def _follow(self, run: _Run, step: int) -> StepResult:
        """Copy the output of a step to the log until it ends, and return its result."""
        with closing(self._runner.output(run.id, step)) as output:
            for data in output:
                self._write(run, data)
        self._write(run, None)
        result = self._runner.wait(run.id, step)
        self._judge_time(run, result)
        return result

    def _judge_time(self, run: _Run, result: StepResult) -> None:
        """Hold a step to the time limit by when it ended, and not by when that was noticed.

        A timeout is taken back only if the step is known to have ended in time by itself. The
        clock may have been set back while it was being stopped.
        """
        with self._lock:
            self._check_open()
            run.clock_stopped = True
            if (result.finished_at or self._now()) >= run.deadline:
                self._stop(run, TIMED_OUT)
            elif run.cause is TIMED_OUT and result.finished_at and not run.stopping:
                run.cause = CANCELLED if run.cancelled else None
                run.cause_stored = run.cancelled
                try:
                    self._store.update(run.id, stop_cause=None)
                except Exception as error:
                    logger.warning("build %s: could not take back its timeout: %s", run.id, error)

    def _settle_if_killed(self, run: _Run, result: StepResult) -> None:
        if result.exit_code in KILLED and not result.oom and not run.cause:
            self._settle()

    def _settle(self) -> None:
        """Wait a little, as a machine that shuts down ends the builds and this server together.

        If that is why a step ended, the next server finds it and says so.
        """
        self._closed.wait(self._timing.settle)
        self._check_open()

    def _write(self, run: _Run, data: bytes | None) -> None:
        """Add output to the log. None is the end of a step's."""
        with self._lock:
            self._check_open()
            self._note_progress(run, run.log.end() if data is None else run.log.write(data))

    @staticmethod
    def _note_progress(run: _Run, found: list[tuple[int, str]]) -> None:
        if found:
            run.progress = found[-1]

    def _resume(self, run: _Run, step: int, offset: int) -> StepResult:
        """Follow a step that was started before the server was, from its beginning."""
        found = self._find(run, step)
        if found is None:
            raise _Unusable("the build's container was gone after a server restart")
        self._remove_steps_before(run, step)
        run.clock_stopped = ended = found == "exited"
        with self._lock:
            self._check_open()
            run.log.replay(offset)
        result = self._follow(run, step)
        if not ended:
            self._settle_if_killed(run, result)
            return result
        # Nobody watched the disk while no server was there.
        if not run.cause and self._workspace_is_over(run):
            self._stop(run, OVER_DISK_LIMIT)
        if not run.cause and not (result.oom and result.exit_code != 0):
            # A command that handles the stop signal may exit with 0 when the machine shuts down.
            boot = self._boot_time()
            shut_down = boot and result.finished_at and result.finished_at < boot
            if shut_down or result.exit_code in KILLED:
                raise _Unusable(INTERRUPTED)
        return result

    def _find(self, run: _Run, step: int) -> str | None:
        while True:
            self._check(run)
            try:
                return self._runner.find(run.id, step)
            except RunnerError as error:
                logger.warning("build %s: waiting for Docker: %s", run.id, error)
            self._closed.wait(self._timing.retry)

    def _update(self, run: _Run, **fields) -> None:
        with self._lock:
            self._check_open()
            if self._store.update(run.id, **fields).state in FINAL:
                raise RuntimeError("the build has a final state already")

    def _finish(self, run: _Run, outcome: _Outcome | None) -> None:
        """Store the result, remove the containers and files, and give back the share.

        Each is tried until it works, whatever becomes of the others: a full disk can keep the
        result from being stored until the workspace is gone. The share is held until the
        containers are gone. Without an outcome there is nothing to store.
        """
        with self._lock:
            run.done = True
            run.wake.set()
        if outcome:
            try:
                with self._lock:
                    self._check_open()
                    self._note_progress(run, run.log.end(whole=False))
            except OSError:
                logger.exception("build %s: could not finish the log", run.id)
        stored, gone = outcome is None, False
        while True:
            self._check_open()
            stored = stored or self._store_end(run, outcome)
            gone = gone or self._remove_containers(run)
            if stored and gone:
                break
            if gone:
                self._folders.clear(run.id)
            self._closed.wait(self._timing.retry)
        with self._lock:
            hold = self._cache_holds.get(run.project)
            if run.project and not (hold and hold.over):
                self._cache_holds[run.project] = _CacheHold()  # also if it is being measured
            del self._runs[run.id]
        self._wake.set()
        self._cache_wake.set()
        self._folders.clear(run.id)
        if run.upload:
            delete(run.upload)

    def _store_end(self, run: _Run, outcome: _Outcome) -> bool:
        """Store the final state. This is the only place where a build that was started ends."""
        about = f"storing the end of build {run.id}"
        try:
            with self._lock:
                self._check_open()
                self._store_log_state(run)
                outcome = run.cause or outcome
                if not self._store.finish(
                    run.id, outcome.state, exit_code=outcome.exit_code, reason=outcome.reason
                ):
                    logger.error("build %s had already ended, before %s", run.id, outcome)
                run.ended = True
        except _Closed:
            raise
        except Exception as error:
            self._tell(about, error, trace=True)
            return False
        self._told.pop(about, None)
        return True

    def _remove_containers(self, run: _Run) -> bool:
        """Whether they are gone, which Docker may still be busy with after remove()."""
        about = f"removing the containers of build {run.id}"
        try:
            self._runner.remove(run.id)
            gone = run.id not in self._runner.labelled()
        except Exception as error:
            self._tell(about, error)
            return False
        self._told.pop(about, None)
        return gone

    # One build: its guard, and stopping it

    def _stop(self, run: _Run, cause: _Outcome) -> None:
        """Give a build a cause to stop. Its guard, or its worker at the next step, does it."""
        with self._lock:
            if run.cause or run.ended or self._closed.is_set():
                return
            if run.done and cause is not CANCELLED:
                return
            run.cause = cause
            self._store_cause(run)
            run.wake.set()

    def _store_cause(self, run: _Run) -> None:
        if run.cause is CANCELLED:  # cancel() has stored that
            run.cause_stored = True
        if run.cause_stored:
            return
        [name] = [name for name, cause in STORED_CAUSES.items() if cause is run.cause]
        try:
            self._store.update(run.id, stop_cause=name, stopping=run.stopping)
            run.cause_stored = True
        except Exception as error:
            logger.warning("build %s: could not store that it has to stop: %s", run.id, error)

    def _halt(self, run: _Run) -> None:
        """Stop the containers of a build that has a cause, and of no other.

        That the engine is closing is no cause: the next one goes on with the build.
        """
        with self._lock:
            if run.cause is None or self._closed.is_set():
                return
            step = run.step if run.cause is TIMED_OUT else 0
        if step and self._has_exited(run, step):
            return  # nothing is running, and its worker looks at when it ended
        with self._lock:
            if run.cause is None or self._closed.is_set():
                return
            if not run.stopping:
                run.stopping = True
                run.cause_stored = False  # not with this
            self._store_cause(run)
            stored = run.cause_stored
        if stored:
            self._runner.stop(run.id)
        else:
            # A stopped container may exit with 0. If this server then ended before the store
            # worked again, the next one would take that for a pass. So it leaves no exit code.
            self._runner.remove(run.id)

    def _has_exited(self, run: _Run, step: int) -> bool:
        try:
            return self._runner.find(run.id, step) == "exited"
        except RunnerError as error:
            logger.warning("build %s: could not see whether it still runs: %s", run.id, error)
            return False

    def _interrupted(self, run: _Run) -> bool:
        """Whether the build should not go on. This is also where it times out."""
        if not run.clock_stopped and self._now() >= run.deadline:
            with self._lock:
                if not run.clock_stopped:  # the step may have been found to be in time just now
                    self._stop(run, TIMED_OUT)
        return run.cause is not None or self._closed.is_set()

    def _check(self, run: _Run) -> None:
        self._check_open()
        if self._interrupted(run):
            raise _Stopped

    def _guard(self, run: _Run) -> None:
        next_disk = 0.0
        pause = self._timing.tick
        about = f"storing the progress of build {run.id}"
        while True:
            run.wake.wait(pause)
            run.wake.clear()
            pause = self._timing.tick
            with self._lock:
                if run.done or self._closed.is_set():
                    self._told.pop(about, None)
                    return
                try:
                    self._store_log_state(run)
                    self._told.pop(about, None)
                except Exception as error:  # the limits hold all the same
                    self._tell(about, error)
            try:
                if self._interrupted(run):
                    pause = self._timing.retry
                    self._halt(run)
                    continue
                if time.monotonic() >= next_disk:
                    if self._workspace_is_over(run):
                        self._stop(run, OVER_DISK_LIMIT)
                    next_disk = time.monotonic() + self._timing.disk
            except Exception as error:
                if not self._closed.is_set():
                    logger.warning("build %s: trouble while watching it: %s", run.id, error)

    def _workspace_is_over(self, run: _Run) -> bool:
        folders = [self._folders.workspace(run.id), self._folders.fetch(run.id)]
        return over_limit(folders, self._config.workspace_limit, lambda: self._interrupted(run))

    def _store_log_state(self, run: _Run) -> None:
        """Tell the store how far the log is. The lock keeps an older state from coming last."""
        fields = {"log_size": run.log.size, "log_cut": run.log.cut}
        if run.progress:
            fields["progress"], fields["progress_message"] = run.progress
        if fields != run.stored:
            self._store.update(run.id, **fields)
            run.stored = fields

    # The package caches

    def _look_after_caches(self) -> None:
        measured: dict[str, float] = {}  # when
        while not self._closed.is_set():
            self._cache_wake.clear()
            for project in self._caches_by_urgency():
                try:
                    hold = self._cache_holds.get(project)
                    due = measured.get(project, -self._timing.cache) + self._timing.cache
                    if (hold and not hold.over) or (not hold and time.monotonic() >= due):
                        self._measure_cache(project, hold)
                        measured[project] = time.monotonic()
                        self._told.pop(f"the cache of project {project}", None)
                    self._clear_cache(project)
                except Exception as error:
                    self._tell(f"the cache of project {project}", error)
            self._cache_wake.wait(min(self._timing.retry, self._timing.cache))

    def _caches_by_urgency(self) -> list[str]:
        """The projects whose cache may need something, those that hold up the queue first."""
        about = "reading the queue, to look after the caches"
        try:
            queued = [view.project for view in self._store.queued()]
            self._told.pop(about, None)
        except Exception as error:  # the caches are seen to all the same
            self._tell(about, error)
            queued = []
        with self._lock:
            projects = [project for project in queued if project in self._cache_holds]
            projects += self._cache_holds
            projects += [run.project for run in self._runs.values() if run.project]
        return list(dict.fromkeys(projects))

    def _measure_cache(self, project: str, hold: _CacheHold | None) -> None:
        """Hold back the project's next build if its cache is over the limit, or let it start."""
        cache = self._folders.cache(project)
        over = over_limit([cache], self._config.cache_limit, self._closed.is_set)
        with self._lock:
            if self._closed.is_set():
                return
            if over:
                self._cache_holds[project] = _CacheHold(CLEARING, over=True)
            elif hold and self._cache_holds.get(project) is hold:
                # Else a build ended meanwhile, which may have written more.
                del self._cache_holds[project]
        self._wake.set()

    def _clear_cache(self, project: str) -> None:
        """Stop the builds that use a cache which is over its limit, and clear it after them."""
        cache = self._folders.cache(project)
        # Out of the way at once, so that the next build can start with a new one.
        doomed = self._folders.trash / f"{project}-{time.time_ns()}"
        with self._lock:
            hold = self._cache_holds.get(project)
            if self._closed.is_set() or not (hold and hold.over):
                return
            if users := [run for run in self._runs.values() if run.project == project]:
                for run in users:  # each time, as a timeout may have been taken back
                    self._stop(run, OVER_DISK_LIMIT)
                return
            try:
                cache.rename(doomed)
            except OSError:
                if cache.exists():  # and nobody else has cleared it
                    hold.reason = STUCK
                    raise
            del self._cache_holds[project]
        self._told.pop(f"the cache of project {project}", None)
        self._wake.set()
        self._spawn(f"trash of {project}", delete, doomed)

    # Leftovers

    def _sweep_regularly(self) -> None:
        while not self._closed.is_set():
            knows_network = self._look_at_network()
            pause = self._timing.retry
            try:
                self._sweep()
                pause = self._timing.sweep
            except Exception as error:
                if not self._closed.is_set():
                    logger.warning("could not look for leftovers: %s", error)
            end = time.monotonic() + pause
            # Nobody can sign in before the network is known, so that is asked again sooner.
            while not knows_network and (left := end - time.monotonic()) > 0:
                if self._closed.wait(min(left, self._timing.retry)):
                    return
                knows_network = self._look_at_network()
            self._closed.wait(max(0, end - time.monotonic()))

    def _look_at_network(self) -> bool:
        """Read where builds are, from where nobody may sign in. False if Docker cannot tell."""
        about = "the network of builds"
        try:
            network = self._runner.network()
        except Exception as error:  # the rest of the sweep does not need it
            self._tell(about, error)
            return False
        self._told.pop(about, None)
        was_open = self.build_network is not None and self.build_network.open_between_builds
        self.build_network = network
        if network.open_between_builds and not was_open:
            logger.warning(
                "builds can reach each other on the network %s: see docs/unraid.md",
                self._config.network,
            )
        return True

    def _sweep(self) -> None:
        """Remove what no current build needs: containers, files and old records.

        Everything is listed before it is compared with the builds, so that what belongs to a
        build started meanwhile is not in the list.
        """
        labelled = self._runner.labelled()
        with self._lock:
            if self._closed.is_set():
                return
            for build_id in labelled - self._runs.keys():
                view = self._store.get(build_id)
                row = self._store.internal(build_id) if view else None
                run = self._hold(
                    build_id,
                    view.project if view else "",
                    row.cpus if row else None,
                    row.memory if row else None,
                )
                if view and view.state is State.QUEUED:
                    run.upload = None  # it is still to be used
                self._spawn(f"build {build_id}", self._release_stray, run)
            self._containers_known = True
            # Normally there are none. It takes a failure to start one and then to store that.
            for view in self._store.active():
                if view.id not in self._runs:
                    self._end_queued(view, _Outcome(State.ERROR, reason=INTERNAL_ERROR))
        self._wake.set()

        folders = (self._folders.workspaces, self._folders.scratch)
        for path in [path for folder in folders for path in folder.iterdir()]:
            with self._lock:
                needed = path.name in map(str, self._runs)
            if not needed:
                delete(path)
        for path in self._folders.trash.iterdir():
            delete(path)

        uploads = list(self._folders.uploads.glob("build-*.zip"))  # not what is arriving
        with self._lock:
            waiting = [*self._store.queued(), *self._store.active()]
            needed = {self._upload_of(v.id) for v in waiting}
        for path in uploads:
            if path not in needed:
                delete(path)

        self._store.accounts.delete_ended_sessions()
        self._store.delete_older_than(self._now() - timedelta(days=self._config.keep_days))
        for path in self._folders.logs.glob("*.log"):
            if path.stem.isdecimal() and self._store.get(int(path.stem)) is None:
                delete(path)

    def _release_stray(self, run: _Run) -> None:
        logger.warning("build %s is over and still has containers: removing them", run.id)
        try:
            self._finish(run, None)
        except _Closed:
            pass
        except Exception:
            logger.exception("build %s: could not clean up", run.id)


def _conflict(request: BuildRequest) -> ConflictError:
    """The same for a build of another user as for a different one of the same user."""
    return ConflictError(f"request {request.request_id} was already used for another build")


def _waiting_for(builds: int) -> str:
    """The number is the build's place in the queue: so many have to make room, or to start."""
    plural = "" if builds == 1 else "s"
    return f"waiting for {builds} build{plural} ahead or free CPU and memory"

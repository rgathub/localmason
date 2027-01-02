"""The queue and the builds: scheduling, running, cancelling, recovery and cleaning up.

One lock guards what builds are going on, and every change of a build's state is made under it.
Nothing that can take long, such as a call to Docker, is done while holding it. Each build has
two threads: a worker, which runs it and is the only one to end it, and a guard, which watches
its time and disk use and stops its containers. A cancel, timeout or disk limit only leaves its
result in _Run.cause, where it wins over whatever the worker finds. It is stored before anything
is stopped, because the exit code of a stopped step says nothing about why it was stopped.

Once a build's command has passed within its limits, that is stored at once, and nothing changes
it any more. Only then are the files collected that the build is to keep. By then it has given
back its share, and it counts as no running build. The artifacts folder may be a share that
hangs, so only threads of their own touch it: one for each build that collects, for which the
worker waits for a limited time, and one that deletes old zips.

One more thread looks after the package caches, so that nothing else waits for that. While it
has not measured a cache since a build used it, or has to clear it, the project's next build
stays in the queue. If an admin has asked to clear a cache, which is a row in the database, its
project's builds wait and those of others may pass. That never stops a build: the cache goes once
none uses it. So it is with the cache that all projects share, but builds can do without that one,
so they do not wait for it.

The cache of downloaded packages that all projects can share has a thread as well, which keeps its
container running. Each build decides once, before its first step, whether to use it. It waits only
a limited time for that cache, as it can do without.
"""

import asyncio
import errno
import logging
import os
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from localmason.protocol import FINAL, Artifacts, BuildRequest, BuildView, State
from localmason.server import artifacts
from localmason.server.accounts import Caller
from localmason.server.artifacts import Collected, CollectError
from localmason.server.config import Config, Project
from localmason.server.github import GitHub
from localmason.server.logs import LogFile
from localmason.server.runner import BuildNetwork, Runner, RunnerError, StepResult
from localmason.server.storage import (
    NO_PACKAGE_CACHE,
    PACKAGES,
    Cache,
    ImageKept,
    ImageList,
    cache_names,
    cache_target,
    look_at_caches,
    project_of,
)
from localmason.server.store import NOT_KEPT, NotAllowed, RequestTaken, Store, Zip, unknown_project
from localmason.server.workspace import (
    Folders,
    delete,
    disk_use,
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
ASKED = "waiting until the project's package cache is cleared, as an admin asked"
CANNOT_CLEAR = "the server cannot clear the project's package cache, as an admin asked"
DELETING = "waiting until an image is deleted"
INTERRUPTED = "interrupted by a server restart"
INTERNAL_ERROR = "the build server had an internal error, which is described in its own log"
NO_FILES = "this server keeps no files of builds, as artifacts_dir is not set in its configuration"
NO_ROOM = "older files were deleted to make room for newer ones"
NOT_COLLECTED = (
    "the server could not store the result at once, so it did not collect the build's files"
)
COLLECTING_CANCELLED = "collecting the files was cancelled"
REBOOTED = "the server's machine was restarted before the files were kept"
NO_ANSWER = "the server's folder for files does not answer"
NOT_MOUNTED = "the server's folder for files is not mounted"
AT_ONCE = 2  # builds whose files are collected, as each takes memory
ATTEMPTS = 2  # to collect the files of a build
NO_PACKAGES = (
    b"LocalMason: the package cache is not available, so this build runs without it\n"  # in its log
)
BROKEN_OFF = "collecting the files was broken off twice, as the server ended"
# How a container exits when it is stopped or killed, and what Docker gives one that it finds
# dead when it starts, as after a power cut.
KILLED = frozenset((137, 143, 255))

# What moving a folder away fails with if it is a mount of its own, or the trash is. Trying again
# does not help.
LASTING = frozenset((errno.EBUSY, errno.EXDEV))

logger = logging.getLogger(__name__)


class RequestError(ValueError):
    """A build that cannot be accepted. The message is for the client."""


class ConflictError(Exception):
    """The request does not fit what is already there. The message is for the client."""


class Gone(Exception):
    """The files of a build were there and are not any more. The message is for the client."""


@dataclass(frozen=True)
class Timing:
    """Seconds. Tests use shorter ones."""

    poll: float = 1  # between looks at the queue, which free disk space may have opened
    tick: float = 1  # between looks at a build's time, and between updates of its record
    disk: float = 5  # between measurements of a build's folders
    cache: float = 30  # and of a project's cache, which can be large
    retry: float = 5  # before trying again what Docker or the disk refused
    sweep: float = 600  # between deletions of leftovers and old builds
    collect: float = 600  # for packing the files of a build, which a share can hold up
    # For that to end once nobody waits for it, or the share counts as stuck. Disks that sleep take
    # some time to wake.
    hang: float = 60
    packages: float = 60  # for a build to wait for the package cache, and then run without it
    packages_look: float = 30  # between looks at that cache
    packages_anew: float = 300  # for it not to work, until it is made anew
    image: float = 60  # for builds to wait until an image is deleted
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
class SharedCache:
    """The package cache that all projects share. Sizes are in bytes."""

    size: int | None  # None until it is measured
    limit: int
    clearing: bool


@dataclass(frozen=True)
class _Outcome:
    state: State
    exit_code: int | None = None
    reason: str | None = None


PASSED = _Outcome(State.PASSED, 0)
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
class _Collecting:
    """The work of the thread that packs the files of a build."""

    name: str  # of the zip
    given_up: bool = False  # by the worker, so the thread is to leave nothing behind
    left_at: float | None = None  # when the worker stopped waiting, for whatever reason
    ended: bool = False
    found: Collected | None = None  # once it has ended and the zip is there
    reason: str | None = None  # else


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
    passed: bool = False  # which is stored, so nothing can change it
    share_returned: bool = False  # before its end, as its containers are gone
    files: Collected | None = None  # those that are kept
    files_reason: str | None = None  # why there are none, for a build that passed
    packages: bool = False  # whether its steps use the package cache
    worker_wake: threading.Event = field(default_factory=threading.Event)  # while that waits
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


def read_boot_id(path: Path = Path("/proc/sys/kernel/random/boot_id")) -> str | None:
    """What Linux calls this run of the machine, whatever its clock says. None if unknown.

    It makes a new one at each start. In a container, this file gives the ID of the host.
    """
    try:
        return path.read_text("ascii").strip() or None
    except (OSError, ValueError):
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
        boot_id: Callable[[], str | None] = read_boot_id,
        timing: Timing = Timing(),  # noqa: B008 - it is immutable
    ):
        self._config = config
        self._store = store
        self._runner = runner
        self._github = github
        self._free_disk = free_disk
        self._now = now
        self._boot_time = boot_time
        self._boot_id = boot_id
        self._timing = timing
        self._folders = Folders(config.data_dir)
        self._hide_paths = path_hider(str(config.data_dir), config.host_data_dir)

        # As of the newest look that could read it. None until there was one.
        self.build_network: BuildNetwork | None = None
        self._network_looks = 0  # how many have begun
        self._network_known = 0  # which of them that is

        self._lock = threading.RLock()
        self._runs: dict[int, _Run] = {}
        self._cache_holds: dict[str, _CacheHold] = {}  # by project
        # By build, as long as a thread may be writing or deleting its zip.
        self._collecting: dict[int, _Collecting] = {}
        self._reserved: dict[int, int] = {}  # and the most bytes that each may take
        self._told: dict[str, str] = {}  # trouble that is in the log and goes on
        self._containers_known = False  # until then, unknown ones may be using the share
        self._closed = threading.Event()
        self._wake = threading.Event()  # for the scheduler
        self._cache_wake = threading.Event()  # for the thread that looks after the caches
        self._packages_wake = threading.Event()  # for the one that looks after the package cache
        # When the last look at that cache began which found it working, by the monotonic clock.
        self._packages_worked: float | None = None
        self._packages_emptied = 0  # how often, to tell whether a size is out of date
        self._stuck: set[str] = set()  # the cleanups that did not work the last time
        self._given_up: dict[str, str] = {}  # those that can never work, and why
        self._sizes: dict[str, int] = {}  # of the caches, by the target of their cleanup
        self._image_goes: float | None = None  # since when one is being deleted, by the same clock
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
        engine from here on, also if this raises RequestError, ConflictError or QueueFull.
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
                    request,
                    caller=caller,
                    config_version=project.version,
                    commit=commit,
                    tree=tree,
                    max_queued=self._config.max_queued,
                    max_queued_each=self._config.max_queued_each,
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
        if request.artifacts and self._config.artifacts_dir is None:
            raise RequestError(NO_FILES)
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

        One whose command has passed stays passed: then this only ends the collecting of its files.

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
                run.worker_wake.set()
                self._stop(run, CANCELLED)
            return view

    def artifact(self, build_id: int, caller: Caller) -> Path:
        """The zip with the files of a build, which may be deleted at any moment.

        Raises KeyError if there is none, or no such build that the caller may see, and Gone if it
        was deleted. This does not look at the folder, which may hang.
        """
        view = self._store.visible(build_id, caller)
        found = self._store.zip_of(build_id) if view else None
        if found is None:
            raise KeyError(build_id)
        if found.reason:
            raise Gone(found.reason)
        if found.expires_at <= self._now():
            raise Gone(self._expired())
        if found.name is None or self._config.artifacts_dir is None:
            raise Gone(NO_FILES)
        return self._config.artifacts_dir / found.name

    def _expired(self) -> str:
        days = self._config.artifacts_keep_days
        return f"the files were deleted after {days} day{'' if days == 1 else 's'}"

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

    def caches(self) -> list[Cache]:
        """The package caches of the projects, also of those that are no longer configured."""
        return look_at_caches(
            self._folders.caches,
            self._store,
            self._config.projects,
            lambda project: self._sizes.get(cache_target(project)),
        )

    def packages(self) -> SharedCache | None:
        """The package cache that all projects share, if it is switched on."""
        limit = self._config.packages_limit
        if limit is None:
            return None
        return SharedCache(self._sizes.get(PACKAGES), limit, PACKAGES in self._store.cleanups())

    def clear_cache(self, project: str, check: Callable[[], object]) -> bool:
        """Clear a project's package cache as soon as no build uses it, also after a restart.

        Returns False if that was asked already, and raises KeyError if there is no such cache. If
        it could not be cleared the last time and never will be, it is tried at once, and
        ConflictError says why it still fails. For check see move_first().
        """
        target = cache_target(project)
        with self._lock:
            with self._store.db.transaction():
                check()
                if project not in cache_names(self._folders.caches):
                    raise KeyError(project)
                is_new = self._store.ask_cleanup(target)
            if self._given_up.pop(target, None):
                with suppress(OSError):  # another one, after which it is tried again as always
                    self._clear_one(target)
                if reason := self._given_up.get(target):
                    raise ConflictError(reason)
        self._wake.set()
        self._cache_wake.set()
        return is_new

    def clear_packages(self, check: Callable[[], object]) -> bool:
        """The same for the package cache that all projects share.

        Only the log says if it can never be cleared, as its container has to stop before that is
        known.
        """
        with self._lock, self._store.db.transaction():
            check()
            if self._config.packages_limit is None:
                raise ConflictError(NO_PACKAGE_CACHE)
            is_new = self._store.ask_cleanup(PACKAGES)
        self._packages_wake.set()
        return is_new

    def images(self) -> ImageList:
        """This may take as long as Docker does."""
        return self._runner.images()

    def delete_image(self, image_id: str, check: Callable[[], object]) -> None:
        """Delete one of LocalMason's own images, while no build starts.

        Raises KeyError for an unknown one, and ConflictError for one that has to stay. If Docker
        hangs, builds start again after a while: the image is none that a project names.
        """
        with self._lock:
            check()
            if self._image_goes is not None:
                raise ConflictError("another image is being deleted")
            self._image_goes = time.monotonic()
        try:
            self._runner.delete_image(image_id)
        except ImageKept as error:
            raise ConflictError(str(error)) from error
        finally:
            with self._lock:
                self._image_goes = None
            self._wake.set()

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
            self._store.adopt_caches(cache_names(self._folders.caches), self._now())
            images = {project.image for project in self._config.projects.values()}
            self._store.note_loaded_images(images | {self._config.server_image} - {None})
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
                run.packages = bool(row.packages)
                run.passed = row.passed  # before all else, which cannot change it
                if run.passed and self._machine_restarted(row.boot_id, view.started_at):
                    # The pass was on the disk at once. What the build wrote may not have been, and
                    # nothing would tell.
                    run.files_reason = REBOOTED
                if not run.passed:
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
        on = self._config.packages_limit is not None
        self._spawn("packages", self._look_after_packages if on else self._remove_packages)
        if self._config.artifacts_dir:
            self._spawn("files", self._look_after_files)

    def _shut_down(self) -> None:
        with self._lock:  # so that nothing is written once this is set
            self._closed.set()
            for run in self._runs.values():
                run.wake.set()
                run.worker_wake.set()
                try:
                    run.log.close()
                except Exception as error:  # as on a full disk
                    logger.warning("build %s: could not close its log: %s", run.id, error)
        self._wake.set()
        self._cache_wake.set()
        self._packages_wake.set()
        deadline = time.monotonic() + self._timing.close
        waited_for = set()
        while True:
            with self._lock:  # again each time, as one of them may just have begun another
                threads = [thread for thread in self._threads if thread not in waited_for]
            if not threads:
                break
            for thread in threads:
                thread.join(max(0, deadline - time.monotonic()))
            waited_for.update(threads)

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
            since = self._image_goes
            if not held and since is not None and time.monotonic() - since < self._timing.image:
                held = DELETING
            cleanups = self._store.cleanups()
            waiting = 0
            for view in self._store.queued():
                try:
                    project = self._project(view)
                except _Unusable as error:
                    self._end_queued(view, _Outcome(State.ERROR, reason=str(error)))
                    continue
                target = cache_target(project.name)
                if self._containers_known and target in cleanups:  # those of others may pass
                    self._say_why(view, held or (CANNOT_CLEAR if target in self._stuck else ASKED))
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
                self._say_why(view, reason)

    def _say_why(self, view: BuildView, reason: str) -> None:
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
        runs = [run for run in self._runs.values() if not run.share_returned]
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
            outcome = PASSED if run.passed else self._result(run, step, offset)
            if run.passed:
                self._keep_files(run)
            self._finish(run, outcome)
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
            self._decide_on_packages(run)
        while True:
            if result and result.exit_code != 0:
                reason = "out of memory" if result.oom else None
                return _Outcome(State.FAILED, result.exit_code, reason)
            if result and is_command:
                return self._pass(run)
            step += 1
            project = self._project(view)
            is_command = step > len(project.setup)
            command = view.command if is_command else project.setup[step - 1]
            result = self._step(run, step, project, command, is_command)

    def _pass(self, run: _Run) -> _Outcome:
        """Store that the command passed, unless there is a cause for another end.

        From then on the result stays, whatever happens. If it cannot be stored, as on a full
        disk, the build ends as any other: its workspace goes, which may make the room for that,
        and so it can keep no files.
        """
        with self._lock:
            self._check_open()
            if run.cause:
                raise _Stopped
            try:
                running = self._store.keep_pass(run.id)
            except Exception as error:
                logger.warning(
                    "build %s: could not store at once that it passed: %s", run.id, error
                )
                run.files_reason = NOT_COLLECTED
                return PASSED
            if not running:
                raise RuntimeError("the build passed, but it is not stored as running")
            run.passed = True
        return PASSED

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

    def _decide_on_packages(self, run: _Run) -> None:
        """Choose whether the build uses the package cache, which then holds for all its steps.

        After a restart this can come again, with a new workspace. What is stored stays.
        """
        use = self._store.internal(run.id).packages
        if use is None:
            use = self._packages_work(run)
            self._update(run, packages=use)
        run.packages = use
        if use:
            self._folders.use_packages(run.id)
        elif self._config.packages_limit is not None:
            logger.warning("build %s runs without the package cache", run.id)
            self._write(run, NO_PACKAGES)

    def _packages_work(self, run: _Run) -> bool:
        """Whether the package cache works, for which the build waits for a limited time.

        If so, the build counts as one that uses it from that moment on, so that it is not cleared.

        It does not wait if the cache is to be cleared and another build still uses it, which can
        take hours.

        Only a look at it that began after this counts. Another thread looks, as a call to Docker
        can take longer than the build may wait, and the build can be stopped meanwhile.
        """
        if self._config.packages_limit is None:
            return False
        began = time.monotonic()
        end = began + self._timing.packages
        while True:
            run.worker_wake.clear()
            self._check(run)
            with self._lock:
                if self._packages_used() and PACKAGES in self._store.cleanups():
                    return False
                if self._packages_worked is not None and self._packages_worked > began:
                    run.packages = True
                    return True
            left = end - time.monotonic()
            if left <= 0:
                return False
            self._packages_wake.set()  # each time, as it may be starting
            run.worker_wake.wait(min(left, self._timing.tick))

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
                boot_id=self._boot_id(),
            )

        def check():
            # Not if only this server stops. The step may still start then, and the next server
            # looks for it.
            if self._interrupted(run) and run.cause:
                raise _Stopped

        self._runner.start(run.id, step, project, command, packages=run.packages, check=check)
        # A stop during the start, which can take many seconds, may have been too early to see the
        # container.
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
            boot_id = self._store.internal(run.id).boot_id
            shut_down = self._machine_restarted(boot_id, result.finished_at)
            if shut_down or result.exit_code in KILLED:
                raise _Unusable(INTERRUPTED)
        return result

    def _machine_restarted(self, boot_id: str | None, since: datetime | None) -> bool:
        """Whether the machine was started again after a step that started in the run of this ID.

        The clock may be wrong, before a restart or after it. So it decides only without an ID, by
        whether the machine started after the other time: for a build whose last step was started
        before the server stored IDs, and where there are none, as on Windows.
        """
        if boot_id:
            return self._boot_id() != boot_id  # also if it cannot be read any more
        boot = self._boot_time()
        return boot is not None and since is not None and since < boot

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
            self._return_share(run)
            del self._runs[run.id]
        self._wake.set()
        self._folders.clear(run.id)
        if run.upload:
            delete(run.upload)

    def _return_share(self, run: _Run) -> None:
        """Let others have what a build had reserved, once its containers are gone."""
        with self._lock:
            if run.share_returned:
                return
            run.share_returned = True
            run.cpus = run.memory = 0
            hold = self._cache_holds.get(run.project)
            if run.project and not (hold and hold.over):
                self._cache_holds[run.project] = _CacheHold()  # also if it is being measured
            if run.project:
                about = f"storing the last use of the cache of project {run.project}"
                try:
                    self._store.note_cache_use(run.project, self._now())
                    self._told.pop(about, None)
                except Exception as error:  # which must not keep the share
                    self._tell(about, error)
        self._wake.set()
        self._cache_wake.set()

    def _store_end(self, run: _Run, outcome: _Outcome) -> bool:
        """Store the final state. This is the only place where a build that was started ends."""
        about = f"storing the end of build {run.id}"
        try:
            with self._lock:
                self._check_open()
                self._store_log_state(run)
                outcome = PASSED if run.passed else run.cause or outcome
                if not self._store.finish(
                    run.id,
                    outcome.state,
                    exit_code=outcome.exit_code,
                    reason=outcome.reason,
                    files=self._described(run.files) if run.files else None,
                    files_reason=run.files_reason,
                ):
                    logger.error("build %s had already ended, before %s", run.id, outcome)
                run.ended = True
                if run.files:  # the zip is stored now, and counts as that
                    self._reserved.pop(run.id, None)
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
            if run.cause or run.passed or run.ended or self._closed.is_set():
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
                if run.done or run.passed or self._closed.is_set():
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

    # The files that a build is to keep

    def _keep_files(self, run: _Run) -> None:
        """Collect what a build whose pass is stored is to keep, or note why that is not possible.

        First its containers go and it gives back its share, as this can take long.
        """
        try:
            paths = self._store.request(run.id).get("artifacts")
            if not paths:
                run.files_reason = None
                return
            if run.files_reason:
                return
            if self._config.artifacts_dir is None:  # since the last start of the server
                run.files_reason = NO_FILES
                return
            self._try_to_return_share(run)
            if job := self._wait_for_turn(run, paths):
                run.files, run.files_reason = self._wait_for_files(run, job)
        except _Closed:
            raise
        except Exception:
            self._check_open()
            logger.exception("build %s: could not keep its files", run.id)
            run.files_reason = NOT_KEPT

    def _try_to_return_share(self, run: _Run) -> None:
        if not run.share_returned and self._remove_containers(run):
            self._return_share(run)

    def _wait_for_turn(self, run: _Run, paths: list[str]) -> _Collecting | None:
        """Start collecting once there is a place for it, or note why there are to be no files."""
        while True:
            run.worker_wake.clear()
            with self._lock:
                self._check_open()
                attempts = self._store.internal(run.id).artifact_attempts
                # Those that nobody waits for any more. If they do not end, the folder hangs.
                left = [job.left_at for job in self._collecting.values() if job.left_at]
                if run.cancelled:
                    run.files_reason = COLLECTING_CANCELLED
                elif attempts >= ATTEMPTS:  # it may be what the server ends of
                    run.files_reason = BROKEN_OFF
                elif left and time.monotonic() - min(left) >= self._timing.hang:
                    run.files_reason = NO_ANSWER
                elif not left and len(self._collecting) < AT_ONCE:
                    return self._start_collecting(run, paths, attempts + 1)
                if run.files_reason:
                    return None
            self._try_to_return_share(run)
            run.worker_wake.wait(self._timing.retry)

    def _start_collecting(self, run: _Run, paths: list[str], attempt: int) -> _Collecting:
        with self._lock:
            # An earlier server may have begun with a zip. Of each build only one name is known, so
            # the same is used again, and what is there is deleted first.
            name = self._store.internal(run.id).artifact_name or artifacts.new_name(
                self._config.instance, run.project, run.id
            )
            # Stored before there is anything of this name, which could not be found otherwise.
            self._store.update(run.id, artifact_name=name, artifact_attempts=attempt)
            job = self._collecting[run.id] = _Collecting(name)
            try:
                self._spawn(f"files of build {run.id}", self._collect, run, job, paths)
            except Exception:
                del self._collecting[run.id]
                raise
            return job

    def _wait_for_files(self, run: _Run, job: _Collecting) -> tuple[Collected | None, str | None]:
        """What the thread found or why it found nothing, or why it is not waited for any more."""
        began = time.monotonic()
        while True:
            run.worker_wake.clear()
            left = began + self._timing.collect - time.monotonic()
            with self._lock:
                self._check_open()
                if job.ended or run.cancelled or left <= 0:
                    job.left_at = time.monotonic()
                if job.ended:
                    return job.found, job.reason
                if run.cancelled or left <= 0:
                    job.given_up = True
                    if run.cancelled:
                        return None, COLLECTING_CANCELLED
                    minutes = f"{self._timing.collect / 60:.0f} minutes"
                    return None, f"collecting the files took longer than {minutes}"
            self._try_to_return_share(run)
            run.worker_wake.wait(max(0, min(self._timing.retry, left)))

    def _collect(self, run: _Run, job: _Collecting, paths: list[str]) -> None:
        """Pack the files of a build. This is a thread of its own, which the worker may give up
        and which then only deletes what it has made."""
        path = self._config.artifacts_dir / job.name
        found = None
        try:
            found = self._pack(run, job, paths, path)
            reason = None
        except CollectError as error:
            reason = str(error)
        except OSError as error:
            logger.warning("build %s: could not keep its files: %s", run.id, error)
            # Not the whole message, which has the path of the folder.
            reason = f"the server could not write the files: {error.strerror or 'unknown error'}"
        except Exception:
            if not self._closed.is_set():  # when the store may be closed
                logger.exception("build %s: could not keep its files", run.id)
            reason = NOT_KEPT
        with self._lock:
            if self._closed.is_set():
                return  # the next server begins anew with this name
            job.ended = True
            if not job.given_up:
                job.found, job.reason = found, reason
            kept = job.found is not None
        run.worker_wake.set()
        if not kept:
            try:
                artifacts.discard(path)
            except OSError as error:  # its name is stored, so this is tried again
                logger.warning("build %s: could not delete its files: %s", run.id, error)
        with self._lock:
            self._collecting.pop(run.id, None)
            if not kept:
                self._reserved.pop(run.id, None)
            for other in self._runs.values():  # one may be waiting for its turn
                other.worker_wake.set()

    def _pack(self, run: _Run, job: _Collecting, paths: list[str], path: Path) -> Collected:
        if not artifacts.is_mounted(path.parent):  # else this would fill Docker's own storage
            raise CollectError(NOT_MOUNTED)
        artifacts.discard(path)
        part = artifacts.part_of(path)
        found = artifacts.collect(
            self._folders.workspace(run.id) / "src",
            paths,
            part,
            self._config.artifact_limit,
            lambda: job.given_up or self._closed.is_set(),
            lambda size: self._make_room(run, job, size),
        )
        about = "the owner and mode of files in the artifacts folder"
        try:
            artifacts.give_to_owner(part)
            self._told.pop(about, None)
        except OSError as error:  # some shares have neither
            self._tell(about, error)
        artifacts.publish(part, path)
        return found

    def _make_room(self, run: _Run, job: _Collecting, size: int) -> None:
        """Delete old zips until one of this size fits, and reserve that much.

        The oldest goes first of whoever has the most. Zips count until they are deleted, and also
        what other builds are about to write. One that cannot be deleted is left for later.
        """
        total = self._config.artifacts_total
        stuck: dict[int, OSError] = {}  # by build
        while True:
            if not artifacts.is_mounted(self._config.artifacts_dir):  # before any is given up
                raise CollectError(NOT_MOUNTED)
            with self._lock:
                self._check_open()
                if job.given_up:  # while deleting one took too long: then no other goes for it
                    raise CollectError(artifacts.STOPPED)
                needed = size + sum(self._reserved.values())
                if needed > total:  # whatever is deleted
                    raise CollectError(
                        f"there is no room for the files: all together may have {total} bytes "
                        "(artifacts_total)"
                    )
                zips = self._store.zips()
                if needed + sum(zip_.size for zip_ in zips) <= total:
                    self._reserved[run.id] = size
                    return
                if needed + sum(zip_.size for zip_ in zips if zip_.build_id in stuck) > total:
                    [*_, error] = stuck.values()
                    raise CollectError(
                        "the server could not delete older files to make room: "
                        f"{error.strerror or 'unknown error'}"
                    )
                zips = [zip_ for zip_ in zips if zip_.build_id not in stuck]
                chosen = _first_to_go(zips, self._now())
                self._store.give_up_zip(chosen.build_id, NO_ROOM)
            try:
                self._delete_zip(chosen)
            except OSError as error:
                logger.warning("could not delete %s to make room: %s", chosen.name, error)
                stuck[chosen.build_id] = error

    def _delete_zip(self, old: Zip) -> None:
        """Only one that the store knows, and it is forgotten only once it is gone."""
        folder = self._config.artifacts_dir
        if not artifacts.is_mounted(folder):  # where it would look as if the zip were gone
            raise OSError(errno.ENODEV, NOT_MOUNTED)
        artifacts.discard(folder / old.name)
        with self._lock:
            self._check_open()
            self._store.forget_zip(old.build_id)

    def _described(self, files: Collected) -> Artifacts:
        days = timedelta(days=self._config.artifacts_keep_days)
        return Artifacts(
            size=files.size,
            files=files.files,
            skipped=files.skipped,
            sha256=files.sha256,
            expires_at=self._now() + days,
        )

    def _look_after_files(self) -> None:
        """Delete zips that are over, and what was left of some that were never whole."""
        about = "deleting old files of builds"
        while not self._closed.is_set():
            try:
                self._delete_old_zips()
                self._told.pop(about, None)
            except _Closed:
                return
            except Exception as error:
                self._tell(about, error)
            self._closed.wait(self._timing.sweep)

    def _delete_old_zips(self) -> None:
        if not artifacts.is_mounted(self._config.artifacts_dir):  # before any is given up
            raise OSError(errno.ENODEV, NOT_MOUNTED)
        with self._lock:
            self._check_open()
            now = self._now()
            before = now - timedelta(days=self._config.keep_days)
            old = [
                zip_
                for zip_ in self._store.zips_to_delete(now, before)
                if zip_.build_id not in self._collecting  # that thread deletes it itself
            ]
            for zip_ in old:  # first, so that nobody is sent to one that is not there
                self._store.give_up_zip(zip_.build_id, self._expired())
        failure = None
        for zip_ in old:
            try:
                self._delete_zip(zip_)
            except OSError as error:  # the others may still go
                failure = error
        if failure:
            raise failure

    # The package caches

    def _look_after_caches(self) -> None:
        measured: dict[str, float] = {}  # when
        packages_due = time.monotonic()
        while not self._closed.is_set():
            self._cache_wake.clear()
            self._clear_as_asked()
            self._clear_unused()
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
            if time.monotonic() >= packages_due and self._measure_packages():
                packages_due = time.monotonic() + self._timing.sweep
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
        sizes = []
        over = over_limit([cache], self._config.cache_limit, self._closed.is_set, sizes.append)
        with self._lock:
            if self._closed.is_set():
                return
            if sizes:
                self._sizes[cache_target(project)] = sizes[0]
            if over:
                self._cache_holds[project] = _CacheHold(CLEARING, over=True)
            elif hold and self._cache_holds.get(project) is hold:
                # Else a build ended meanwhile, which may have written more.
                del self._cache_holds[project]
        self._wake.set()

    def _clear_cache(self, project: str) -> None:
        """Stop the builds that use a cache which is over its limit, and clear it after them."""
        with self._lock:
            hold = self._cache_holds.get(project)
            if self._closed.is_set() or not (hold and hold.over):
                return
            runs = [run for run in self._runs.values() if not run.share_returned]
            if users := [run for run in runs if run.project == project]:
                for run in users:  # each time, as a timeout may have been taken back
                    self._stop(run, OVER_DISK_LIMIT)
                return
            try:
                self._move_cache_away(project)
            except OSError:
                hold.reason = STUCK
                raise
        self._told.pop(f"the cache of project {project}", None)
        self._wake.set()

    def _move_cache_away(self, project: str) -> None:
        """To be called with the lock, when no build uses the cache.

        It is out of the way at once, so that the next build can start with a new one.
        """
        cache = self._folders.cache(project)
        doomed = self._folders.trash / f"{project}-{time.time_ns()}"
        try:
            cache.rename(doomed)
        except OSError:
            if cache.exists():  # and nobody else has cleared it
                raise
        self._cache_holds.pop(project, None)
        self._sizes.pop(cache_target(project), None)
        self._spawn(f"trash of {project}", delete, doomed)
        self._store.forget_cache_use(project)

    def _may_be_used(self, project: str) -> bool:
        """Whether a build uses a project's cache, or might, as it is not known whose it is."""
        runs = [run for run in self._runs.values() if not run.share_returned]
        return not self._containers_known or any(run.project in (project, "") for run in runs)

    def _clear_as_asked(self) -> None:
        """Clear the caches that an admin wants cleared, unless a build uses them."""
        about = "clearing caches, as an admin asked"
        try:
            for target in sorted(self._store.cleanups() - {PACKAGES}):
                try:
                    self._clear_one(target)
                    self._stuck.discard(target)
                    self._told.pop(f"{about}: {target}", None)
                except Exception as error:  # the others may still go
                    self._tell(f"{about}: {target}", error)
                    self._stuck.add(target)
                    self._wake.set()  # to say so
            self._told.pop(about, None)
        except Exception as error:
            self._tell(about, error)

    def _clear_one(self, target: str) -> None:
        project = project_of(target)
        with self._lock:
            if self._closed.is_set():
                return
            if project in cache_names(self._folders.caches):
                if self._may_be_used(project):
                    return
                try:
                    self._move_cache_away(project)
                except OSError as error:
                    if error.errno not in LASTING:
                        raise
                    self._give_up(target, error)
            self._store.forget_cleanup(target)
        self._wake.set()

    def _give_up(self, target: str, error: OSError) -> None:
        """Note that a cleanup can never work, which is then to be forgotten.

        Else the builds of the project would wait for ever, and nobody could take it back.
        """
        project = project_of(target)
        whose = "of all projects" if project is None else f"of project {project}"
        reason = f"the server cannot clear the package cache {whose}, as its folder cannot be moved"
        self._given_up[target] = f"{reason}: {error.strerror}. Is a disk or folder mounted there?"
        logger.warning("%s", self._given_up[target])

    def _clear_unused(self) -> None:
        """Clear the caches that no build has used for long."""
        about = "clearing caches that are not used"
        try:
            for project in sorted(self._store.cache_uses()):
                try:
                    self._clear_if_unused(project)
                    self._told.pop(f"{about}: {project}", None)
                except Exception as error:  # the others may still go
                    self._tell(f"{about}: {project}", error)
            self._told.pop(about, None)
        except Exception as error:
            self._tell(about, error)

    def _clear_if_unused(self, project: str) -> None:
        days = self._config.cache_keep_days
        with self._lock:
            last_used = self._store.cache_uses().get(project)  # now that no build can begin or end
            if self._closed.is_set() or last_used is None or self._may_be_used(project):
                return
            if last_used > self._now() - timedelta(days=days):
                return
            if project not in cache_names(self._folders.caches):
                return self._store.forget_cache_use(project)
            self._move_cache_away(project)
        logger.info(
            "the package cache of project %s was not used for %d days: cleared it", project, days
        )

    def _measure_packages(self) -> bool:
        """Measure the cache that all projects share. False if something more urgent came up."""
        if self._config.packages_limit is None:
            return True
        emptied = self._packages_emptied
        size = disk_use(
            self._folders.packages, lambda: self._closed.is_set() or self._cache_wake.is_set()
        )
        with self._lock:
            if size is None or emptied != self._packages_emptied:
                return False
            self._sizes[PACKAGES] = size
        return True

    # The package cache that all projects share

    def _look_after_packages(self) -> None:
        about = "the package cache"
        broken_since = None  # for how long it runs and does not work
        broken_looks = 0  # how many have found that, as a single one can take minutes
        while not self._closed.is_set():
            self._packages_wake.clear()
            began = time.monotonic()
            works = clearing = False
            broken_since = broken_since or began
            # Never while a build uses it, as it may only have much to do.
            long = broken_looks >= 2 and began - broken_since > self._timing.packages_anew
            anew = long and not self._packages_used()
            try:
                clearing = PACKAGES in self._store.cleanups()
                if clearing:
                    clearing = not self._clear_packages()
                self._folders.prepare_packages()
                # Nobody may sign in from its network, so that has to be known before a build is
                # on it.
                healthy = self._runner.ensure_packages(anew=anew)
                if anew:
                    logger.warning("the package cache did not work for minutes, so it is made anew")
                broken_looks += 1
                if healthy or anew:
                    broken_since, broken_looks = None, 0
                works = healthy and self._look_at_network()
                self._told.pop(about, None)
            except Exception as error:  # which says nothing about the cache itself
                broken_since, broken_looks = None, 0
                self._tell(about, error)
            if works and not clearing:  # or there would always be a build that uses it
                self._packages_worked = began
                with self._lock:
                    for run in self._runs.values():  # one may be waiting for this
                        run.worker_wake.set()
            look = self._timing.packages_look
            self._packages_wake.wait(min(look, self._timing.retry) if clearing else look)

    def _clear_packages(self) -> bool:
        """Empty the cache, as an admin asked. False as long as a build uses it."""
        with self._lock:
            self._packages_worked = None  # so that no other build begins to
            runs = [run for run in self._runs.values() if not run.share_returned]
            if not self._containers_known or any(run.packages for run in runs):
                return False
        self._runner.stop_packages()  # as it knows what is in its folder
        self._empty_packages()
        return True

    def _empty_packages(self) -> None:
        """Once the container is gone."""
        doomed = self._folders.trash / f"packages-{time.time_ns()}"
        with self._lock:
            self._check_open()
            try:
                self._folders.packages.rename(doomed)
            except OSError as error:
                if error.errno in LASTING:
                    self._give_up(PACKAGES, error)
                    return self._store.forget_cleanup(PACKAGES)
                if self._folders.packages.exists():
                    raise
            self._packages_emptied += 1
            self._sizes.pop(PACKAGES, None)
            self._spawn("trash of the package cache", delete, doomed)
            self._store.forget_cleanup(PACKAGES)
        self._cache_wake.set()

    def _packages_used(self) -> bool:
        """Whether a build that runs uses the package cache."""
        with self._lock:
            runs = [run for run in self._runs.values() if not run.share_returned]
            return any(run.packages for run in runs)

    def _remove_packages(self) -> None:
        """Remove what is left of a cache that is switched off now, once no build uses it."""
        about = "removing the package cache, which is switched off"
        while not self._closed.is_set():
            if not self._packages_used():
                try:
                    self._runner.stop_packages()
                    if PACKAGES in self._store.cleanups():  # from before it was switched off
                        self._empty_packages()
                    self._told.pop(about, None)
                    return
                except Exception as error:
                    self._tell(about, error)
            self._closed.wait(self._timing.retry)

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
        with self._lock:
            self._network_looks += 1
            look = self._network_looks
        try:
            network = self._runner.network()
        except Exception as error:  # the rest of the sweep does not need it
            self._tell(about, error)
            return False
        self._told.pop(about, None)
        with self._lock:
            if look < self._network_known:  # another thread began later and was faster
                return True
            self._network_known = look
            was_open = self.build_network is not None and self.build_network.open_between_builds
            self.build_network = network
        if network.open_between_builds and not was_open:
            logger.warning(
                "builds can reach each other on the network %s, as block_home_network is false: "
                "see docs/unraid.md",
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


def _first_to_go(zips: list[Zip], now: datetime) -> Zip:
    """The zips are in the order of their age."""
    for zip_ in zips:
        if zip_.reason or zip_.expires_at <= now:
            return zip_
    sizes = Counter()
    for zip_ in zips:
        sizes[zip_.user_id] += zip_.size
    most = max(sizes.values())
    return next(zip_ for zip_ in zips if sizes[zip_.user_id] == most)


def _waiting_for(builds: int) -> str:
    """The number is the build's place in the queue: so many have to make room, or to start."""
    plural = "" if builds == 1 else "s"
    return f"waiting for {builds} build{plural} ahead or free CPU and memory"

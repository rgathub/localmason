"""Stand-ins for the parts of the server that need what tests do not have."""

import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

from localmason.server.config import Project
from localmason.server.runner import (
    BuildNetwork,
    Runner,
    RunnerError,
    StepResult,
    container_options,
)
from localmason.server.storage import ImageKept, ImageList, kept_because
from localmason.source import Entry, SourceError, tree_id

PATIENCE = 30  # seconds: a test that forgets to release a step fails and does not hang
STOPPED = 143  # the exit code of a command ended by the stop signal
CONFIG = SimpleNamespace(instance="", host_data_dir="/data", network="bridge")


@dataclass(frozen=True)
class Started:
    build_id: int
    step: int
    project: Project
    command: tuple[str, ...]
    packages: bool = False


@dataclass(frozen=True)
class _Script:
    output: tuple[bytes, ...] = ()
    exit_code: int = 0
    oom: bool = False
    block: bool = False
    broken_output: bool = False


@dataclass
class _Container:
    output: tuple[bytes, ...]
    exit_code: int
    oom: bool
    broken_output: bool = False
    exited: threading.Event = field(default_factory=threading.Event)
    finished_at: datetime | None = None
    removed: bool = False

    def exit(self, when: datetime) -> None:
        if not self.exited.is_set():
            self.finished_at = when
            self.exited.set()


class FakeRunner(Runner):
    """A Runner without Docker.

    A step exits at once with no output and code 0 unless script() says otherwise. Its
    containers stay until removed, so an engine made anew with the same FakeRunner finds them,
    as after a server restart. Add the name of a method to `failing` to make it raise
    RunnerError, or "healthy" to make it unhealthy.
    """

    def __init__(self, clock: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self.clock = clock  # for when steps finish
        self.started: list[Started] = []
        self.failing: set[str] = set()
        self.build_network = BuildNetwork(("172.30.0.0/16",), open_between_builds=False)
        self.looks: list[BuildNetwork] = []  # what each call of network() found
        self.cache_works = True  # what ensure_packages() says
        self.cache_looks = 0  # the calls of it
        self.cache_anew = 0  # those that were to make it anew
        self.cache_stops = 0  # the calls of stop_packages() that did not fail
        self.image_list = ImageList((), other_server=False, own="sha256:" + "f" * 64)
        self.kept: dict[str, str] = {}  # why delete_image() refuses, by the ID of an image
        self.deleting = threading.Event()  # set once delete_image() has begun
        self.may_delete = threading.Event()  # which waits for this
        self.may_delete.set()
        self._scripts: dict[tuple[int, int], _Script] = {}
        self._containers: dict[tuple[int, int], _Container] = {}
        self._known: set[tuple[int, int]] = set()  # also those that were removed

    def script(
        self,
        build_id: int,
        step: int,
        *,
        output: Sequence[bytes] = (),
        exit_code: int = 0,
        oom: bool = False,
        block: bool = False,
        broken_output: bool = False,
    ) -> None:
        """What a step does when started. A blocked step gives its output and then runs on
        until released, stopped or removed. Broken output raises RunnerError at its end."""
        self._scripts[build_id, step] = _Script(tuple(output), exit_code, oom, block, broken_output)

    def leftover(
        self,
        build_id: int,
        step: int,
        *,
        output: Sequence[bytes] = (),
        exit_code: int = 0,
        oom: bool = False,
        running: bool = False,
    ) -> None:
        """A container that was started before the server restarted."""
        container = _Container(tuple(output), exit_code, oom)
        if not running:
            container.exit(self.clock())
        self._containers[build_id, step] = container
        self._known.add((build_id, step))

    def release(self, build_id: int, step: int) -> None:
        """Let a blocked step exit, with the code of its script, once it has been started."""
        deadline = time.monotonic() + PATIENCE
        while (build_id, step) not in self._known and time.monotonic() < deadline:
            time.sleep(0.005)
        self._containers[build_id, step].exit(self.clock())

    def _check(self, method: str) -> None:
        if method in self.failing:
            raise RunnerError(f"the fake was told to fail: {method}")

    def _container(self, build_id: int, step: int) -> _Container:
        try:
            return self._containers[build_id, step]
        except KeyError:
            raise RunnerError(f"there is no container for build {build_id} step {step}") from None

    def _of(self, build_id: int) -> list[tuple[int, int]]:
        return [key for key in list(self._containers) if key[0] == build_id]

    def _until_exit(self, container: _Container) -> None:
        if not container.exited.wait(PATIENCE):
            raise AssertionError("a blocked step was never released")

    def start(
        self,
        build_id: int,
        step: int,
        project: Project,
        command: Sequence[str],
        *,
        packages: bool = False,
        check: Callable[[], object] = lambda: None,
    ) -> None:
        self._check("start")
        # For what it refuses.
        container_options(CONFIG, project, build_id, step, command, packages=packages)
        check()
        script = self._scripts.get((build_id, step), _Script())
        container = _Container(script.output, script.exit_code, script.oom, script.broken_output)
        if not script.block:
            container.exit(self.clock())
        if old := self._containers.get((build_id, step)):
            self._remove(old)
        self._containers[build_id, step] = container
        self._known.add((build_id, step))
        self.started.append(Started(build_id, step, project, tuple(command), packages))

    def find(self, build_id: int, step: int) -> Literal["running", "exited"] | None:
        self._check("find")
        container = self._containers.get((build_id, step))
        if container is None:
            return None
        return "exited" if container.exited.is_set() else "running"

    def output(self, build_id: int, step: int) -> Iterator[bytes]:
        self._check("output")
        container = self._container(build_id, step)
        yield from container.output
        if container.broken_output:
            raise RunnerError("the fake was told to break the output")
        self._until_exit(container)

    def wait(self, build_id: int, step: int) -> StepResult:
        self._check("wait")
        container = self._container(build_id, step)
        self._until_exit(container)
        if container.removed:
            raise RunnerError(f"the container of build {build_id} step {step} was removed")
        return StepResult(container.exit_code, container.oom, container.finished_at)

    def stop(self, build_id: int) -> None:
        self._check("stop")
        for key in self._of(build_id):
            container = self._containers[key]
            if not container.exited.is_set():
                container.exit_code = STOPPED
                container.exit(self.clock())

    def _remove(self, container: _Container) -> None:
        container.removed = True
        container.exit(self.clock())

    def remove(self, build_id: int) -> None:
        self._check("remove")
        for key in self._of(build_id):
            self._remove(self._containers.pop(key))

    def remove_before(self, build_id: int, step: int) -> None:
        self._check("remove_before")
        for key in self._of(build_id):
            if key[1] < step and (container := self._containers.pop(key, None)):
                self._remove(container)

    def labelled(self) -> set[int]:
        self._check("labelled")
        return {build_id for build_id, _ in list(self._containers)}

    def healthy(self) -> bool:
        return "healthy" not in self.failing

    def network(self) -> BuildNetwork:
        self.looks.append(self.build_network)
        self._check("network")
        return self.build_network

    def ensure_packages(self, *, anew: bool = False) -> bool:
        self.cache_looks += 1
        self.cache_anew += anew
        self._check("ensure_packages")
        return self.cache_works

    def stop_packages(self) -> None:
        self._check("stop_packages")
        self.cache_stops += 1

    def images(self) -> ImageList:
        self._check("images")
        return self.image_list

    def delete_image(self, image_id: str, loaded: Callable = tuple) -> None:
        self.deleting.set()
        assert self.may_delete.wait(PATIENCE), "delete_image() was never let go on"
        self._check("delete_image")
        left = tuple(image for image in self.image_list.images if image.id != image_id)
        if len(left) == len(self.image_list.images):
            raise KeyError(image_id)
        if image_id in self.kept:
            raise ImageKept(self.kept[image_id])
        if reason := kept_because(self.image_list, {}, loaded())[image_id]:
            raise ImageKept(reason)
        self.image_list = replace(self.image_list, images=left)


class FakeGitHub:
    """A GitHub without a network. Set `block` to make fetches last until they are stopped."""

    def __init__(self, files: Sequence[Entry] = (), commit: str = "c" * 40):
        self.files = list(files)
        self.commit = commit
        self.block = False
        self.failure: str | None = None  # the message of a SourceError
        self.resolved: list[tuple[str, str]] = []
        self.fetching = threading.Event()

    def resolve(self, repo: str, ref: str) -> str:
        self.resolved.append((repo, ref))
        if self.failure:
            raise SourceError(self.failure)
        return self.commit

    def tree_of(self, repo: str, ref: str) -> str:
        self.resolve(repo, ref)  # the same question to GitHub
        return tree_id(self.files)

    def entries(
        self,
        repo: str,
        commit: str,
        scratch: Path,
        should_stop: Callable[[], bool] = lambda: False,
    ) -> Iterator[Entry]:
        work = scratch / "fetch-fake"
        work.mkdir(parents=True)
        (work / "pack").write_bytes(b"x" * 1000)
        try:
            self.fetching.set()
            while self.block:
                if should_stop():
                    raise SourceError("the fetch was stopped")
                threading.Event().wait(0.005)
            if self.failure:
                raise SourceError(self.failure)
            yield from self.files
        finally:
            (work / "pack").unlink()
            work.rmdir()

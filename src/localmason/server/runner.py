"""The only code that talks to Docker.

The socket is as powerful as root on the Docker host, where other containers run. So a build
is given nothing beyond its limits, and only containers that carry this server's labels are
read, stopped or removed.
"""

import logging
import struct
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Protocol

import docker
import requests
import urllib3
from docker.errors import APIError, DockerException, NotFound
from docker.types import CancellableStream, Mount

from localmason.server.config import GIB, Config, Project

USER = "64000:64000"  # not a user of Unraid, whose real users have IDs from 1000
PIDS_LIMIT = 2048
SHM_SIZE = GIB
CPU_SHARES = 256  # a quarter of the default, so that other containers come first
LOG_OPTIONS = {"max-size": "500m", "max-file": "1"}  # Docker's own copy of the output
CLIENT_TIMEOUT = 5 * 60  # seconds: this Docker can be slow
HEALTH_TIMEOUT = 2  # seconds, for each of the two calls of a health check
STOP_GRACE = 10  # seconds between asking a container to stop and killing it
FOLLOW_PAUSE = 0.2  # seconds before following again a log that may have ended too early
OOM_WAIT = 2  # seconds for Docker to tell that memory ran out: up to 0.15 were seen
NAME_WAIT = 30  # seconds for an old container of the same step to go: Docker's disk can be slow
MIN_CPUS = 0.01

INSTANCE_LABEL = "localmason.instance"
BUILD_LABEL = "localmason.build"
STEP_LABEL = "localmason.step"
BETWEEN_CONTAINERS = "com.docker.network.bridge.enable_icc"  # a network's option

DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
VENV_BIN = "/work/venv/bin"
BUILD_ENV = {
    "HOME": "/work/home",
    "PATH": f"{VENV_BIN}:{DEFAULT_PATH}",
    "PIP_CACHE_DIR": "/cache/pip",
    "npm_config_cache": "/cache/npm",
    "UV_CACHE_DIR": "/cache/uv",
}
# The SDK lets these through from its connection, besides its own exceptions.
DOCKER_ERRORS = (
    DockerException,
    requests.RequestException,
    urllib3.exceptions.HTTPError,
    OSError,
    struct.error,
)
# The options that are the container's own. The others limit it, as Docker's HostConfig.
OWN_OPTIONS = frozenset(
    (
        "image name labels entrypoint command working_dir environment user healthcheck "
        "use_config_proxy"
    ).split()
)

logger = logging.getLogger(__name__)


class RunnerError(Exception):
    """Docker could not do what was asked, or may not be asked to."""


@dataclass(frozen=True)
class StepResult:
    exit_code: int
    oom: bool
    # By the clock of the Docker host. None if Docker does not know. Two results are equal
    # whenever they came about.
    finished_at: datetime | None = field(default=None, compare=False)


@dataclass(frozen=True)
class BuildNetwork:
    """The Docker network that the containers of builds are on."""

    subnets: tuple[str, ...]
    open_between_builds: bool  # whether they can connect to each other


class Runner(Protocol):
    """Runs each step of a build in a container of its own."""

    def start(self, build_id: int, step: int, project: Project, command: Sequence[str]) -> None: ...

    def find(self, build_id: int, step: int) -> Literal["running", "exited"] | None: ...

    def output(self, build_id: int, step: int) -> Iterator[bytes]:
        """The output from the beginning, ending when the container exits or is removed.

        These are the bytes of Docker's json-file log, which has U+FFFD in place of what was
        not UTF-8.
        """
        ...

    def wait(self, build_id: int, step: int) -> StepResult:
        """Wait, without any time limit, for the container to exit."""
        ...

    def stop(self, build_id: int) -> None:
        """Ask the build's containers to stop, and kill them after 10 seconds."""
        ...

    def remove(self, build_id: int) -> None:
        """Remove the build's containers. Docker may still be busy with it on return: they are
        gone once labelled() leaves the build out."""
        ...

    def remove_before(self, build_id: int, step: int) -> None:
        """Remove the containers of the build's steps before this one, as remove() does with all."""
        ...

    def labelled(self) -> set[int]:
        """The builds that have containers."""
        ...

    def healthy(self) -> bool: ...

    def network(self) -> BuildNetwork:
        """The network that new builds are given, as it is now."""
        ...


def container_options(
    config: Config, project: Project, build_id: int, step: int, command: Sequence[str]
) -> dict:
    """The arguments to create the container of one step. All that it is allowed is here."""
    # Docker reads a zero as no limit. The first test is written to refuse NaN, too.
    if not project.cpus >= MIN_CPUS or project.memory <= 0:
        raise RunnerError(
            f"project {project.name}: it needs at least {MIN_CPUS} CPUs and some memory"
        )
    if not command or not command[0]:  # or the image's own entrypoint would apply
        raise RunnerError("the command names no program to run")
    for name in project.env:
        # npm reads its variables in any case.
        if name in BUILD_ENV or name.lower() == "npm_config_cache":
            raise RunnerError(
                f"project {project.name}: its env may not set {name}, which LocalMason sets"
            )
    name = f"localmason-build-{build_id}-{step}"
    if config.instance:
        name += f"-{config.instance}"
    host = config.host_data_dir.rstrip("/\\")
    return {
        "image": project.image,
        "name": name,
        "labels": {
            INSTANCE_LABEL: config.instance,
            BUILD_LABEL: str(build_id),
            STEP_LABEL: str(step),
        },
        "entrypoint": [command[0]],
        "command": list(command[1:]),
        "working_dir": "/work/src",
        "environment": {**project.env, **BUILD_ENV},
        "user": USER,
        "nano_cpus": round(project.cpus * 1e9),
        "cpu_shares": CPU_SHARES,
        "mem_limit": project.memory,
        "memswap_limit": project.memory,  # memory and swap together, so no swap
        "pids_limit": PIDS_LIMIT,
        "shm_size": SHM_SIZE,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges"],
        "read_only": True,
        "init": True,
        "tmpfs": {"/tmp": "size=2g,mode=1777,exec"},
        # Unlike a volume binding, a mount fails if its source is missing.
        "mounts": [
            Mount("/work", f"{host}/workspaces/{build_id}", type="bind"),
            Mount("/cache", f"{host}/cache/{project.name}", type="bind"),
        ],
        "network_mode": config.network,
        "healthcheck": {"test": ["NONE"]},
        "log_config": {"type": "json-file", "config": dict(LOG_OPTIONS)},
        "use_config_proxy": False,  # or the SDK would pass on proxy settings of the server's
    }


@contextmanager
def _docker(doing: str) -> Iterator[None]:
    try:
        yield
    except DOCKER_ERRORS as error:
        raise RunnerError(f"Docker could not {doing}: {error}") from error


def _finish_time(text: str) -> datetime | None:
    if text.startswith("0001-01-01"):  # Go's zero time, for a container that never finished
        return None
    try:
        return datetime.fromisoformat(text)  # which drops what is below a microsecond
    except ValueError as error:
        raise RunnerError(f"Docker gave an unusable finish time: {text!r}") from error


def _close(stream: CancellableStream) -> None:
    """Close a stream of the SDK's and the reply under it, without reading what is left."""
    # The SDK's close() only shuts the socket, and fails after the last of the reply.
    with suppress(*DOCKER_ERRORS, AttributeError):
        stream.close()
    # The SDK ties the reply into a reference cycle. Left open, it is closed by the garbage
    # collector, which may close its reader first and then fail to close the reply.
    with suppress(*DOCKER_ERRORS):
        stream._response.close()


class DockerRunner(Runner):
    def __init__(self, config: Config):
        self._config = config
        self._connection: docker.DockerClient | None = None
        self._connecting = threading.Lock()

    def _client(self) -> docker.DockerClient:
        """Connected on first use, so that the server can start while Docker is down."""
        with self._connecting:
            if self._connection is None:
                self._connection = docker.from_env(timeout=CLIENT_TIMEOUT)
            return self._connection

    def start(self, build_id: int, step: int, project: Project, command: Sequence[str]) -> None:
        options = container_options(self._config, project, build_id, step, command)
        with _docker(f"start step {step} of build {build_id}"):
            path = self._image_path(project)
            options["environment"]["PATH"] = f"{VENV_BIN}:{path}"
            old = self._containers(build_id, step)
            for container in old:
                self._delete(container["Id"])
            try:
                container_id = self._create(options, build_id, step, replacing=bool(old))
                self._client().api.start(container_id)
            except (RunnerError, *DOCKER_ERRORS):
                # By label, as Docker may have made it although its reply was lost.
                with suppress(*DOCKER_ERRORS):
                    for container in self._containers(build_id, step):
                        self._delete(container["Id"])
                raise

    def _create(self, options: dict, build_id: int, step: int, replacing: bool) -> str:
        """Create the container, waiting for its name if the step's old one still has it."""
        api = self._client().api
        own = {name: value for name, value in options.items() if name in OWN_OPTIONS}
        limits = {name: value for name, value in options.items() if name not in OWN_OPTIONS}
        deadline = time.monotonic() + NAME_WAIT
        while True:
            try:
                created = api.create_container(**own, host_config=api.create_host_config(**limits))
                break
            except APIError as error:
                if error.status_code != 409:
                    raise
                # The old one may go between the refusal and this look: then try once more.
                was_there, replacing = replacing, bool(self._containers(build_id, step))
                if not (was_there or replacing):
                    raise RunnerError(
                        f"cannot create the container {options['name']}: one that is not this "
                        f"build step's has that name, and is left alone ({error.explanation})"
                    ) from error
                if time.monotonic() > deadline:
                    raise RunnerError(
                        f"cannot create the container {options['name']}: "
                        "the old one of that name is still being removed"
                    ) from error
            time.sleep(FOLLOW_PAUSE)
        for warning in created.get("Warnings") or []:
            logger.warning("Docker, on creating step %s of build %s: %s", step, build_id, warning)
        return created["Id"]

    def _image_path(self, project: Project) -> str:
        """The PATH of the project's image, which must be here already and have no volumes."""
        try:
            image = self._client().api.inspect_image(project.image)
        except NotFound as error:
            raise RunnerError(
                f"project {project.name}: its image {project.image} is not on this server. "
                "LocalMason never pulls images: build or load it first."
            ) from error
        settings = image.get("Config") or {}
        # Docker would give each a writable folder on its own disk, which nothing limits.
        if volumes := settings.get("Volumes"):
            raise RunnerError(
                f"project {project.name}: its image declares volumes ({', '.join(volumes)}), "
                "which would be outside the build's limits"
            )
        for variable in settings.get("Env") or []:
            name, _, value = variable.partition("=")
            if name == "PATH" and value:
                return value
        return DEFAULT_PATH

    def _containers(self, build_id: int | None = None, step: int | None = None) -> list[dict]:
        """This server's containers, of one build or one step of it if given."""
        labels = [f"{INSTANCE_LABEL}={self._config.instance}"]  # "" matches only an empty label
        for label, value in ((BUILD_LABEL, build_id), (STEP_LABEL, step)):
            labels.append(label if value is None else f"{label}={value}")
        return self._client().api.containers(all=True, filters={"label": labels})

    def _container(self, build_id: int, step: int) -> str:
        found = self._containers(build_id, step)
        if not found:
            raise RunnerError(f"there is no container for build {build_id} step {step}")
        return found[0]["Id"]

    def _state(self, container_id: str) -> dict:
        return self._client().api.inspect_container(container_id)["State"]

    def _delete(self, container_id: str) -> None:
        try:
            # v removes only the anonymous volumes of this container.
            self._client().api.remove_container(container_id, force=True, v=True)
        except NotFound:
            pass
        except APIError as error:
            if error.status_code != 409:  # it is being removed already
                raise

    def find(self, build_id: int, step: int) -> Literal["running", "exited"] | None:
        with _docker(f"look for build {build_id}"):
            for container in self._containers(build_id, step):
                match container["State"]:
                    case "running" | "paused" | "restarting":
                        return "running"
                    case "exited" | "dead":
                        return "exited"
                    # Any other never ran or is going away, so it has no result.
            return None

    def output(self, build_id: int, step: int) -> Iterator[bytes]:
        with _docker(f"read the output of build {build_id}"):
            container_id = self._container(build_id, step)
            sent = 0
            try:
                while True:
                    # The SDK ends the stream quietly if the connection breaks, too. So only a
                    # stream that was opened after the exit is known to hold everything.
                    exited = self._state(container_id)["Status"] not in ("running", "paused")
                    received = 0
                    stream = self._client().api.logs(container_id, stream=True, follow=True)
                    try:
                        for data in stream:
                            received += len(data)
                            if received > sent:
                                yield data[sent - received :]
                                sent = received
                    finally:
                        _close(stream)
                    if exited:
                        return
                    time.sleep(FOLLOW_PAUSE)
            except NotFound:  # removed meanwhile
                return
            except APIError as error:
                if error.status_code != 409 or not self._is_going(container_id):
                    raise

    def _is_going(self, container_id: str) -> bool:
        """Whether Docker is removing the container, or has, and so gives no logs of it."""
        try:
            return self._state(container_id)["Status"] in ("removing", "dead")
        except NotFound:
            return True

    def wait(self, build_id: int, step: int) -> StepResult:
        with _docker(f"wait for build {build_id}"):
            container_id = self._container(build_id, step)
            # Docker's wait would answer at once, and with exit code 0.
            if self._state(container_id)["Status"] == "created":
                raise RunnerError(f"the container of build {build_id} step {step} never started")
            # None is no time limit: the client's own would otherwise apply.
            result = self._client().api.wait(container_id, timeout=None)
            if message := (result.get("Error") or {}).get("Message"):
                raise RunnerError(f"Docker could not wait for build {build_id}: {message}")
            state = self._state(container_id)
            if result["StatusCode"] == 137 and not state["OOMKilled"]:
                state = self._with_late_oom(container_id, state)
            return StepResult(
                result["StatusCode"], state["OOMKilled"], _finish_time(state["FinishedAt"])
            )

    def _with_late_oom(self, container_id: str, state: dict) -> dict:
        """Docker learns that memory ran out apart from the exit, and sometimes after it.

        Asked over a connection of its own, which waits no longer than is left. If Docker fails,
        or the container is removed, the result itself is known all the same.
        """
        deadline = time.monotonic() + OOM_WAIT
        with (
            suppress(*DOCKER_ERRORS),
            closing(docker.from_env(timeout=OOM_WAIT)) as connection,
        ):
            while not state["OOMKilled"] and (left := deadline - time.monotonic()) > 0:
                connection.api.timeout = left
                state = connection.api.inspect_container(container_id)["State"]
                time.sleep(FOLLOW_PAUSE / 4)
        return state

    def _each(self, build_id: int, action: Callable[[str], None]) -> None:
        """Do it to every container of the build, and only then raise the first error."""
        failure = None
        for container in self._containers(build_id):
            try:
                action(container["Id"])
            except NotFound:
                pass
            except DOCKER_ERRORS as error:
                failure = failure or error
        if failure:
            raise failure

    def stop(self, build_id: int) -> None:
        with _docker(f"stop build {build_id}"):
            # The SDK adds the grace period to the client's timeout.
            self._each(build_id, lambda c: self._client().api.stop(c, timeout=STOP_GRACE))

    def remove(self, build_id: int) -> None:
        with _docker(f"remove the containers of build {build_id}"):
            self._each(build_id, self._delete)

    def remove_before(self, build_id: int, step: int) -> None:
        with _docker(f"remove the containers of build {build_id} before step {step}"):
            for container in self._containers(build_id):
                if int(container["Labels"][STEP_LABEL]) < step:
                    self._delete(container["Id"])

    def labelled(self) -> set[int]:
        with _docker("list the containers"):
            builds = (container["Labels"][BUILD_LABEL] for container in self._containers())
            return {int(build) for build in builds if build.isdecimal()}

    def healthy(self) -> bool:
        """Asked over a connection of its own, as the first one can keep the others waiting for
        minutes while Docker hangs."""
        try:
            with (
                _docker("answer"),
                closing(docker.from_env(timeout=HEALTH_TIMEOUT)) as connection,
            ):
                return connection.api.ping()
        except RunnerError:
            return False

    def network(self) -> BuildNetwork:
        name = self._config.network
        with _docker(f"look at the network {name}"):
            found = self._client().api.inspect_network(name)
        ranges = (found.get("IPAM") or {}).get("Config") or []
        return BuildNetwork(
            subnets=tuple(each["Subnet"] for each in ranges if each.get("Subnet")),
            open_between_builds=(found.get("Options") or {}).get(BETWEEN_CONTAINERS) != "false",
        )

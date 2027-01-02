"""The only code that talks to Docker.

The socket is as powerful as root on the Docker host, where other containers run. So a build
is given nothing beyond its limits, and only containers that carry this server's labels are
stopped or removed. Images are deleted only if they are LocalMason's own and nothing needs them, and
never with force, so that Docker refuses what it knows to be in use.

If builds are kept out of the home network, the steps of a build share the network of its helper, a
container that does nothing else. Before the first of them starts, another container sets the rules
in there, and ends. It alone has the right to, so that no step can change them.

The package cache is one more container, which goes on without builds. It and the helpers of the
builds that use it share a network that leads nowhere else. Such a build has a helper and rules in
any case, as the rules also keep the builds on that network apart.
"""

import hashlib
import ipaddress
import json
import logging
import re
import socket
import struct
import threading
import time
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from typing import Literal, Protocol

import docker
import requests
import urllib3
from docker.errors import APIError, DockerException, NotFound
from docker.types import CancellableStream, Mount

from localmason.server.config import (
    GIB,
    MIB,
    PACKAGES_CPUS,
    PACKAGES_HOST,
    PACKAGES_LIMIT_NAME,
    PACKAGES_MEMORY,
    PACKAGES_PORTS,
    Config,
    Project,
)
from localmason.server.netrules import Plan
from localmason.server.storage import Image, ImageKept, ImageList, kept_because

USER = "64000:64000"  # not a user of Unraid, whose real users have IDs from 1000
PACKAGES_USER = "64001:64001"  # the package cache, whose files no build may change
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
RULES_TIMEOUT = 60  # seconds for the rules of a build's network: up to 9 were seen

INSTANCE_LABEL = "localmason.instance"
BUILD_LABEL = "localmason.build"
STEP_LABEL = "localmason.step"
ROLE_LABEL = "localmason.role"  # instead of a step: what else a container does for a build
NETWORK_ROLE = "network"  # a helper, which holds the build's network
RULES_ROLE = "rules"  # sets the rules in there
PACKAGES_ROLE = "packages"  # the package cache, which belongs to no build
SETTINGS_LABEL = "localmason.settings"  # a hash of what the package cache was made with
IMAGE_LABEL = "localmason.image"  # which of LocalMason's images it is: "server" for its own
# A name of an image of LocalMason's own. One with a "/" is from a registry or somebody's there.
OWN_IMAGE_NAME = re.compile(r"(localmason(?:-[^/:@]+)?)(?:[:@][^/]*)?")
SERVER_PROGRAM = "localmason.server.app"  # in the command of each server's container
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
# For a build that uses the package cache. There is nothing for uv: "uv sync --locked" refuses
# another index than the one in the lock file.
PACKAGES_ENV = {
    "PIP_INDEX_URL": f"http://{PACKAGES_HOST}:{PACKAGES_PORTS['pypi']}/simple/",
    "PIP_TRUSTED_HOST": PACKAGES_HOST,
}
# http.client, unlike urllib, takes no notice of proxy settings.
PACKAGES_HEALTH = (
    "import http.client, sys; "
    f"c = http.client.HTTPConnection('127.0.0.1', {PACKAGES_PORTS['pypi']}, timeout=4); "
    "c.request('GET', '/health'); sys.exit(c.getresponse().status != 200)"
)
SECOND = 10**9  # nanoseconds, as Docker counts
# The SDK lets these through from its connection, besides its own exceptions.
DOCKER_ERRORS = (
    DockerException,
    requests.RequestException,
    urllib3.exceptions.HTTPError,
    OSError,
    struct.error,
)
# Those for an answer that does not come, or not to its end.
LOST_CONNECTION = (
    requests.Timeout,
    requests.ConnectionError,
    requests.exceptions.ChunkedEncodingError,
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
    """Where the containers of builds are: the network from the configuration, and the one of the
    package cache if there is one."""

    subnets: tuple[str, ...]
    open_between_builds: bool  # whether they can connect to each other


class Runner(Protocol):
    """Runs each step of a build in a container of its own."""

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
        """Start a step. Whether it uses the package cache is the same for all steps of a build.

        Its network may take seconds to set up. So check is called after that, and can raise an
        exception of its own if the step should not start any more.
        """
        ...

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
        """Ask the build's steps to stop, and kill them after 10 seconds."""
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

    def ensure_packages(self, *, anew: bool = False) -> bool:
        """Start the package cache unless it runs, and say whether builds can use it now.

        One that runs and is not healthy is left alone, unless it is to be made anew. Not for two
        threads at once.
        """
        ...

    def stop_packages(self) -> None:
        """Remove the package cache and its network, but not what it has stored.

        Raises RunnerError as long as a build is on that network.
        """
        ...

    def images(self) -> ImageList:
        """LocalMason's own images, and what else decides whether one may go."""
        ...

    def delete_image(
        self, image_id: str, loaded: Callable[[], Collection[str] | None] = tuple
    ) -> None:
        """Delete one of LocalMason's own images, after looking again whether it may go.

        loaded is for another process than the server, and is asked right before: see
        kept_because().

        Raises KeyError if there is none of this ID, and ImageKept if it has to stay. If Docker
        itself refuses, which is ImageKept too, the image may have lost all its names but one.
        """
        ...


def _name(config: Config, build_id: int, what: str | int) -> str:
    name = f"localmason-build-{build_id}-{what}"
    return f"{name}-{config.instance}" if config.instance else name


def _packages_name(config: Config) -> str:
    """Of the package cache, and of its network. Builds know it as PACKAGES_HOST instead."""
    return f"localmason-packages-{config.instance}" if config.instance else "localmason-packages"


def container_options(
    config: Config,
    project: Project,
    build_id: int,
    step: int,
    command: Sequence[str],
    *,
    packages: bool = False,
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
    environment = {**(PACKAGES_ENV if packages else {}), **project.env, **BUILD_ENV}
    if packages and environment["PIP_INDEX_URL"] == PACKAGES_ENV["PIP_INDEX_URL"]:
        # Or a project that names only hosts of its own would take that of the cache away.
        trusted = environment["PIP_TRUSTED_HOST"].split()
        environment["PIP_TRUSTED_HOST"] = " ".join(dict.fromkeys([*trusted, PACKAGES_HOST]))
    host = config.host_data_dir.rstrip("/\\")
    return {
        "image": project.image,
        "name": _name(config, build_id, step),
        "labels": {
            INSTANCE_LABEL: config.instance,
            BUILD_LABEL: str(build_id),
            STEP_LABEL: str(step),
        },
        "entrypoint": [command[0]],
        "command": list(command[1:]),
        "working_dir": "/work/src",
        "environment": environment,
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


def _role_options(config: Config, image: str, role: str, build_id: int | None = None) -> dict:
    """What the containers of the server's own image have in common."""
    labels = {INSTANCE_LABEL: config.instance, ROLE_LABEL: role}
    if build_id is not None:
        labels[BUILD_LABEL] = str(build_id)
    return {
        "image": image,
        "labels": labels,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges"],
        "read_only": True,
        "healthcheck": {"test": ["NONE"]},
        "log_config": {"type": "json-file", "config": dict(LOG_OPTIONS)},
        "use_config_proxy": False,
    }


def helper_options(config: Config, image: str, build_id: int) -> dict:
    """The arguments to create a build's helper.

    It has no restart policy, as it would come back with a new network that has no rules.
    """
    return _role_options(config, image, NETWORK_ROLE, build_id) | {
        "name": _name(config, build_id, "net"),
        "entrypoint": ["sleep"],
        "command": ["infinity"],
        "user": USER,
        "nano_cpus": round(0.05 * 1e9),
        "cpu_shares": CPU_SHARES,
        "mem_limit": 32 * MIB,
        "memswap_limit": 32 * MIB,
        "pids_limit": 16,
        "init": True,
        "network_mode": config.network,
    }


def rules_options(
    config: Config,
    image: str,
    build_id: int,
    helper: str,
    packages: Sequence[str] = (),
    hosts: Sequence[str] = (),
) -> dict:
    """The arguments to create what sets the rules in a helper's network.

    packages are the subnets of the package cache, for a build that uses it, and hosts the
    addresses that this machine has there.
    """
    plan = Plan(
        block=config.block_home_network,
        packages=tuple(subnet for subnet in packages if ":" not in subnet),  # IPv6 is closed
        hosts=tuple(hosts),
        ports=tuple(PACKAGES_PORTS.values()) if packages else (),
        allow=config.allow,
    )
    return _role_options(config, image, RULES_ROLE, build_id) | {
        "name": _name(config, build_id, "rules"),
        "entrypoint": ["python"],
        "command": ["-m", "localmason.server.netrules", plan.to_json()],
        "user": "0:0",
        "cap_add": ["NET_ADMIN"],
        "nano_cpus": round(0.5 * 1e9),
        "mem_limit": 128 * MIB,
        "memswap_limit": 128 * MIB,
        "tmpfs": {"/tmp": "size=1m", "/run": "size=1m"},  # iptables has its lock in /run
        "network_mode": f"container:{helper}",
    }


def packages_options(config: Config, image: str) -> dict:
    """The arguments to create the package cache, which builds that nobody trusts talk to.

    All that it gets of this server is the folder that it fills.
    """
    host = config.host_data_dir.rstrip("/\\")
    options = _role_options(config, image, PACKAGES_ROLE) | {
        "name": _packages_name(config),
        "entrypoint": ["python"],
        "command": ["-m", "localmason.server.packages"],
        "environment": {PACKAGES_LIMIT_NAME: str(config.packages_limit)},
        "user": PACKAGES_USER,
        "nano_cpus": round(PACKAGES_CPUS * 1e9),
        "cpu_shares": CPU_SHARES,
        "mem_limit": PACKAGES_MEMORY,
        "memswap_limit": PACKAGES_MEMORY,
        "pids_limit": 256,
        "init": True,
        "tmpfs": {"/tmp": "size=64m"},
        "mounts": [Mount("/packages", f"{host}/packages", type="bind")],
        "network_mode": config.network,
        "restart_policy": {"Name": "unless-stopped"},
        "healthcheck": {
            "test": ["CMD", "python", "-c", PACKAGES_HEALTH],
            "interval": 5 * SECOND,
            "timeout": 5 * SECOND,
            "retries": 3,
        },
        "log_config": {"type": "json-file", "config": {"max-size": "10m", "max-file": "3"}},
    }
    settings = json.dumps([options, PACKAGES_HOST], sort_keys=True)
    options["labels"][SETTINGS_LABEL] = hashlib.sha256(settings.encode()).hexdigest()
    return options


def _subnets(network: dict) -> tuple[str, ...]:
    ranges = (network.get("IPAM") or {}).get("Config") or []
    return tuple(each["Subnet"] for each in ranges if each.get("Subnet"))


def _hosts(network: dict) -> tuple[str, ...]:
    """The IPv4 addresses of this machine on a bridge network, which are its gateways.

    Raises RunnerError if Docker does not tell them all. A build could then reach the machine on
    the ports of the package cache. The rules cannot name the one address of the cache instead, as
    it may get another while a build runs, when Docker restarts it or it is replaced.
    """
    hosts = []
    for each in (network.get("IPAM") or {}).get("Config") or []:
        if ":" in (each.get("Subnet") or ""):  # IPv6 is closed
            continue
        gateway = (each.get("Gateway") or "").partition("/")[0]
        try:
            hosts.append(str(ipaddress.IPv4Address(gateway)))
        except ValueError:
            hosts.clear()
            break
    if not hosts:
        raise RunnerError(
            f"Docker does not tell the address of this machine on the network {network['Name']}, "
            "which builds must not reach"
        )
    return tuple(hosts)


def _names(image: dict) -> tuple[str, ...]:
    """The names of an image that Docker has listed: with tags, or else those it was pulled by."""
    for key in ("RepoTags", "RepoDigests"):
        if names := [name for name in image.get(key) or [] if not name.startswith("<none>")]:
            return tuple(names)
    return ()


def _label(described: dict) -> str | None:
    """Which of LocalMason's images an image, or that of a container, says it is."""
    return (described.get("Labels") or {}).get(IMAGE_LABEL)


def _is_own(image: dict) -> bool:
    """Whether an image is LocalMason's by its label or name, and nobody else's.

    Whatever is built on an image for builds inherits its label. So one that somebody gave another
    name is taken for theirs. Nothing is built on the image of a server, which may be from a
    registry.
    """
    label, names = _label(image), _names(image)
    if label == "server":
        return True
    return bool(label or names) and all(OWN_IMAGE_NAME.fullmatch(name) for name in names)


def _image(image: dict, used: set[str]) -> Image:
    names, kind = _names(image), _label(image)
    if kind not in ("server", "build"):
        # A server from before there was the label is known by its name.
        found = [OWN_IMAGE_NAME.fullmatch(name) for name in names]
        kind = "server" if any(each and each[1] == "localmason" for each in found) else None
    return Image(
        id=image["Id"],
        names=names,
        size=image["Size"],
        created_at=datetime.fromtimestamp(image["Created"], UTC),
        kind=kind,
        used=not used.isdisjoint((image["Id"], *names)),
    )


@contextmanager
def _docker(doing: str) -> Iterator[None]:
    try:
        yield
    except DOCKER_ERRORS as error:
        raise RunnerError(f"Docker could not {doing}: {error}") from error


def _took_too_long(error: requests.RequestException) -> bool:
    """Whether Docker gave no answer in time, also if it had begun one, as it does for a wait."""
    cause = error.args[0] if error.args else None
    return isinstance(error, requests.ReadTimeout) or isinstance(
        cause, urllib3.exceptions.ReadTimeoutError
    )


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
        self._own: tuple[str, str] | None = None  # the IDs of its container and that one's image
        # The helpers whose rules this server has set, by ID, with when they had started: one that
        # somebody restarts keeps its ID and loses its rules.
        self._with_rules: dict[str, str] = {}

    def _client(self) -> docker.DockerClient:
        """Connected on first use, so that the server can start while Docker is down."""
        with self._connecting:
            if self._connection is None:
                self._connection = docker.from_env(timeout=CLIENT_TIMEOUT)
            return self._connection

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
        options = container_options(
            self._config, project, build_id, step, command, packages=packages
        )
        with _docker(f"start step {step} of build {build_id}"):
            path = self._image_path(project)
            options["environment"]["PATH"] = f"{VENV_BIN}:{path}"
            old = self._containers(build_id, step)
            for container in old:
                self._delete(container["Id"])
            helper = started = None
            if self._config.block_home_network or packages:
                helper, started = self._network_of(build_id, packages)
                options["network_mode"] = f"container:{helper}"
            check()
            try:
                self._run(options, lambda: self._containers(build_id, step), replacing=bool(old))
                # If the helper was restarted just before, the step is in its new network, which
                # has no rules. Later the step keeps the one that it has.
                if helper and self._state(helper)["StartedAt"] != started:
                    raise RunnerError(f"the network of build {build_id} was restarted")
            except (RunnerError, *DOCKER_ERRORS):
                # By label, as Docker may have made it although its reply was lost.
                with suppress(*DOCKER_ERRORS):
                    for container in self._containers(build_id, step):
                        self._delete(container["Id"])
                raise

    def _run(
        self,
        options: dict,
        same: Callable[[], list[dict]],
        replacing: bool,
        join: dict | None = None,
        alias: str | None = None,
    ) -> str:
        """Create and start a container. The old ones that it replaces are listed by same().

        It can join a second network, where others may know it by an alias. That is done before it
        starts, so that one that runs is known to be there.
        """
        container_id = self._create(options, same, replacing)
        api = self._client().api
        if join:
            aliases = [alias] if alias else None
            api.connect_container_to_network(container_id, join["Id"], aliases=aliases)
        api.start(container_id)
        return container_id

    def _create(self, options: dict, same: Callable[[], list[dict]], replacing: bool) -> str:
        """Create a container, waiting for its name if the old one still has it."""
        api = self._client().api
        name, build_id = options["name"], options["labels"].get(BUILD_LABEL)
        whose = "the package cache" if build_id is None else f"build {build_id}"
        own = {key: value for key, value in options.items() if key in OWN_OPTIONS}
        limits = {key: value for key, value in options.items() if key not in OWN_OPTIONS}
        deadline = time.monotonic() + NAME_WAIT
        while True:
            try:
                created = api.create_container(**own, host_config=api.create_host_config(**limits))
                break
            except APIError as error:
                if error.status_code != 409:
                    raise
                # The old one may go between the refusal and this look: then try once more.
                was_there, replacing = replacing, bool(same())
                if not (was_there or replacing):
                    raise RunnerError(
                        f"cannot create the container {name}: one that is not of {whose} "
                        f"has that name, and is left alone ({error.explanation})"
                    ) from error
                if time.monotonic() > deadline:
                    raise RunnerError(
                        f"cannot create the container {name}: "
                        "the old one of that name is still being removed"
                    ) from error
            time.sleep(FOLLOW_PAUSE)
        for warning in created.get("Warnings") or []:
            logger.warning("Docker, on creating %s for %s: %s", name, whose, warning)
        return created["Id"]

    def _network_of(self, build_id: int, packages: bool) -> tuple[str, str]:
        """The ID of the build's helper, which runs and has its rules, and when it started.

        Setting them takes seconds, so this server remembers which helpers have them. One that it
        does not know may be from a server that ended before it set them, and gets them again,
        which changes nothing if they are there.
        """
        try:
            shared = self._packages_network() if packages else None
            if packages and not shared:
                raise RunnerError("the network of the package cache is gone")
            subnets = _subnets(shared) if shared else ()
            hosts = _hosts(shared) if shared and self._config.block_home_network else ()
            helpers = self._with_role(build_id, NETWORK_ROLE)
            running = [helper["Id"] for helper in helpers if helper["State"] == "running"]
            if running:
                helper = running[0]
            else:
                options = helper_options(self._config, self.own_image(), build_id)
                helper = self._replace(helpers, options, join=shared)
            started = self._state(helper)["StartedAt"]
            if self._with_rules.get(helper) != started:
                self._set_rules(build_id, helper, subnets, hosts)
                self._with_rules[helper] = started
            return helper, started
        except (RunnerError, *DOCKER_ERRORS):
            # By label, as Docker may have made one although its reply was lost.
            with suppress(*DOCKER_ERRORS):
                for container in self._with_role(build_id):
                    self._delete(container["Id"])
            raise

    def _replace(self, old: list[dict], options: dict, **second_network) -> str:
        """Start a container that has a role, in place of the old ones."""
        for container in old:
            self._delete(container["Id"])
        labels = options["labels"]
        wanted = [(name, labels[name]) for name in (BUILD_LABEL, ROLE_LABEL) if name in labels]
        same = partial(self._list, *wanted)
        return self._run(options, same, replacing=bool(old), **second_network)

    def _set_rules(
        self, build_id: int, helper: str, packages: Sequence[str], hosts: Sequence[str]
    ) -> None:
        """Set the rules in a helper's network, or raise an error."""
        old = self._with_role(build_id, RULES_ROLE)
        options = rules_options(self._config, self.own_image(), build_id, helper, packages, hosts)
        container_id = self._replace(old, options)
        api = self._client().api
        try:
            result = api.wait(container_id, timeout=RULES_TIMEOUT)
        except LOST_CONNECTION as error:
            rules = f"the network rules of build {build_id}"
            if _took_too_long(error):
                what = f"{rules} were not set within {RULES_TIMEOUT} s"
            else:
                what = f"the connection to Docker was lost while {rules} were being set"
            raise RunnerError(f"{what}: {error}") from error
        code, trouble = result["StatusCode"], result.get("Error")
        if code or trouble:
            said = api.logs(container_id, tail=10).decode(errors="replace").split("\n")
            last = next((line.strip() for line in reversed(said) if line.strip()), None)
            reason = last or f"exit code {code}"
            raise RunnerError(f"no network rules for build {build_id}: {reason}")
        try:
            self._delete(container_id)
        except DOCKER_ERRORS as error:  # the rules are set, and it goes with the build
            logger.warning("build %s: could not remove what set its rules: %s", build_id, error)

    def own_image(self) -> str:
        """The ID of the image that this server runs, which has what a build's network needs."""
        if self._config.server_image:
            return self._config.server_image
        own = self._own_container()
        if own is None:
            raise RunnerError(
                "cannot tell which image this server runs: set server_image in the configuration"
            )
        return own[1]

    def _own_container(self) -> tuple[str, str] | None:
        """The IDs of the container that this server runs in and of its image, if it can tell."""
        if self._own is None:
            # Docker names a container's host by the beginning of its ID. Another hostname could be
            # the name of a container, which Docker would find as well. And a server that shares the
            # network of another container has the hostname of that one, so the label has to fit.
            hostname = socket.gethostname()
            with _docker("look for this server's own container"), suppress(NotFound):
                if re.fullmatch(r"[0-9a-f]{12,64}", hostname):
                    found = self._client().api.inspect_container(hostname)
                    labels = found["Config"].get("Labels") or {}
                    if found["Id"].startswith(hostname) and labels.get(IMAGE_LABEL) == "server":
                        self._own = found["Id"], found["Image"]
        return self._own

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
        """The containers of steps, of one build or one step of it if given."""
        return self._list((BUILD_LABEL, build_id), (STEP_LABEL, step))

    def _with_role(self, build_id: int | str, role: str | None = None) -> list[dict]:
        """The containers that a build has besides its steps."""
        return self._list((BUILD_LABEL, build_id), (ROLE_LABEL, role))

    def _steps_and_roles(self, build_id: int | None = None) -> list[dict]:
        """All containers of one build or of all, the helpers last, as the others need those."""
        found = self._list((BUILD_LABEL, build_id))
        found = [c for c in found if STEP_LABEL in c["Labels"] or ROLE_LABEL in c["Labels"]]
        order = {None: 0, NETWORK_ROLE: 2}  # and any other role between them
        return sorted(found, key=lambda c: order.get(c["Labels"].get(ROLE_LABEL), 1))

    def _list(self, *wanted: tuple[str, int | str | None]) -> list[dict]:
        """This server's containers that have these labels, with these values if given."""
        labels = [f"{INSTANCE_LABEL}={self._config.instance}"]  # "" matches only an empty label
        labels += [label if value is None else f"{label}={value}" for label, value in wanted]
        return self._client().api.containers(all=True, filters={"label": labels})

    def _container(self, build_id: int, step: int) -> str:
        found = self._containers(build_id, step)
        if not found:
            raise RunnerError(f"there is no container for build {build_id} step {step}")
        return found[0]["Id"]

    def _state(self, container_id: str) -> dict:
        return self._client().api.inspect_container(container_id)["State"]

    def _delete(self, container_id: str) -> None:
        self._with_rules.pop(container_id, None)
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
        """Docker learns that memory ran out apart from the exit, and sometimes after it. Rarely it
        never does, as what it asks, the container's cgroup, is gone by then.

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

    def _each(self, containers: list[dict], action: Callable[[str], None]) -> None:
        """Do it to every one of them, and only then raise the first error."""
        failure = None
        for container in containers:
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
            self._each(
                self._containers(build_id),
                lambda c: self._client().api.stop(c, timeout=STOP_GRACE),
            )

    def remove(self, build_id: int) -> None:
        with _docker(f"remove the containers of build {build_id}"):
            self._each(self._steps_and_roles(build_id), self._delete)

    def remove_before(self, build_id: int, step: int) -> None:
        with _docker(f"remove the containers of build {build_id} before step {step}"):
            for container in self._containers(build_id):
                if int(container["Labels"][STEP_LABEL]) < step:
                    self._delete(container["Id"])

    def labelled(self) -> set[int]:
        with _docker("list the containers"):
            builds = (container["Labels"][BUILD_LABEL] for container in self._steps_and_roles())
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
            packages = self._packages_network()  # also if it is switched off and not gone yet
        is_open = (found.get("Options") or {}).get(BETWEEN_CONTAINERS) != "false"
        return BuildNetwork(
            subnets=_subnets(found) + (_subnets(packages) if packages else ()),
            # The rules let nothing into a build's network, whatever Docker allows.
            open_between_builds=is_open and not self._config.block_home_network,
        )

    def _packages_network(self) -> dict | None:
        """The network of the package cache as Docker describes it, if this server has made it.

        An internal one has no way out. So the default route of a container that is on it as well
        always leads through its other network.
        """
        try:
            found = self._client().api.inspect_network(_packages_name(self._config))
        except NotFound:
            return None
        labels = found.get("Labels") or {}
        ours = labels.get(INSTANCE_LABEL) == self._config.instance and found.get("Internal")
        return found if ours else None

    def _make_packages_network(self) -> dict:
        labels = {INSTANCE_LABEL: self._config.instance}
        api = self._client().api
        made = api.create_network(
            _packages_name(self._config), driver="bridge", internal=True, labels=labels
        )
        return api.inspect_network(made["Id"])

    def ensure_packages(self, *, anew: bool = False) -> bool:
        with _docker("look after the package cache"):
            network = self._packages_network() or self._make_packages_network()
            if self._config.block_home_network:
                _hosts(network)  # or no build could start with the cache, so none is to use it
            options = packages_options(self._config, self.own_image())
            found = self._list((ROLE_LABEL, PACKAGES_ROLE))
            if len(found) == 1 and not anew:
                container = self._client().api.inspect_container(found[0]["Id"])
                state = container["State"]
                settings = (container["Config"].get("Labels") or {}).get(SETTINGS_LABEL)
                if (
                    # Docker itself starts one again that has ended.
                    state["Status"] in ("running", "restarting")
                    and settings == options["labels"][SETTINGS_LABEL]
                    and network["Name"] in container["NetworkSettings"]["Networks"]
                ):
                    health = (state.get("Health") or {}).get("Status")
                    return state["Status"] == "running" and health == "healthy"
            self._replace(found, options, join=network, alias=PACKAGES_HOST)
            return False  # it has yet to start

    def stop_packages(self) -> None:
        with _docker("remove the package cache"):
            for container in self._list((ROLE_LABEL, PACKAGES_ROLE)):
                self._delete(container["Id"])
            if network := self._packages_network():
                self._client().api.remove_network(network["Id"])

    def images(self) -> ImageList:
        with _docker("list the images"):
            api = self._client().api
            listed = api.images()
            containers = api.containers(all=True)  # last, as one may just have been made
            # Also by name, in case Docker has more than one ID for the same image.
            used = {c.get(key) for c in containers for key in ("ImageID", "Image")}
            if None in used or "" in used:
                raise RunnerError("Docker does not say which image each container uses")
            own = self._config.server_image or (self._own_container() or (None, None))[1]
            return ImageList(
                images=tuple(_image(image, used) for image in listed if _is_own(image)),
                other_server=self._is_not_alone(listed, containers),
                own=own if any(image["Id"] == own for image in listed) else None,
            )

    def _is_not_alone(self, images: list[dict], containers: list[dict]) -> bool:
        """Whether there is a container of another LocalMason server, also a stopped one.

        Its projects are not known here. Whatever else runs in an image of a server counts too,
        but for this server's own helpers and builds, which may run the program of a server.
        """

        def is_ours(labels: dict) -> bool:
            is_build = BUILD_LABEL in labels and labels.get(INSTANCE_LABEL) == self._config.instance
            return is_build or ROLE_LABEL in labels

        of_servers = {image["Id"] for image in images if _label(image) == "server"}
        servers = [
            container
            for container in containers
            if not is_ours(container.get("Labels") or {})
            and (
                _label(container) == "server"
                or container["ImageID"] in of_servers
                or SERVER_PROGRAM in (container.get("Command") or "")
            )
        ]
        if own := self._own_container():
            return any(container["Id"] != own[0] for container in servers)
        # With a hostname of its own, a server is known by its data folder, which no two can use at
        # the same time.
        data = self._config.host_data_dir.rstrip("/\\")
        ours = [
            container
            for container in servers
            if container["State"] == "running"
            and any(mount.get("Source") == data for mount in container.get("Mounts") or [])
        ]
        return len(servers) > (1 if len(ours) == 1 else 0)

    def delete_image(
        self, image_id: str, loaded: Callable[[], Collection[str] | None] = tuple
    ) -> None:
        with _docker("delete the image"):
            found = self.images()
            image = {each.id: each for each in found.images}[image_id]
            if reason := kept_because(found, self._config.projects, loaded())[image_id]:
                raise ImageKept(reason)
            api = self._client().api
            try:
                # The last name goes with the image, so that one that Docker keeps can be found.
                for name in image.names[:-1]:
                    with suppress(NotFound):
                        if api.inspect_image(name)["Id"] == image_id:  # and not a newer one's
                            api.remove_image(name, force=False, noprune=True)
                # noprune, or images without a name that it was built on go too, whoever's they are.
                with suppress(NotFound):
                    api.remove_image(image_id, force=False, noprune=True)
            except APIError as error:
                if error.status_code != 409:
                    raise
                raise ImageKept(f"Docker refuses to delete it: {error.explanation}") from error

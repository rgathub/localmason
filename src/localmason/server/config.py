"""Load and validate the server's TOML configuration."""

import hashlib
import ipaddress
import json
import math
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Annotated, Any

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
)

MIB = 1024**2
GIB = 1024**3
SIZE_UNITS = {"k": 1024, "m": MIB, "g": GIB}
MAX_SIZE = 2**63 - 1  # Docker takes sizes as signed 64-bit integers
# Used in folder and container names, so no separators or leading dots. Keys are named the same way.
NAME_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"
REPO_PATTERN = r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+"  # owner/name on GitHub

# What one build may keep, whatever is configured, as the server has to hold the names in memory.
MAX_FILES = 50_000  # and as many folders
MAX_NAMES = 16 * MIB  # of memory for the paths of all of them

# The package cache, which is a container of its own. They are here as it, what starts it and what
# tells builds of it have to agree.
# As builds know it. No container may ever have this name: Docker would give its address for it on
# any network that builds are on, and not only on that of the cache.
PACKAGES_HOST = "localmason-package-cache"
PACKAGES_PORTS = {"pypi": 8101, "npm": 8102, "crates": 8103}
PACKAGES_LIMIT_NAME = "LOCALMASON_PACKAGES_LIMIT"  # the variable with its limit in bytes
PACKAGES_CPUS = 0.5  # its share of the totals
PACKAGES_MEMORY = 512 * MIB


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Project:
    name: str
    image: str
    github: str | None
    setup: tuple[tuple[str, ...], ...]
    env: dict[str, str]
    cpus: float
    memory: int
    timeout: int  # seconds
    version: str  # changes whenever any setting above does


@dataclass(frozen=True)
class Config:
    """Sizes are in bytes."""

    instance: str
    data_dir: Path  # as the server sees it
    host_data_dir: str  # the same folder as the Docker host sees it
    network: str
    build_cpus: float
    build_memory: int
    server_cpus: float
    server_memory: int
    max_running: int
    min_free_disk: int
    workspace_limit: int
    cache_limit: int
    log_cap: int
    upload_limit: int
    unpacked_limit: int
    keep_days: int
    projects: dict[str, Project]
    sign_in_from_host: bool = False  # also from the gateway, as which builds may be seen
    block_home_network: bool = True  # whether builds are kept from private addresses
    allow: tuple[tuple[str, int], ...] = ()  # IPv4 addresses and ports that they may still reach
    server_image: str | None = None  # the image that the server runs, if it cannot find it itself
    artifacts_dir: Path | None = None  # a mount for files of builds, or none are kept
    artifact_limit: int = GIB  # the files of one build, before they are packed
    artifacts_total: int = 20 * GIB  # all zips together
    artifacts_keep_days: int = 7
    max_queued: int = 200  # builds that wait, beyond which none are taken
    max_queued_each: int = 50  # of one user
    packages_limit: int | None = None  # of the package cache, or there is none
    cache_keep_days: int = 60  # for a project's package cache that no build uses


def zip_size_at_most(size: int, files: int, names: int) -> int:
    """What a zip can take of files with this many bytes together, and as many in their paths.

    zlib adds less than this to what it cannot pack. Each path is in a zip twice, with less than
    200 bytes more.
    """
    return size + size // 1000 + 2 * names + 200 * (files + 1)


def _matching(pattern: str, message: str) -> AfterValidator:
    def check(value: str) -> str:
        if not re.fullmatch(pattern, value):
            raise ValueError(message)
        return value

    return AfterValidator(check)


def _parse_size(value: Any) -> Any:
    """Turn "15g" into bytes. Plain integers are already bytes."""
    if not isinstance(value, str):
        return value
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([kmg])b?", value, re.IGNORECASE)
    if not match:
        raise ValueError('must be a size such as "512m" or "15g"')
    size = float(match[1]) * SIZE_UNITS[match[2].lower()]
    if not math.isfinite(size):
        raise ValueError("is too large a size")
    return int(size)


def _check_setup(value: Any) -> Any:
    if not isinstance(value, list) or not all(
        isinstance(command, list) and command and all(isinstance(arg, str) for arg in command)
        for command in value
    ):
        raise ValueError('must be a list of lists of arguments, such as [["pip", "install", "x"]]')
    return value


def _check_data_dir(value: str) -> str:
    # Windows paths count only on Windows, where the tests also run. The server runs on Linux.
    windows = os.name == "nt" and PureWindowsPath(value).is_absolute()
    if not (PurePosixPath(value).is_absolute() or windows):
        raise ValueError("must be an absolute path")
    return value


def _is_inside(folder: str, other: str) -> bool:
    """Whether a folder is another one or in it, going by their names."""
    kind = PureWindowsPath if os.name == "nt" else PurePosixPath
    inner, outer = (kind(os.path.normpath(path)) for path in (folder, other))
    return inner.is_relative_to(outer)


def _check_host_data_dir(value: str) -> str:
    """The Docker host may be Linux or Windows, whatever this runs on."""
    if re.match(r"[A-Za-z]:[\\/]", value):
        parts = re.split(r"[\\/]", value[3:])
    elif value.startswith("/"):
        parts = value.split("/")
    else:
        raise ValueError("must be an absolute path on the Docker host")
    if ".." in parts or not any(part not in ("", ".") for part in parts):
        raise ValueError("must name a folder below the root, without '..'")
    return value


def _check_network(value: str) -> str:
    # "host" and "none" are not networks of their own, and "container:x" shares another's.
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value) or value in ("host", "none"):
        raise ValueError('must be the name of a Docker network, not "host" or "none"')
    return value


def _parse_allowed(value: str) -> tuple[str, int]:
    """An address and no name, which could come to mean another device."""
    address, colon, port = value.rpartition(":")
    try:
        ipaddress.IPv4Address(address)
        if not (colon and re.fullmatch(r"[0-9]{1,5}", port) and 0 < int(port) < 65536):
            raise ValueError
    except ValueError:
        message = 'must be an IPv4 address and a port, such as "192.0.2.5:5432"'
        raise ValueError(message) from None
    return address, int(port)


Size = Annotated[int, BeforeValidator(_parse_size), Field(gt=0, le=MAX_SIZE)]
# Docker reads a CPU share that rounds to 0 as no limit.
Cpus = Annotated[float, Field(ge=0.01, allow_inf_nan=False)]
Count = Annotated[int, Field(gt=0)]
ProjectName = Annotated[
    str,
    _matching(
        NAME_PATTERN,
        "a project name is up to 64 letters, digits, '.', '_' and '-', "
        "starting with a letter or digit",
    ),
]
ImageID = Annotated[
    str, _matching(r"sha256:[0-9a-f]{64}", "must be an image ID: sha256: and 64 hex digits")
]
Allowed = Annotated[str, AfterValidator(_parse_allowed)]
EnvName = Annotated[
    str,
    _matching(
        r"[A-Za-z_][A-Za-z0-9_]*",
        "an environment variable name is letters, digits and '_', not starting with a digit",
    ),
]


class _Table(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Limits(_Table):
    total_cpus: Cpus = 14
    total_memory: Size = 32 * GIB
    server_cpus: Cpus = 1
    server_memory: Size = 2 * GIB
    max_running: Count = 2
    max_queued: Count = 200
    max_queued_each: Count = 50
    min_free_disk: Size = 50 * GIB
    workspace_limit: Size = 20 * GIB
    cache_limit: Size = 20 * GIB
    log_cap: Size = 200 * MIB
    upload_limit: Size = 500 * MIB
    unpacked_limit: Size = 2 * GIB
    keep_days: Count = 30
    artifact_limit: Size = GIB
    artifacts_total: Size = 20 * GIB
    artifacts_keep_days: Count = 7
    cache_keep_days: Count = 60

    @model_validator(mode="after")
    def files_of_one_build_fit(self):
        least = zip_size_at_most(self.artifact_limit, MAX_FILES, MAX_NAMES)
        if self.artifacts_total < least:
            raise ValueError(
                f"artifacts_total must be at least {least} bytes for this artifact_limit, as a "
                "zip can be larger than the files in it"
            )
        return self

    @model_validator(mode="after")
    def leaves_room_for_builds(self):
        if self.server_cpus >= self.total_cpus or self.server_memory >= self.total_memory:
            raise ValueError("the server's share leaves nothing for builds")
        return self


class _Packages(_Table):
    enabled: bool = False
    limit: Size = 50 * GIB


class _Project(_Table):
    image: ImageID
    github: Annotated[str, _matching(REPO_PATTERN, "must be a repository as owner/name")] | None = (
        None
    )
    setup: Annotated[list[list[str]], BeforeValidator(_check_setup)] = []
    env: dict[EnvName, str] = {}
    cpus: Cpus = 6.5
    memory: Size = 15 * GIB
    timeout: Count = 30 * 60


class _File(_Table):
    instance: Annotated[
        str, _matching(r"[a-z0-9-]*", "must be lowercase letters, digits and hyphens")
    ] = ""
    data_dir: Annotated[str, AfterValidator(_check_data_dir)] = "/data"
    # No default: a wrong one would mount another server's folders into builds.
    host_data_dir: Annotated[str, AfterValidator(_check_host_data_dir)]
    network: Annotated[str, AfterValidator(_check_network)] = "bridge"
    sign_in_from_host: bool = False
    block_home_network: bool = True
    allow: list[Allowed] = []
    server_image: ImageID | None = None
    artifacts_dir: Annotated[str, AfterValidator(_check_data_dir)] | None = None
    limits: _Limits = Field(default_factory=_Limits)
    packages: _Packages = Field(default_factory=_Packages)
    projects: dict[ProjectName, _Project] = {}


def _project(name: str, settings: _Project) -> Project:
    values = {"name": name, **settings.model_dump()}
    version = hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()
    values["setup"] = tuple(tuple(command) for command in settings.setup)
    return Project(**values, version=version)


def load_config(path: Path) -> Config:
    try:
        file = _File.model_validate(tomllib.loads(Path(path).read_text(encoding="utf-8")))
    except ValidationError as error:
        # Only the location and message: input values may hold secrets from env.
        problems = "; ".join(
            f"{'.'.join(map(str, e['loc']))}: {e['msg'].removeprefix('Value error, ')}"
            for e in error.errors()
        )
        raise ConfigError(f"{path}: {problems}") from None
    except (OSError, ValueError) as error:
        raise ConfigError(f"{path}: {error}") from error

    folders = (file.artifacts_dir, file.data_dir)
    if file.artifacts_dir and (_is_inside(*folders) or _is_inside(*reversed(folders))):
        raise ConfigError(f"{path}: artifacts_dir and data_dir must be apart from each other")

    limits = file.limits
    build_cpus = limits.total_cpus - limits.server_cpus
    build_memory = limits.total_memory - limits.server_memory
    if file.packages.enabled:
        build_cpus -= PACKAGES_CPUS
        build_memory -= PACKAGES_MEMORY
        if build_cpus <= 0 or build_memory <= 0:
            raise ConfigError(f"{path}: the package cache's share leaves nothing for builds")
    for name, project in file.projects.items():
        if project.cpus > build_cpus:
            raise ConfigError(f"{path}: project {name} asks for more CPU than builds may use")
        if project.memory > build_memory:
            raise ConfigError(f"{path}: project {name} asks for more memory than builds may use")

    return Config(
        instance=file.instance,
        data_dir=Path(file.data_dir),
        host_data_dir=file.host_data_dir,
        network=file.network,
        build_cpus=build_cpus,
        build_memory=build_memory,
        projects={name: _project(name, p) for name, p in file.projects.items()},
        sign_in_from_host=file.sign_in_from_host,
        block_home_network=file.block_home_network,
        allow=tuple(file.allow),
        server_image=file.server_image,
        artifacts_dir=Path(file.artifacts_dir) if file.artifacts_dir else None,
        packages_limit=file.packages.limit if file.packages.enabled else None,
        **limits.model_dump(exclude={"total_cpus", "total_memory"}),
    )


def check_own_limits(config: Config, cgroup: Path = Path("/sys/fs/cgroup")) -> None:
    """Refuse to run unless the server's own container is limited to its share."""
    try:
        quota, period = (cgroup / "cpu.max").read_text().split()
        memory_max = (cgroup / "memory.max").read_text().strip()
        cpus = math.inf if quota == "max" else int(quota) / int(period)
        memory = math.inf if memory_max == "max" else int(memory_max)
    except (OSError, ValueError, ZeroDivisionError) as error:
        raise ConfigError(f"cannot read the server's cgroup limits in {cgroup}: {error}") from error
    if cpus > config.server_cpus:
        raise ConfigError(
            f"the server container must be limited to {config.server_cpus:g} CPUs (--cpus)"
        )
    if memory > config.server_memory:
        raise ConfigError(
            f"the server container must be limited to {config.server_memory} bytes of memory "
            "(--memory)"
        )

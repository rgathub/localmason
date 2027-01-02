"""What LocalMason keeps on the disk besides builds: package caches and images, and what may go.

This only looks and decides. The engine clears caches, and runner.py deletes images: it asks
kept_because() once more right before. When in doubt an image is kept.
"""

import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from localmason.server.config import NAME_PATTERN, Project
from localmason.server.store import Store

OTHER_SERVER = "another LocalMason server runs here"
UNKNOWN_SERVER = (
    "the server cannot tell which image it runs itself: set server_image in the configuration"
)
SERVER_RUNS_IT = "the server runs it"
WAY_BACK = "the way back to the version before"
LOADED = "the running server uses it until it is restarted"
CONTAINER_USES_IT = "a container uses it"
NEVER_STARTED = (
    "it is not known which images the server uses: start the server once with this version"
)
PACKAGES = "packages"  # the target of a cleanup, for the package cache of all projects
NO_PACKAGE_CACHE = "the package cache that all projects share is switched off"


class ImageKept(Exception):
    """The image may not go, or Docker refuses to delete it. The message says why."""


@dataclass(frozen=True)
class Image:
    """One of LocalMason's own."""

    id: str
    names: tuple[str, ...]  # none if a newer image has taken them
    size: int  # in bytes, with what it shares with other images
    created_at: datetime
    kind: Literal["server", "build"] | None
    used: bool  # by a container, which may be stopped and anybody's


@dataclass(frozen=True)
class ImageList:
    images: tuple[Image, ...]
    other_server: bool
    own: str | None = None  # the ID of the image that this server runs. None if not known


@dataclass(frozen=True)
class Cache:
    """The package cache of one project."""

    project: str
    size: int | None  # in bytes. None until it is measured
    last_used: datetime | None  # when a build that used it ended
    configured: bool  # whether the project still is
    clearing: bool  # as soon as no build uses it


def kept_because(
    found: ImageList, projects: Mapping[str, Project], loaded: Collection[str] | None = ()
) -> dict[str, str | None]:
    """For the ID of each image why it has to stay, or None if it can go.

    The running server may have loaded another configuration than the one with these projects. Then
    loaded has the images of that one, or is None if they are not known.
    """
    older = [i.created_at for i in found.images if i.kind == "server" and i.id != found.own]
    way_back = max(older, default=None)
    users = {project.image: name for name, project in sorted(projects.items(), reverse=True)}

    def reason(image: Image) -> str | None:
        if found.other_server:
            return OTHER_SERVER
        if found.own is None:
            return UNKNOWN_SERVER
        if image.id == found.own:
            return SERVER_RUNS_IT
        if image.kind == "server" and image.created_at == way_back:
            return WAY_BACK
        if image.id in users:
            return f"project {users[image.id]} uses it"
        if loaded is not None and image.id in loaded:
            return LOADED
        if image.used:
            return CONTAINER_USES_IT
        return NEVER_STARTED if loaded is None else None

    return {image.id: reason(image) for image in found.images}


def cache_target(project: str) -> str:
    """The target of a cleanup. No project can have a name that makes this PACKAGES."""
    return f"cache:{project}"


def project_of(target: str) -> str | None:
    """The project whose cache a cleanup is for, if it is for one."""
    kind, _, project = target.partition(":")
    return project if kind == "cache" and project else None


def cache_names(folder: Path) -> list[str]:
    """The projects that have a cache. Only such a name may become part of a path."""
    return sorted(
        entry.name
        for entry in folder.iterdir()
        if re.fullmatch(NAME_PATTERN, entry.name)
        and not (entry.is_symlink() or entry.is_junction())
        and entry.is_dir()
    )


def look_at_caches(
    folder: Path,
    store: Store,
    projects: Mapping[str, Project],
    size_of: Callable[[str], int | None],
) -> list[Cache]:
    uses, asked = store.cache_uses(), store.cleanups()
    return [
        Cache(
            project=name,
            size=size_of(name),
            last_used=uses.get(name),
            configured=name in projects,
            clearing=cache_target(name) in asked,
        )
        for name in cache_names(folder)
    ]

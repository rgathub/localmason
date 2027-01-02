"""The part of the API for what LocalMason keeps on the disk: package caches and its own images.

All of it is only for a signed-in admin. Each change is logged with who made it.
"""

import asyncio
import logging
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi import Path as InPath
from pydantic import BaseModel
from starlette.exceptions import HTTPException

from localmason.server.config import Config
from localmason.server.engine import Engine
from localmason.server.http import API, Rights, Threads
from localmason.server.runner import RunnerError
from localmason.server.storage import kept_because
from localmason.server.store import Store

PATIENCE = 30  # seconds for Docker to list the images, as the caches are shown without it too

ImageId = Annotated[str, InPath(pattern=r"^sha256:[0-9a-f]{64}$")]

logger = logging.getLogger(__name__)


class CacheView(BaseModel):
    """Sizes are in bytes, and null until they are measured."""

    project: str
    size: int | None
    last_used: datetime | None
    configured: bool
    clearing: bool


class PackagesView(BaseModel):
    size: int | None
    limit: int
    clearing: bool


class ImageView(BaseModel):
    id: str
    names: list[str]
    size: int
    created_at: datetime
    kind: str | None  # "server" or "build"
    kept: str | None  # why it cannot be deleted


class StorageView(BaseModel):
    caches: list[CacheView]
    packages: PackagesView | None  # null if it is switched off
    images: list[ImageView]  # the newest first
    other_server: bool
    images_error: str | None  # why the images are not known


def storage_routes(config: Config, store: Store, engine: Engine, threads: Threads) -> APIRouter:
    rights = Rights(store.accounts, threads)
    routes = APIRouter(prefix=API, dependencies=[Depends(rights.check_again)])
    # Apart from the others, as Docker can keep each of them waiting for minutes.
    looking, deleting = Threads(4), Threads(2)

    def look_at_caches() -> tuple[list[CacheView], PackagesView | None]:
        caches = [CacheView(**vars(cache)) for cache in engine.caches()]
        packages = engine.packages()
        return caches, packages and PackagesView(**vars(packages))

    def look_at_images() -> tuple[list[ImageView], bool]:
        found = engine.images()
        kept = kept_because(found, config.projects)
        images = sorted(found.images, key=lambda image: image.created_at, reverse=True)
        return [
            ImageView(
                id=image.id,
                names=list(image.names),
                size=image.size,
                created_at=image.created_at,
                kind=image.kind,
                kept=kept[image.id],
            )
            for image in images
        ], found.other_server

    @routes.get("/storage")
    async def get_storage() -> StorageView:
        caches, packages = await threads.run(look_at_caches)
        images, other_server, trouble = [], False, None
        try:
            async with asyncio.timeout(PATIENCE):
                images, other_server = await looking.run(look_at_images)
        except TimeoutError:
            trouble = "Docker does not answer"
        except RunnerError as error:
            trouble = str(error)
        return StorageView(
            caches=caches,
            packages=packages,
            images=images,
            other_server=other_server,
            images_error=trouble,
        )

    @routes.delete("/storage/caches/{project}", status_code=204)
    async def clear_cache(request: Request, project: str) -> None:
        def clear() -> None:
            try:
                is_new = engine.clear_cache(project, lambda: rights.as_now(request))
            except KeyError:
                raise HTTPException(404, f"there is no package cache of {project!r}") from None
            if is_new:
                user = request.state.caller.user
                logger.info("%s asked to clear the package cache of project %s", user, project)

        await threads.run(clear)

    @routes.delete("/storage/packages", status_code=204)
    async def clear_packages(request: Request) -> None:
        def clear() -> None:
            if engine.clear_packages(lambda: rights.as_now(request)):
                user = request.state.caller.user
                logger.info("%s asked to clear the package cache of all projects", user)

        await threads.run(clear)

    @routes.delete("/storage/images/{image_id}", status_code=204)
    async def delete_image(request: Request, image_id: ImageId) -> None:
        def go() -> None:
            try:
                engine.delete_image(image_id, lambda: rights.as_now(request))
            except KeyError:
                raise HTTPException(404, "LocalMason has no such image") from None
            except RunnerError as error:
                raise HTTPException(503, str(error)) from None
            logger.info("%s deleted the image %s", request.state.caller.user, image_id)

        await deleting.run(go)

    return routes

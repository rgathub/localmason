"""The part of the API for the queue as a whole, and for the projects that a caller may use.

Anybody sees their own builds in it, with their real places. What the server has in use and who
paused the queue are only for a signed-in admin, as is every change. Each change is logged with who
made it.
"""

import logging
from datetime import datetime
from importlib.metadata import version

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from localmason.protocol import BuildView
from localmason.server.accounts import Caller
from localmason.server.config import Config
from localmason.server.engine import Engine
from localmason.server.http import API, BuildId, Rights, Threads, no_build
from localmason.server.store import Store

logger = logging.getLogger(__name__)


class ServerView(BaseModel):
    """For admins. Sizes are in bytes."""

    paused_by: str | None
    paused_since: datetime | None
    cpus: float  # that the running builds have reserved
    all_cpus: float
    memory: int
    all_memory: int
    free_disk: int | None  # null if it cannot be read


class QueueView(BaseModel):
    paused: bool
    running: list[BuildView]
    queued: list[BuildView]  # the next one to start first
    version: str
    server: ServerView | None


class ProjectView(BaseModel):
    name: str
    github: str | None


def queue_routes(config: Config, store: Store, engine: Engine, threads: Threads) -> APIRouter:
    rights = Rights(store.accounts, threads)
    routes = APIRouter(prefix=API, dependencies=[Depends(rights.check_again)])
    own_version = version("localmason")

    def look(caller: Caller) -> QueueView:
        pause = store.paused()
        running, queued = store.queue(caller)
        server = None
        if caller.is_admin:
            usage = engine.usage()
            server = ServerView(
                paused_by=pause.user if pause else None,
                paused_since=pause.since if pause else None,
                cpus=usage.cpus,
                all_cpus=usage.all_cpus,
                memory=usage.memory,
                all_memory=usage.all_memory,
                free_disk=usage.free_disk,
            )
        return QueueView(
            paused=pause is not None,
            running=running,
            queued=queued,
            version=own_version,
            server=server,
        )

    @routes.get("/queue")
    async def get_queue(request: Request) -> QueueView:
        return await threads.run(look, request.state.caller)

    @routes.post("/queue/pause")
    async def pause_queue(request: Request) -> QueueView:
        caller = request.state.caller

        def pause() -> QueueView:
            if engine.pause(caller.user, lambda: rights.as_now(request)):
                logger.info("%s paused the queue", caller.user)
            return look(caller)

        return await threads.run(pause)

    @routes.post("/queue/resume")
    async def resume_queue(request: Request) -> QueueView:
        caller = request.state.caller

        def resume() -> QueueView:
            if engine.resume(lambda: rights.as_now(request)):
                logger.info("%s resumed the queue", caller.user)
            return look(caller)

        return await threads.run(resume)

    @routes.post("/builds/{build_id}/first")
    async def move_first(request: Request, build_id: BuildId) -> BuildView:
        def move() -> BuildView:
            try:
                view = engine.move_first(build_id, lambda: rights.as_now(request))
            except KeyError:
                raise no_build(build_id) from None
            logger.info("%s moved build %s to the front", request.state.caller.user, build_id)
            return view

        return await threads.run(move)

    @routes.get("/projects")
    async def list_projects(request: Request) -> list[ProjectView]:
        caller = request.state.caller
        return [
            ProjectView(name=name, github=project.github)
            for name, project in sorted(config.projects.items())
            if caller.may_use(name)
        ]

    return routes

"""The part of the API that hands out the files which a build left.

The zips are in a folder that may be a share, on which any call can hang. So they are opened and
read in threads of their own, and a download that hangs keeps its place until its thread is back:
however many of them hang, no other route waits for them.
"""

import asyncio
import logging
import os
import secrets
import stat
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

from localmason.server import access
from localmason.server.accounts import Caller
from localmason.server.engine import Engine, Gone
from localmason.server.http import (
    API,
    DOWNLOADS,
    BuildId,
    Limits,
    Rights,
    Threads,
    no_build,
    unavailable,
)
from localmason.server.store import Store

AT_ONCE = 4  # downloads
LINKS_EACH = 100  # of one user that wait to be used
FULL = "the server is sending other files: try again shortly"

logger = logging.getLogger(__name__)


class LinkView(BaseModel):
    path: str  # on this server, for one download


@dataclass(frozen=True)
class _Link:
    caller: Caller
    build_id: int
    until: float


class Links:
    """Addresses for one download each, for a browser, which cannot send a key with one.

    They are only in memory: a restart of the server ends them, and the page asks for another.
    """

    def __init__(self, seconds: float):
        self._seconds = seconds
        self._links: dict[str, _Link] = {}  # the oldest first

    def make(self, caller: Caller, build_id: int) -> str:
        """The secret of a new one."""
        now = time.monotonic()
        mine = []
        for secret, link in list(self._links.items()):
            if link.until <= now:
                del self._links[secret]
            elif link.caller.user_id == caller.user_id:
                mine.append(secret)
        for secret in mine[: max(0, len(mine) + 1 - LINKS_EACH)]:
            del self._links[secret]
        secret = secrets.token_urlsafe(32)
        self._links[secret] = _Link(caller, build_id, now + self._seconds)
        return secret

    def take(self, secret: str) -> _Link | None:
        link = self._links.pop(secret, None)
        return link if link and time.monotonic() < link.until else None


class Downloads:
    """Sends zips, so many at a time."""

    def __init__(self, limits: Limits):
        self.threads = Threads(AT_ONCE)
        self.patience = limits.download_patience
        self.chunk = limits.download_chunk
        self._under_way: set[_Download] = set()
        self._ending: set[asyncio.Task] = set()  # or Python could drop them before they are done

    def check(self) -> None:
        if len(self._under_way) >= AT_ONCE:
            raise unavailable(FULL, 5)

    async def start(self, find: Callable[[], Awaitable[tuple[Path, str]]]) -> Response:
        """Take a place, then find the zip and the name to send it under, and open it.

        Nothing is awaited before the place is taken, so it is there after a check().
        """
        self.check()
        download = _Download(self)
        self._under_way.add(download)
        try:
            await download.open(*await find())
        except BaseException:
            self.end(download)
            raise
        return download

    def end(self, download: "_Download") -> None:
        """Close the file and give the place back, which waits for a thread that hangs."""

        async def close() -> None:
            try:
                await download.close()
            finally:
                self._under_way.discard(download)

        task = asyncio.create_task(close())
        self._ending.add(task)
        task.add_done_callback(self._ending.discard)


class _Download(Response):
    """One zip, which is held open until all is sent, so that deleting it meanwhile does no harm."""

    def __init__(self, downloads: Downloads):
        super().__init__(media_type="application/zip")
        self._downloads = downloads
        self._file: BinaryIO | None = None
        self._working: asyncio.Task | None = None  # the last call in a thread
        self._size = 0

    async def _run[T](self, call: Callable[..., T], *args) -> T:
        """Wait for a thread for so long only. It goes on, and close() waits for it."""
        self._working = asyncio.create_task(self._downloads.threads.run(call, *args))
        done, _ = await asyncio.wait({self._working}, timeout=self._downloads.patience)
        if not done:
            raise TimeoutError
        return self._working.result()

    async def open(self, path: Path, name: str) -> None:
        try:
            self._size = await self._run(self._open, path)
        except FileNotFoundError:
            raise HTTPException(410, "the files of this build were deleted") from None
        except TimeoutError:
            logger.warning("the folder for files of builds does not answer")
            raise HTTPException(503, "the folder with the files does not answer") from None
        except OSError as error:
            logger.error("cannot read the files of a build: %s", error)
            raise HTTPException(503, "the server cannot read the files of this build") from None
        self.headers["Content-Length"] = str(self._size)
        self.headers["Content-Disposition"] = f'attachment; filename="{name}"'
        self.headers["X-Content-Type-Options"] = "nosniff"  # Gate adds Cache-Control

    def _open(self, path: Path) -> int:
        # Others may write to a share: nothing but a file is opened, and none through a link.
        more = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        self._file = open(
            path, "rb", buffering=0, opener=lambda name, flags: os.open(name, flags | more)
        )
        facts = os.fstat(self._file.fileno())
        if not stat.S_ISREG(facts.st_mode):
            raise OSError(f"{path.name} is not a file")
        return facts.st_size

    async def close(self) -> None:
        if self._working:
            with suppress(Exception):
                await self._working
        if self._file:  # also if it was opened after nobody waited for it any more
            with suppress(OSError):
                await self._downloads.threads.run(self._file.close)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        gone = asyncio.create_task(_until_gone(receive))
        try:
            await self._send(send, gone)
        finally:
            gone.cancel()
            self._downloads.end(self)

    async def _send(self, send: Send, gone: asyncio.Task) -> None:
        async def give(message: dict) -> None:
            # Or a client that takes nothing, as a PC that sleeps, would keep its place.
            async with asyncio.timeout(self._downloads.patience):
                await send(message)

        try:
            await give({"type": "http.response.start", "status": 200, "headers": self.raw_headers})
            left = self._size
            while left:
                if gone.done():
                    raise ClientDisconnect
                data = await self._run(self._file.read, min(left, self._downloads.chunk))
                if not data:
                    raise OSError("the file has become shorter")
                left -= len(data)
                await give({"type": "http.response.body", "body": data, "more_body": left > 0})
            if not self._size:
                await give({"type": "http.response.body", "body": b""})
        except OSError as error:  # a TimeoutError is one
            # The length was announced, so the client sees that the rest is missing.
            logger.warning("a download was broken off: %s", error or "it took too long")
            raise ClientDisconnect from None


async def _until_gone(receive: Receive) -> None:
    while (await receive())["type"] != "http.disconnect":
        pass


def _no_address() -> HTTPException:
    return HTTPException(404, "this address was used already, or is not valid any more")


def artifact_routes(store: Store, engine: Engine, threads: Threads, limits: Limits) -> APIRouter:
    rights = Rights(store.accounts, threads)
    routes = APIRouter(prefix=API, dependencies=[Depends(rights.check_again)])
    downloads = Downloads(limits)
    links = Links(limits.link_time)

    def find(caller: Caller, build_id: int) -> tuple[Path, str]:
        """The zip of a build, and the name to send it under."""
        view = store.visible(build_id, caller)
        if view is None:
            raise no_build(build_id)
        try:
            path = engine.artifact(build_id, caller)
        except KeyError:
            why = f": {view.artifacts_reason}" if view.artifacts_reason else ""
            raise HTTPException(404, f"there are no files of build {build_id}{why}") from None
        except Gone as gone:
            raise HTTPException(410, str(gone)) from None
        return path, f"localmason-{view.project}-{build_id}.zip"

    def find_by_link(link: _Link) -> tuple[Path, str]:
        """With the rights that who made it has now."""
        caller = store.accounts.again(link.caller)
        if caller is None or access.refusal(access.Who.KNOWN, caller):
            raise _no_address()
        return find(caller, link.build_id)

    @routes.get("/builds/{build_id}/artifacts")
    async def get_files(request: Request, build_id: BuildId) -> Response:
        return await downloads.start(lambda: threads.run(find, request.state.caller, build_id))

    @routes.post("/builds/{build_id}/artifacts/link")
    async def make_link(request: Request, build_id: BuildId) -> LinkView:
        caller = request.state.caller
        await threads.run(find, caller, build_id)  # for what there is to say about it now
        return LinkView(path=f"{DOWNLOADS}/{links.make(caller, build_id)}")

    @routes.get(DOWNLOADS.removeprefix(API) + "/{secret}")
    async def download(secret: str) -> Response:
        downloads.check()  # first, so that a link is not used up by a refusal
        link = links.take(secret)
        if link is None:
            raise _no_address()
        return await downloads.start(lambda: threads.run(find_by_link, link))

    return routes

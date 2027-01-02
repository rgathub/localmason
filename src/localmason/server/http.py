"""What every request passes on its way to the API: who may do what, the limits, and the form of
errors.

This is ASGI middleware and no dependency of the routes, because FastAPI reads an upload before
it runs those, and because it has to cover WebSockets and unknown paths as well.
"""

import asyncio
import logging
import math
import re
import threading
import time
from collections import Counter
from collections.abc import Callable, Hashable, Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from typing import Annotated

from fastapi import Path as InPath
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from localmason.server import access
from localmason.server.accounts import Accounts, Caller
from localmason.server.config import MIB
from localmason.server.engine import INTERNAL_ERROR, Engine
from localmason.server.pages import FILES as PAGE_FILES
from localmason.server.store import Store

API = "/api/v1"
HEALTH = f"{API}/health"
BUILDS = f"{API}/builds"
DOWNLOADS = f"{API}/downloads"
MESSAGE_LIMIT = 1000  # characters of an error, which may quote the request
BODY_WITHOUT_KEY = 64 * 1024  # bytes, which is plenty for a name and a password
PATH_LIMIT = 200  # characters of a path in the log
CLOSING_CHECK = 0.5  # seconds between looks at whether the server stops
STOPPING = "the server is stopping"
# What the page asks for every few seconds.
_REGULAR = re.compile(rf"{API}/queue|{BUILDS}(/[0-9]+(/logs)?)?|{API}/storage")

BuildId = Annotated[int, InPath(ge=0, le=2**63 - 1)]

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Limits:
    """Sizes are in bytes and times in seconds. Tests use smaller ones."""

    body: int = MIB  # besides an uploaded zip
    uploads: int = 2  # received at once
    body_patience: float = 60  # without anything more of a body
    body_time_without_key: float = 10  # for all of a body that anybody may send
    write: int = MIB  # of an upload that are gathered before they are written
    linger: float = 2  # reading on after a refusal, so that the client gets to see it
    linger_with_key: float = 30  # long enough for a client that first sends all of a large zip
    log_chunk: int = MIB
    event_chunk: int = 256 * 1024  # of the log in one WebSocket message
    poll: float = 0.25  # between looks at a build that is followed
    key_check: float = 2  # between looks at the key of an open WebSocket
    download_chunk: int = 256 * 1024
    download_patience: float = 60  # for the folder to give a chunk, or the client to take it
    link_time: float = 60  # for which an address for one download is valid
    health_patience: float = 2.5
    health_reuse: float = 3  # for how long one check of Docker answers for


class Threads:
    """Runs blocking calls, each in a daemon thread.

    The threads of asyncio and AnyIO would keep the process alive while one of them hangs.
    """

    def __init__(self, most: int):
        self._free = asyncio.Semaphore(most)

    async def run[T](self, call: Callable[..., T], *args) -> T:
        await self._free.acquire()
        loop = asyncio.get_running_loop()
        outcome = loop.create_future()

        def finish(result, error: BaseException | None) -> None:
            self._free.release()
            if outcome.done():  # nobody waits for it any more
                return
            if error:
                outcome.set_exception(error)
            else:
                outcome.set_result(result)

        def work() -> None:
            result = error = None
            try:
                result = call(*args)
            except BaseException as raised:
                error = raised
            with suppress(RuntimeError):  # the loop is closed, as the server has stopped
                loop.call_soon_threadsafe(finish, result, error)

        try:
            threading.Thread(target=work, daemon=True).start()
        except BaseException:
            self._free.release()
            raise
        return await outcome


def error_response(
    status: int, message: object, headers: dict[str, str] | None = None
) -> JSONResponse:
    return JSONResponse({"error": str(message)[:MESSAGE_LIMIT]}, status, headers)


def explain(errors: Iterable[dict]) -> str:
    """What pydantic found wrong, without the input it was found in."""
    return "; ".join(_problem(error) for error, _ in zip(errors, range(5), strict=False))


def _problem(error: dict) -> str:
    """Two of pydantic's own messages quote the input, which may be a secret by mistake."""
    place, message = error["loc"], error["msg"]
    if error["type"] == "extra_forbidden":
        place = place[:-1]  # the last part is the name of the field
        message = "it has a field that this server does not know"
    elif error["type"] == "union_tag_invalid":
        message = (
            f"its {error['ctx']['discriminator']} must be one of " + (error["ctx"]["expected_tags"])
        )
    return f"{'.'.join(map(str, place)) or 'the request'}: {message}"


def unavailable(message: str, retry_after: int = 10) -> HTTPException:
    """Only for a request that is turned away before anything was done: the client takes a
    Retry-After to mean that."""
    return HTTPException(503, message, {"Retry-After": str(retry_after)})


class Places:
    """How many calls may be under way or wait, in all and for each of those who ask."""

    def __init__(self, most: int, each: int, full: str):
        """Full is what one is told who gets no place."""
        self._most = most
        self._each = each
        self._full = full
        self._taken: Counter[Hashable] = Counter()

    def check(self, who: Hashable) -> None:
        if self._taken.total() >= self._most or self._taken[who] >= self._each:
            raise unavailable(self._full, 5)

    @contextmanager
    def take(self, who: Hashable) -> Iterator[None]:
        self.check(who)
        place = Counter([who])
        self._taken += place
        try:
            yield
        finally:
            self._taken -= place  # which also forgets one who has none left


def nobody() -> HTTPException:
    """For a request without a key or sign-in that is valid."""
    return HTTPException(
        401,
        "a valid key is needed, in the header 'Authorization: Bearer <key>'",
        {"WWW-Authenticate": "Bearer"},
    )


def no_build(build_id: int) -> HTTPException:
    """The same for a build that the caller may not see as for one that does not exist."""
    return HTTPException(404, f"there is no build {build_id}")


class Rights:
    """Looks again whether a caller may still do what Gate has let pass.

    A change is made in another thread call than the checks before it, and the caller may lose the
    right to it in between. So as_now() is called once more in the transaction of the change.
    """

    def __init__(self, accounts: Accounts, threads: Threads):
        self._accounts = accounts
        self._threads = threads

    def as_now(self, request: Request) -> Caller:
        """The caller, unless it has lost the right to this request since it was begun."""
        caller = self._accounts.again(request.state.caller)
        if caller is None:
            raise nobody()
        if why := access.refusal(access.rule(request.method, request.scope["path"]), caller):
            raise HTTPException(403, why)
        return caller

    async def check_again(self, request: Request) -> None:
        """For a router's dependencies: Gate has checked the caller, but before the body came,
        which can take any time."""
        if hasattr(request.state, "caller"):  # not for who signs in
            request.state.caller = await self._threads.run(self.as_now, request)


def _key(scope: Scope) -> str | None:
    """The key in the only place where it may be."""
    given = [value for name, value in scope["headers"] if name == b"authorization"]
    if len(given) != 1:
        return None
    scheme, _, key = given[0].decode("latin-1").partition(" ")
    return key.strip() if scheme.lower() == "bearer" else None


def _header(scope: Scope, wanted: bytes) -> str | None:
    values = [value for name, value in scope["headers"] if name == wanted]
    return values[0].decode("latin-1") if values else None


class _Body:
    """The body of a request, limited while it is read."""

    def __init__(
        self,
        receive: Receive,
        engine: Engine,
        length: int,
        limit: int,
        patience: float,
        total: float = math.inf,
    ):
        """Patience is for each part of the body, and total for all of it, both in seconds."""
        self._receive = receive
        self._engine = engine
        self._limit = limit
        self._patience = patience
        self._deadline = time.monotonic() + total
        self._size = 0
        self.unread = length > 0

    async def receive(self) -> Message:
        if not self.unread:
            return await self._receive()
        message = await self._next(min(self._patience, self._deadline - time.monotonic()))
        if self._engine.closing:
            raise unavailable(STOPPING)
        if message is None:
            raise HTTPException(408, "the rest of the request did not arrive")
        if self._size > self._limit:
            raise HTTPException(413, f"the request is larger than {self._limit} bytes")
        return message

    async def _next(self, seconds: float) -> Message | None:
        """None if nothing came in that time, or if the server stops meanwhile."""
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0 and not self._engine.closing:
            with suppress(TimeoutError):
                message = await asyncio.wait_for(self._receive(), min(left, CLOSING_CHECK))
                self._size += len(message.get("body", b""))
                self.unread = message["type"] == "http.request" and message.get("more_body", False)
                return message
        return None

    async def skip(self, seconds: float) -> None:
        """Read on for a while. If the connection were closed on a client that is still sending,
        its system could throw away the answer."""
        end = time.monotonic() + seconds
        while self.unread and await self._next(end - time.monotonic()):
            pass


class Gate:
    def __init__(
        self,
        app: ASGIApp,
        *,
        store: Store,
        engine: Engine,
        threads: Threads,
        limits: Limits,
        form_limit: int,
    ):
        self._app = app
        self._accounts = store.accounts
        self._engine = engine
        self._threads = threads
        self._limits = limits
        self._form_limit = form_limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            await self._http(scope, receive, send)
        elif scope["type"] == "websocket":
            await self._websocket(scope, receive, send)
        else:
            await self._app(scope, receive, send)

    async def _admit(self, scope: Scope) -> None:
        """Let a request pass if its caller may send it, and leave the caller in its state."""
        if self._engine.closing:
            raise unavailable(STOPPING)
        path = scope["path"]  # decoded, as Starlette routes by it
        is_http = scope["type"] == "http"
        who = access.rule(scope["method"] if is_http else "WEBSOCKET", path)
        # Without a key only as it was sent, so that no other spelling passes for this one.
        if who is access.Who.ANYONE and scope.get("raw_path", b"") == path.encode():
            return
        key = _key(scope)
        caller = await self._threads.run(self._accounts.identify, key) if key else None
        if caller is None:
            raise nobody()
        scope.setdefault("state", {})["caller"] = caller
        if who is None:
            if is_http and (allowed := access.methods(path)):
                raise HTTPException(405, headers={"Allow": ", ".join(allowed)})
            raise HTTPException(404)
        if why := access.refusal(who, caller):
            raise HTTPException(403, why)

    def _measure(self, scope: Scope) -> tuple[int, int]:
        """The length of a request's body and the limit for it."""
        if _header(scope, b"transfer-encoding") is not None:
            raise HTTPException(411, "the request needs a Content-Length, and may not be chunked")
        submits = scope["method"] == "POST" and scope["path"] == BUILDS
        text = _header(scope, b"content-length")
        if text is None:
            if submits:
                raise HTTPException(411, "the request needs a Content-Length")
            text = "0"
        if not (text.isascii() and text.isdecimal()):
            raise HTTPException(400, "the Content-Length is not a number")
        limit = self._form_limit if submits and is_form(scope) else self._limits.body
        if not _is_known(scope):  # anybody, who could fill the memory
            limit = min(limit, BODY_WITHOUT_KEY)
        # Compared by its digits first, as Python does not read numbers of any length.
        if len(text.lstrip("0")) > 18 or int(text) > limit:
            raise HTTPException(413, f"the request is larger than {limit} bytes")
        return int(text), limit

    async def _http(self, scope: Scope, receive: Receive, send: Send) -> None:
        began = time.monotonic()
        limits = self._limits
        # Not measured yet, but a refusal has to know whether something is to come.
        has_body = any(
            name in (b"content-length", b"transfer-encoding") and value != b"0"
            for name, value in scope["headers"]
        )
        body = _Body(receive, self._engine, int(has_body), limits.body, limits.body_patience)
        status = None

        async def reply(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message["headers"] = [*message.get("headers", ()), (b"cache-control", b"no-store")]
                if body.unread:
                    message["headers"].append((b"connection", b"close"))
            elif body.unread and not message.get("more_body", False):
                await send(message | {"more_body": True})
                await body.skip(limits.linger_with_key if _is_known(scope) else limits.linger)
                message = {"type": "http.response.body", "body": b""}
            await send(message)

        try:
            try:
                await self._admit(scope)
                length, limit = self._measure(scope)
                total = math.inf if _is_known(scope) else limits.body_time_without_key
                body = _Body(receive, self._engine, length, limit, limits.body_patience, total)
                await self._app(scope, body.receive, reply)
            except HTTPException as error:
                await error_response(error.status_code, error.detail, error.headers)(
                    scope, body.receive, reply
                )
            except ClientDisconnect:
                pass
            except asyncio.CancelledError:
                if status is not None or not self._engine.closing:
                    raise
                # uvicorn has waited long enough for this request, as for a slow GitHub.
                await error_response(503, STOPPING)(scope, body.receive, reply)
            except Exception:
                logger.exception("%s: unexpected error", _name(scope))
                if status is not None:
                    raise  # which ends the connection, as the answer is not whole
                await error_response(500, INTERNAL_ERROR)(scope, body.receive, reply)
        finally:
            seconds = time.monotonic() - began
            level = logging.DEBUG if _is_regular(scope, status) else logging.INFO
            logger.log(level, "%s %s, %.2f s", _name(scope), status or "cut off", seconds)

    async def _websocket(self, scope: Scope, receive: Receive, send: Send) -> None:
        began = time.monotonic()
        outcome = None  # the status of a refusal, or the code that it was closed with
        accepted = False

        async def refuse(status: int, message: object, headers=None) -> None:
            # An HTTP answer in place of the handshake, so the WebSocket is never opened.
            await error_response(status, message, headers)(scope, receive, note)

        async def note(message: Message) -> None:
            nonlocal outcome, accepted
            if message["type"] == "websocket.accept":
                accepted = True
                logger.info("%s accepted", _name(scope))
            elif message["type"] == "websocket.http.response.start":
                outcome = message["status"]
                message["headers"] = [*message.get("headers", ()), (b"cache-control", b"no-store")]
            elif message["type"] == "websocket.close":
                if not accepted:  # by Starlette, which knows no such path
                    return await refuse(404, "Not Found")
                outcome = message.get("code", 1000)
            await send(message)

        try:
            await self._admit(scope)
            await self._app(scope, receive, note)
        except HTTPException as error:
            await refuse(error.status_code, error.detail, error.headers)
        except Exception:
            logger.exception("%s: unexpected error", _name(scope))
            if accepted or outcome:
                raise
            await refuse(500, INTERNAL_ERROR)
        finally:
            seconds = time.monotonic() - began
            logger.info("%s closed: %s, %.2f s", _name(scope), outcome or "lost", seconds)


def _is_known(scope: Scope) -> bool:
    """Whether the request came with a valid key or sign-in."""
    return "caller" in scope.get("state", {})


def _is_regular(scope: Scope, status: int | None) -> bool:
    """Whether a request is one of very many, and went well, so that its line can be left out."""
    if status != 200:
        return False
    if scope["path"] == HEALTH or scope["path"] in PAGE_FILES:
        return True
    caller = scope.get("state", {}).get("caller")
    asks_as_page = scope["method"] == "GET" and caller is not None and caller.signed_in
    return asks_as_page and _REGULAR.fullmatch(scope["path"]) is not None


def is_form(scope: Scope) -> bool:
    kind = _header(scope, b"content-type") or ""
    return kind.partition(";")[0].strip().lower() == "multipart/form-data"


def _name(scope: Scope) -> str:
    """A request in the log: without its query and headers, which may hold a key by mistake."""
    # As it was sent, where what is special is encoded, so that it cannot forge a line.
    path = (scope.get("raw_path") or b"?").decode("ascii", "backslashreplace")
    if "/downloads/" in scope["path"].lower():  # also if it is not quite the right address
        path = f"{DOWNLOADS}/…"  # without the secret, with which anybody could download
    host = (scope.get("client") or ["unknown"])[0]
    caller = scope.get("state", {}).get("caller")
    return (
        f"{host}{f' {_caller_name(caller)}' if caller else ''} {scope.get('method', 'WebSocket')} "
        f"{path[:PATH_LIMIT]}"
    )


def _caller_name(caller: Caller) -> str:
    if caller.signed_in:
        return caller.user
    return f"{caller.client} ({caller.user})" if caller.user else caller.client

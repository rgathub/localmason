"""The HTTP and WebSocket API, and the server program.

Everything here is async and runs on one thread. What can block, which is everything that asks
the store, the engine, a log, the disk or Docker, goes through Threads.
"""

import asyncio
import logging
import os
import re
import shutil
import socket
import sqlite3
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from typing import Annotated

import uvicorn
from fastapi import FastAPI, Query, Request, Response, WebSocket
from fastapi.exceptions import RequestValidationError, WebSocketRequestValidationError
from starlette.exceptions import HTTPException
from starlette.websockets import WebSocketDisconnect, WebSocketState
from uvicorn.protocols.http.h11_impl import H11Protocol

from localmason.protocol import (
    CLOSE_BAD_KEY,
    CLOSE_FAILED,
    CLOSE_FINISHED,
    CLOSE_NO_BUILD,
    CLOSE_STOPPING,
    COMMAND_ARGUMENTS,
    FINAL,
    BuildDetail,
    BuildView,
    LogChunk,
    State,
)
from localmason.server.account_api import account_routes
from localmason.server.accounts import DEFAULT_ADMIN, AccountError, Caller, NoSuchUser
from localmason.server.admin import DEFAULT_CONFIG
from localmason.server.artifact_api import artifact_routes
from localmason.server.artifacts import check_folder
from localmason.server.config import Config, ConfigError, Project, check_own_limits, load_config
from localmason.server.database import DATABASE_NAME
from localmason.server.engine import ConflictError, Engine, RequestError
from localmason.server.github import GitHub
from localmason.server.http import (
    API,
    BUILDS,
    HEALTH,
    BuildId,
    Gate,
    Limits,
    Places,
    Rights,
    Threads,
    error_response,
    explain,
    no_build,
)
from localmason.server.pages import page_routes
from localmason.server.queue_api import queue_routes
from localmason.server.runner import DockerRunner
from localmason.server.storage_api import storage_routes
from localmason.server.store import QueueFull, Store, unknown_project
from localmason.server.uploads import FRAMING, Submissions
from localmason.source import SourceError

CONNECTIONS = 500  # at once, so that they cannot use up the server's memory and open files
REFS_AT_ONCE = 16  # questions to GitHub about a ref, as each may wait for it
REFS_PER_USER = 4  # of these, so that one user cannot keep out the others
IDLE_PATIENCE = 60  # seconds for a connection to send a request, or to take the last answer
HEADER_LIMIT = 64 * 1024  # bytes: a long command is part of the address of /passes
CLOSE_PATIENCE = 3  # seconds for a WebSocket's last message to go out before it is closed
FINISH_CLOSE_PATIENCE = 60  # the same after the whole log, which a slow client is still reading
FINISH_PATIENCE = 4  # seconds for open requests to finish when the server stops

Offset = Annotated[int, Query(ge=0, le=2**63 - 1)]
ObjectId = Annotated[str | None, Query(pattern=r"^[0-9a-f]{40}$")]

FOLDER_PATIENCE = 60  # seconds for the folder of files to answer at the start

logger = logging.getLogger(__name__)


# Reading


class DockerHealth:
    """Asks Docker at most once at a time, however many want to know and however long it takes."""

    def __init__(self, engine: Engine, limits: Limits):
        self._engine = engine
        self._limits = limits
        self._thread = Threads(1)
        self._check: asyncio.Task[bool] | None = None
        self._works = False
        self._known_until = 0.0

    async def works(self) -> bool:
        if self._check is None:
            if time.monotonic() < self._known_until:
                return self._works
            self._check = asyncio.create_task(self._ask())
        check = self._check
        await asyncio.wait({check}, timeout=self._limits.health_patience)
        return check.done() and check.result()

    async def _ask(self) -> bool:
        try:
            self._works = await self._thread.run(self._engine.docker_works)
        except Exception:
            logger.exception("could not ask Docker whether it works")
            self._works = False
        self._known_until = time.monotonic() + self._limits.health_reuse
        self._check = None
        return self._works


class Reader:
    """What the store and the logs tell a caller about builds. Its methods block."""

    def __init__(self, config: Config, store: Store, engine: Engine, github: GitHub):
        self._config = config
        self._store = store
        self._engine = engine
        self._github = github

    def detail(self, caller: Caller, build_id: int) -> BuildDetail | None:
        view = self._store.visible(build_id, caller)
        if view is None:
            return None
        return BuildDetail(**view.model_dump(), tail=self._engine.log(build_id).tail(30))

    def look(
        self, caller: Caller, build_id: int, offset: int, limit: int
    ) -> tuple[BuildView, LogChunk] | None:
        """A build, and its log from an offset on."""
        # The build comes first: if it has ended, its log is whole.
        view = self._store.visible(build_id, caller)
        if view is None:
            return None
        log = self._engine.log(build_id)
        size = log.size
        # Past the end nothing is read, as not every system can look there.
        text, after = log.read(offset, limit) if offset < size else ("", offset)
        # Without text there is no more to come, even if a broken character is left.
        complete = view.state in FINAL and (after >= size or not text)
        return view, LogChunk(offset=offset, next_offset=after, text=text, complete=complete)

    def find_pass(
        self,
        caller: Caller,
        project: str,
        command: list[str],
        *,
        tree: str | None = None,
        commit: str | None = None,
    ) -> BuildView | None:
        """By one of tree and commit."""
        settings = self._project(caller, project)
        # By its tree, so that a pass of the same files counts however they were sent.
        if commit is not None:
            tree = self._store.tree_of_commit(caller, commit)
        return tree and self._store.find_pass(caller, project, tree, command, settings.version)

    def _project(self, caller: Caller, name: str) -> Project:
        settings = self._config.projects.get(name)
        if settings is None or not caller.may_use(name):
            raise RequestError(unknown_project(name))
        return settings

    def repository(self, caller: Caller, project: str) -> str:
        """The project's repository on GitHub. The only method here that does not block."""
        repo = self._project(caller, project).github
        if repo is None:
            raise RequestError(f"project {project} has no GitHub repository")
        return repo

    def tree_of_ref(self, repo: str, ref: str) -> str:
        """Ask GitHub."""
        try:
            return self._github.tree_of(repo, ref)
        except SourceError as error:
            raise RequestError(str(error)) from error


# Following


class Follower:
    """Sends one build to one WebSocket.

    Each message waits until the client has taken most of the one before, so a slow client costs
    the memory of about one message.
    """

    def __init__(
        self,
        websocket: WebSocket,
        build_id: int,
        offset: int,
        *,
        reader: Reader,
        store: Store,
        engine: Engine,
        threads: Threads,
        limits: Limits,
    ):
        self._websocket = websocket
        self._build_id = build_id
        self._offset = offset
        self._reader = reader
        self._store = store
        self._engine = engine
        self._threads = threads
        self._limits = limits
        self._caller: Caller = websocket.state.caller  # as it was at the last check
        self._refusal: int | None = None  # the code to close with, once a check has found one

    async def run(self) -> None:
        try:
            await self._websocket.accept()
        except OSError:  # it is gone already
            return
        # Beside each other, as sending can wait for a slow client.
        sending = asyncio.create_task(self._send_changes())
        # A refusal comes first: it has cancelled the sending, which then has no result.
        tasks = [
            asyncio.create_task(self._until_refused(sending)),
            sending,
            asyncio.create_task(self._until_gone()),
        ]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            code = next(task for task in tasks if task.done()).result()
        except WebSocketDisconnect:
            code = None
        except Exception:
            logger.exception("build %s: could not go on sending it", self._build_id)
            code = CLOSE_FAILED
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        # A close can be sent only once, even if the client never took the first one.
        if code is not None and self._websocket.application_state is WebSocketState.CONNECTED:
            await self._close(code, CLOSE_PATIENCE)

    async def _close(self, code: int, patience: float) -> None:
        with suppress(TimeoutError, WebSocketDisconnect):
            async with asyncio.timeout(patience):
                await self._websocket.close(code)

    async def _send_changes(self) -> int | None:
        """The state first, then what changes, then the final state and the rest of the log.

        Returns the refusal if a check has left one, as it may see that before it is cancelled.
        Closes the connection itself, so that the long wait for a slow client still ends when
        a check refuses the caller, the client is gone or the server stops.
        """
        sent = None
        while True:
            found = await self._threads.run(
                self._reader.look,
                self._caller,
                self._build_id,
                self._offset,
                self._limits.event_chunk,
            )
            if self._refusal is not None:
                return self._refusal
            if found is None:  # which may be only because the caller has changed since the check
                if code := await self._threads.run(self._check):
                    return await self._close(code, FINISH_CLOSE_PATIENCE)
                continue
            view, chunk = found
            if view != sent:
                await self._send({"type": "state", "build": view.model_dump(mode="json")})
                sent = view
            if chunk.text:
                if self._refusal is not None:
                    return self._refusal
                await self._send({"type": "log", "chunk": chunk.model_dump(mode="json")})
            self._offset = chunk.next_offset
            if chunk.complete:
                return await self._close(CLOSE_FINISHED, FINISH_CLOSE_PATIENCE)
            if not chunk.text:
                await asyncio.sleep(self._limits.poll)

    async def _send(self, message: dict) -> None:
        await self._websocket.send_json(message)

    async def _until_refused(self, sending: asyncio.Task) -> int:
        """Until the server stops, or the caller may no longer follow the build."""
        next_check = 0.0
        while not self._engine.closing:
            if time.monotonic() >= next_check:
                if code := await self._threads.run(self._check):
                    sending.cancel()  # which may be waiting for a slow client
                    return code
                next_check = time.monotonic() + self._limits.key_check
            await asyncio.sleep(self._limits.poll)
        return CLOSE_STOPPING

    def _check(self) -> int | None:
        """Look at the caller's rights as they are now. Returns the code to close with, if any.

        Leaves it in a field as well, so that nothing more is sent before the loop gets to it.
        """
        caller = self._store.accounts.again(self._caller)
        while caller is not None:
            self._caller = caller
            if self._store.visible(self._build_id, caller) is not None:
                return None
            # The caller and the build may have changed between the two looks, as when a key is
            # given away. So the build is hidden only from a caller that is still the same.
            caller = self._store.accounts.again(caller)
            if caller == self._caller:
                self._refusal = CLOSE_NO_BUILD
                return self._refusal
        self._refusal = CLOSE_BAD_KEY
        return self._refusal

    async def _until_gone(self) -> None:
        """Read what the client sends, which means nothing, until it is gone."""
        while (await self._websocket.receive())["type"] != "websocket.disconnect":
            pass


# The app


def create_app(
    config: Config,
    store: Store,
    engine: Engine,
    github: GitHub,
    *,
    limits: Limits = Limits(),  # noqa: B008 - it is immutable
) -> FastAPI:
    # Without the interactive pages and the description they are made from.
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False)
    threads = Threads(40)
    # Apart from the others, as each may wait for GitHub. As many as there are places, so that no
    # question waits for its turn, perhaps for a client that is gone.
    asking = Threads(REFS_AT_ONCE)
    asked = Places(
        REFS_AT_ONCE,
        REFS_PER_USER,
        "the server is asking GitHub about other refs: try again shortly",
    )
    rights = Rights(store.accounts, threads)
    submissions = Submissions(config, engine, threads, limits)
    reader = Reader(config, store, engine, github)
    docker = DockerHealth(engine, limits)
    app.add_middleware(
        Gate,
        store=store,
        engine=engine,
        threads=threads,
        limits=limits,
        form_limit=config.upload_limit + limits.body + FRAMING,
    )

    def found[T](value: T | None, build_id: int) -> T:
        if value is None:
            raise no_build(build_id)
        return value

    @app.exception_handler(HTTPException)  # Starlette's own, so for unknown paths as well
    async def http_error(request: Request, error: HTTPException) -> Response:
        return error_response(error.status_code, error.detail, error.headers)

    @app.exception_handler(RequestError)
    async def refused(request: Request, error: RequestError) -> Response:
        return error_response(422, error)

    @app.exception_handler(QueueFull)
    async def queue_full(request: Request, error: QueueFull) -> Response:
        # With Retry-After, as nothing was done: see unavailable() in http.py.
        return error_response(503, error, {"Retry-After": "30"})

    @app.exception_handler(ConflictError)
    async def conflict(request: Request, error: ConflictError) -> Response:
        return error_response(409, error)

    @app.exception_handler(AccountError)
    async def refused_account(request: Request, error: AccountError) -> Response:
        return error_response(404 if isinstance(error, NoSuchUser) else 422, error)

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, error: RequestValidationError) -> Response:
        return error_response(422, explain(error.errors()))

    @app.exception_handler(WebSocketRequestValidationError)
    async def invalid_websocket(
        websocket: WebSocket, error: WebSocketRequestValidationError
    ) -> None:
        await websocket.send_denial_response(error_response(422, explain(error.errors())))

    @app.get(HEALTH)
    async def health() -> dict[str, str]:
        if not await docker.works():
            raise HTTPException(503, "Docker does not answer")
        return {"status": "ok"}

    @app.post(BUILDS)
    async def submit(request: Request, response: Response) -> BuildView:
        view, is_new = await submissions.take(request)
        response.status_code = 201 if is_new else 200
        return view

    @app.get(BUILDS)
    async def list_builds(
        request: Request,
        project: str | None = None,
        state: State | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        finished: bool = False,
        user: str | None = None,
    ) -> list[BuildView]:
        return await threads.run(
            store.list, request.state.caller, project, state, limit, finished, user
        )

    @app.get(BUILDS + "/{build_id}")
    async def get_build(request: Request, build_id: BuildId) -> BuildDetail:
        detail = await threads.run(reader.detail, request.state.caller, build_id)
        return found(detail, build_id)

    @app.get(BUILDS + "/{build_id}/logs")
    async def get_log(request: Request, build_id: BuildId, offset: Offset = 0) -> LogChunk:
        look = await threads.run(
            reader.look, request.state.caller, build_id, offset, limits.log_chunk
        )
        return found(look, build_id)[1]

    @app.post(BUILDS + "/{build_id}/cancel")
    async def cancel(request: Request, build_id: BuildId) -> BuildView:
        def try_to() -> BuildView | None:
            with suppress(KeyError):
                return engine.cancel(build_id, request.state.caller)

        return found(await threads.run(try_to), build_id)

    @app.websocket(BUILDS + "/{build_id}/events")
    async def follow(websocket: WebSocket, build_id: BuildId, offset: Offset = 0) -> None:
        await Follower(
            websocket,
            build_id,
            offset,
            reader=reader,
            store=store,
            engine=engine,
            threads=threads,
            limits=limits,
        ).run()

    @app.get(API + "/passes")
    async def get_pass(
        request: Request,
        project: str,
        command: Annotated[list[str], Query(min_length=1, max_length=COMMAND_ARGUMENTS)],
        tree: ObjectId = None,
        commit: ObjectId = None,
        ref: str | None = None,
    ) -> BuildView:
        if [tree, commit, ref].count(None) != 2:
            raise HTTPException(422, "give either a tree, a commit or a ref")

        caller = request.state.caller
        if ref is not None:
            repo = reader.repository(caller, project)
            with asked.take(caller.user_id):
                tree = await asking.run(reader.tree_of_ref, repo, ref)

        def find() -> BuildView | None:
            # GitHub may have taken long, and the caller may have lost its rights meanwhile.
            now = caller if ref is None else rights.as_now(request)
            return reader.find_pass(now, project, command, tree=tree, commit=commit)

        view = await threads.run(find)
        if view is None:
            raise HTTPException(404, "no build of these files passed with this command")
        return view

    app.include_router(account_routes(config, store, engine, threads))
    app.include_router(queue_routes(config, store, engine, threads))
    app.include_router(artifact_routes(store, engine, threads, limits))
    app.include_router(storage_routes(config, store, engine, threads))
    app.include_router(page_routes())
    return app


# The program


class StartError(Exception):
    """The server cannot start. The message says why."""


class Connection(H11Protocol):
    """Closes a connection that keeps a request coming for ever, which uvicorn would let anybody
    do, and takes no more than so many at once."""

    def connection_made(self, transport: asyncio.Transport) -> None:
        super().connection_made(transport)
        self._idle_since = time.monotonic()
        if len(self.connections) > CONNECTIONS:
            transport.abort()
        else:
            self.loop.call_later(IDLE_PATIENCE, self._check_idle)

    def on_response_complete(self) -> None:
        self._idle_since = time.monotonic()
        super().on_response_complete()

    def _check_idle(self) -> None:
        if self not in self.connections:  # closed, or a WebSocket by now
            return
        idle = self.cycle is None or self.cycle.response_complete
        if idle and time.monotonic() - self._idle_since >= IDLE_PATIENCE:
            self.transport.abort()
        else:
            self.loop.call_later(IDLE_PATIENCE, self._check_idle)


def web_config(app: FastAPI, **options) -> uvicorn.Config:
    values = {
        "http": Connection,
        "ws": "websockets-sansio",
        "loop": "asyncio",
        "lifespan": "off",
        "workers": 1,
        "log_config": None,
        "access_log": False,  # it would show queries: Gate logs the requests
        "proxy_headers": False,
        "server_header": False,
        "h11_max_incomplete_event_size": HEADER_LIMIT,
        "ws_max_size": HEADER_LIMIT,  # clients have nothing to send
        "ws_per_message_deflate": False,
        "ws_ping_interval": 20,
        "ws_ping_timeout": 20,
        "timeout_graceful_shutdown": FINISH_PATIENCE,
    }
    return uvicorn.Config(app, **values | options)


class WebServer(uvicorn.Server):
    """Starts the engine before the first request, and closes it before the last ones end.

    When the machine shuts down, it ends the builds and this server together. A build that ends
    after the engine has closed is not recorded, and the next start finds out why it ended.
    """

    def __init__(self, config: uvicorn.Config, engine: Engine):
        super().__init__(config)
        self._engine = engine
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closing: asyncio.Task | None = None

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        self._loop = asyncio.get_running_loop()
        await self._engine.start()
        await super().startup(sockets)
        for sock in sockets or ():
            host, port = sock.getsockname()[:2]
            logger.info("listening on %s:%s", host, port)

    def handle_exit(self, sig: int, frame: object) -> None:
        super().handle_exit(sig, frame)
        if self._loop:  # at once, and not when uvicorn next looks
            self._loop.call_soon_threadsafe(self._close_engine)

    def _close_engine(self) -> None:
        if self._closing is None:
            logger.info("stopping: builds that run go on without this server")
            self._closing = asyncio.create_task(self._engine.close())

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        self._close_engine()
        try:
            await self._closing
        except Exception:
            logger.exception("could not close the engine")
        await super().shutdown(sockets)
        # Or uvicorn sends itself the signal once more, and the process ends before it is done.
        self._captured_signals.clear()


def listen(host: str, port: int) -> socket.socket:
    """Take the port. Nobody can connect before the web server begins to listen on it."""
    sock = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET)
    try:
        if os.name != "nt":  # where it would let a second server have the same port
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
    except OSError as error:
        sock.close()
        raise StartError(f"cannot listen on {host}, port {port}: {error}") from error
    return sock


def address() -> tuple[str, int]:
    port = os.environ.get("LOCALMASON_PORT") or "8090"
    if not re.fullmatch(r"[0-9]{1,5}", port) or int(port) > 65535:
        raise StartError("LOCALMASON_PORT must be a port number")
    return os.environ.get("LOCALMASON_HOST") or "0.0.0.0", int(port)


@contextmanager
def only_server(data_dir: Path) -> Iterator[None]:
    """Refuse to be the second server on a data folder. The system drops the lock with the
    process, however that ends."""
    try:
        file = (data_dir / "server.lock").open("ab")
    except OSError as error:
        raise StartError(f"cannot use the data folder: {error}") from error
    with file:
        try:
            if os.name == "nt":
                import msvcrt

                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError):
            raise StartError(f"another server is using the data folder {data_dir}") from None
        except OSError as error:
            raise StartError(f"cannot lock the data folder {data_dir}: {error}") from error
        yield


class _Formatter(logging.Formatter):
    """Takes out keys and sign-ins, should one get into a message in spite of all."""

    def format(self, record: logging.LogRecord) -> str:
        return re.sub(r"(lms?_)[\w-]{20,}", r"\1...", super().format(record))


def _set_up_logging() -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    # These log every request or connection, uvicorn with its query.
    for name in ("uvicorn.error", "httpx", "httpcore", "docker", "urllib3"):
        logging.getLogger(name).setLevel(logging.WARNING)
    logging.getLogger("python_multipart").setLevel(logging.ERROR)  # it quotes bad forms


def check_files_folder(folder: Path, patience: float = FOLDER_PATIENCE) -> None:
    """Check the folder for files of builds, but do not wait for ever for a share that hangs."""
    logger.info("checking the folder for files of builds, %s", folder)
    errors: list[Exception] = []

    def check() -> None:
        try:
            check_folder(folder)
        except Exception as error:
            errors.append(error)

    thread = threading.Thread(target=check, name="check of the folder", daemon=True)
    thread.start()
    thread.join(patience)
    if thread.is_alive():
        raise StartError(
            f"artifacts_dir: the folder {folder} did not answer within {patience:g} seconds"
        )
    if errors:
        raise errors[0]


def _run() -> None:
    config = load_config(Path(os.environ.get("LOCALMASON_CONFIG") or DEFAULT_CONFIG))
    check_own_limits(config)
    if config.artifacts_dir:
        check_files_folder(config.artifacts_dir)
    host, port = address()
    try:
        github = GitHub(
            os.environ.get("LOCALMASON_GITHUB_TOKEN"), max_unpacked=config.unpacked_limit
        )
    except ValueError as error:
        raise StartError(str(error)) from None
    with (
        only_server(config.data_dir),
        closing(Store(config.data_dir / DATABASE_NAME)) as store,
        listen(host, port) as sock,
    ):
        store.accounts.create_default_admin()
        if store.accounts.has_default_password():
            logger.warning(
                "the account %s still has the default password, so anybody on the network can take "
                "it over: sign in and choose another, or run: localmason-admin user reset %s",
                DEFAULT_ADMIN,
                DEFAULT_ADMIN,
            )
        engine = Engine(
            config,
            store,
            DockerRunner(config),
            github,
            lambda: shutil.disk_usage(config.data_dir).free,
        )
        WebServer(web_config(create_app(config, store, engine, github)), engine).run([sock])


def main() -> int:
    _set_up_logging()
    try:
        _run()
    except (ConfigError, StartError) as error:
        logger.error("cannot start: %s", error)
    except sqlite3.Error as error:
        logger.error("cannot use the database in the data folder: %s", error)
    except Exception:
        logger.exception("the server failed")
    else:
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())

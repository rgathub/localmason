"""The connection to the server: requests, trying again, and following a build.

Every call that can block runs in a daemon thread, or waits for a moment at a time: on Windows
Ctrl+C does not end a wait for a socket.
"""

import hashlib
import json
import queue
import re
import socket
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import TypeAdapter, ValidationError
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException
from websockets.sync.client import connect

from localmason.protocol import (
    CLOSE_BAD_KEY,
    CLOSE_FINISHED,
    CLOSE_NO_BUILD,
    FINAL,
    Artifacts,
    BuildDetail,
    BuildRequest,
    BuildView,
    LogChunk,
    State,
)

BUILDS = "/api/v1/builds"
PASSES = "/api/v1/passes"
MESSAGE_LIMIT = 8 * 1024**2  # bytes: 256 KB of log can be six times as long in JSON
SOCKET_FAILURES = 3  # in a row, before the state is asked for instead
DOWNLOAD_TRIES = 3  # of a zip that arrives broken
DOWNLOAD_CHUNK = 1024**2  # bytes
LONG_ADDRESS = 60_000  # characters, from which on a server may refuse to read it


@dataclass(frozen=True)
class Timing:
    """Seconds. Tests use shorter ones."""

    step: float = 0.1  # the longest wait that Ctrl+C cannot end
    connect: float = 10
    transfer: float = 60  # without any of a request being taken
    answer: float = 15  # of one attempt
    answer_submission: float = 120  # as the server may have to ask GitHub first
    answer_download: float = 90  # for each part, as the server's disk may have to start first
    retry: float = 2  # before the second attempt, and twice as long before each later one
    retry_most: float = 15
    retry_after_most: float = 120  # whatever the server asks for
    # For how long to try again, from the first trouble on:
    lookup: float = 15
    submit: float = 120
    submit_busy: float = 600  # while the server says that it cannot take a build now
    poll: float = 2
    lost: float = 300  # following without any answer


class ClientError(Exception):
    """Trouble that is explained by its message, with the exit code for it."""

    code = 120

    def __init__(self, message: str, *, uncertain: bool = False):
        super().__init__(message)
        self.uncertain = uncertain  # whether the server may have done what it was asked


class Unavailable(ClientError):
    """The server cannot be reached, or fails."""


class Refused(ClientError):
    """Asking again would not help."""

    code = 123

    def __init__(self, message: str, status: int | None = None, *, explained: bool = True):
        super().__init__(message)
        self.status = status
        self.explained = explained  # by a LocalMason server, and not by something before it


class _Lost(Exception):
    """The WebSocket ended before the build did."""


class _Broken(Exception):
    """A download did not arrive as it is on the server."""


class _NoSocket(Exception):
    """The server, or something before it, takes no WebSocket."""


def duration(seconds: float) -> str:
    minutes, seconds = divmod(max(0, round(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours} h {minutes} min"
    return f"{minutes} min {seconds} s" if minutes else f"{seconds} s"


def check_url(url: str) -> str:
    """The address without a slash at its end. The messages do not quote it, as it may hold a
    password."""
    try:
        parts = urlsplit(url)
        valid = parts.scheme in ("http", "https") and parts.hostname and parts.port != 0
        httpx.URL(url)
    except (ValueError, httpx.InvalidURL):
        valid = False
    if not valid or re.search(r"[^!-~]|\\", url):
        raise Refused("LOCALMASON_URL is not an address such as http://server:8090")
    if "@" in parts.netloc:
        raise Refused("LOCALMASON_URL may not hold a user name or password")
    if "?" in url or "#" in url:
        raise Refused("LOCALMASON_URL may not have a query or fragment")
    return f"{parts.scheme}{url[len(parts.scheme) :]}".rstrip("/")  # the scheme in lower case


class Api:
    """Raises Refused and Unavailable, and nothing else for expected trouble.

    notice is told what the user should know while waiting, and idle is called again and again.
    """

    def __init__(
        self,
        url: str,
        key: str,
        *,
        timing: Timing | None = None,
        notice: Callable[[str], None] = lambda text: None,
        idle: Callable[[], None] = lambda: None,
    ):
        self.url = check_url(url)
        if not re.fullmatch(r"[!-~]+", key):
            raise Refused("LOCALMASON_KEY holds a space, line break or other unusual character")
        self.timing = timing or Timing()
        self.notice = notice
        self.idle = idle
        self.headers = {"Authorization": f"Bearer {key}"}
        # Neither redirects nor the proxies and .netrc of the environment: each could send the
        # key elsewhere, or replace it.
        self._http = httpx.Client(
            headers=self.headers,
            trust_env=False,
            follow_redirects=False,
            timeout=self._timeout(self.timing.answer),
        )

    def _timeout(self, answer: float) -> httpx.Timeout:
        return httpx.Timeout(answer, connect=self.timing.connect, write=self.timing.transfer)

    def __enter__(self) -> "Api":
        return self

    def __exit__(self, *_: object) -> None:
        self._http.close()

    # Waiting

    def call[T](self, blocking: Callable[[], T]) -> T:
        """Run it in a thread, which is left behind if the wait is interrupted."""
        outcome: queue.SimpleQueue = queue.SimpleQueue()

        def work() -> None:
            try:
                outcome.put((blocking(), None))
            except BaseException as error:
                outcome.put((None, error))

        threading.Thread(target=work, daemon=True).start()
        while True:
            try:
                result, error = outcome.get(timeout=self.timing.step)
            except queue.Empty:
                self.idle()
                continue
            if error:
                raise error
            return result

    def pause(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            time.sleep(min(left, self.timing.step))
            self.idle()

    # Requests

    def _send(self, method: str, path: str, **options: Any) -> httpx.Response:
        return self.call(lambda: self._http.request(method, self.url + path, **options))

    def _ask(
        self, send: Callable[[], httpx.Response], patience: float, busy: float | None = None
    ) -> httpx.Response:
        """The answer. After trouble it tries again for so many seconds. With busy, a server that
        answers 503 gets so many instead, and other trouble in between has its own time: a server
        that was busy for long and then drops one connection is asked again."""
        overall = patience if busy is None else busy
        began = began_other = told = None  # when all trouble began, and the present other trouble
        uncertain = False
        delay = self.timing.retry
        while True:
            wait, waits_for_server = delay, False
            try:
                response = send()
            except httpx.RequestError as error:
                never_there = isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout))
                uncertain = uncertain or not never_there
                problem = f"no answer from the server at {self.url} ({_reason(error)})"
            else:
                if response.status_code != 408 and response.status_code < 500:
                    try:
                        return _accepted(response)
                    except Refused as refusal:
                        refusal.uncertain = uncertain
                        raise
                uncertain = uncertain or not _had_no_room(response)
                said = _error_in(response) or f"HTTP status {response.status_code}"
                problem = f"the server cannot do this now: {said}"
                if response.status_code == 503:
                    waits_for_server = busy is not None
                    wait = self._retry_after(response) or delay
            now = time.monotonic()
            began = began or now
            left = overall - (now - began)
            if waits_for_server:
                began_other = None
            else:
                began_other = began_other or now
                left = min(left, patience - (now - began_other))
            if left <= 0:
                raise Unavailable(problem, uncertain=uncertain)
            if problem != told:
                self.notice(f"{problem}. Trying again for up to {duration(left)}.")
                told = problem
            self.pause(min(wait, left))
            delay = min(delay * 2, self.timing.retry_most)

    def _retry_after(self, response: httpx.Response) -> float | None:
        text = response.headers.get("Retry-After", "")
        if not re.fullmatch(r"[0-9]{1,9}", text):
            return None
        return min(int(text), self.timing.retry_after_most)

    def _get[T](self, kind: type[T], path: str, patience: float | None = None, **params: Any) -> T:
        wanted = {name: value for name, value in params.items() if value is not None}
        patience = self.timing.lookup if patience is None else patience
        return _read(kind, self._ask(lambda: self._send("GET", path, params=wanted), patience))

    def check(self) -> None:
        """Whether there is a LocalMason server at the address that takes the key."""
        try:
            self.list(limit=1)
        except Refused as refusal:
            if refusal.status == 401:
                raise Refused("the server does not accept the key in LOCALMASON_KEY", 401) from None
            if refusal.status == 404 or not refusal.explained:
                raise self._not_localmason() from None
            raise
        except _BadAnswer as answer:
            if answer.is_json:
                raise
            raise self._not_localmason() from None

    def _not_localmason(self) -> Refused:
        return Refused(f"there is no LocalMason server at {self.url}: check LOCALMASON_URL")

    def submit(self, request: BuildRequest, source: Path | None) -> BuildView:
        """Queue a build, once, however often it has to be sent."""
        timeout = self._timeout(self.timing.answer_submission)

        def send() -> httpx.Response:
            if source is None:
                build = request.model_dump(mode="json")
                return self._send("POST", BUILDS, json=build, timeout=timeout)
            # Closed here also if the wait is interrupted, so that the file can be deleted.
            with source.open("rb") as file:
                return self._send(
                    "POST",
                    BUILDS,
                    data={"request": request.model_dump_json()},
                    files={"source": ("source.zip", file, "application/zip")},
                    timeout=timeout,
                )

        response = self._ask(send, self.timing.submit, self.timing.submit_busy)
        try:
            return _read(BuildView, response)
        except _BadAnswer as error:
            error.uncertain = True
            raise

    def get(self, build_id: int, patience: float | None = None) -> BuildDetail:
        return self._get(BuildDetail, f"{BUILDS}/{build_id}", patience)

    def logs(self, build_id: int, offset: int = 0, patience: float | None = None) -> LogChunk:
        return self._get(LogChunk, f"{BUILDS}/{build_id}/logs", patience, offset=offset)

    def list(
        self, project: str | None = None, state: State | None = None, limit: int | None = None
    ) -> list[BuildView]:
        return self._get(list[BuildView], BUILDS, project=project, state=state, limit=limit)

    def cancel(self, build_id: int) -> BuildView:
        path = f"{BUILDS}/{build_id}/cancel"
        try:
            return _read(BuildView, self._ask(lambda: self._send("POST", path), self.timing.lookup))
        except Refused as refusal:
            if refusal.status == 409 and refusal.uncertain:  # an earlier attempt may have done it
                view = self.get(build_id)
                if view.state is State.CANCELLED:
                    return view
            raise

    def download(self, build_id: int, wanted: Artifacts, out: Path) -> None:
        """Write the zip with the files of a build to a new file, whole and with the right
        checksum. One that breaks off is asked for again, from the start."""
        for left in reversed(range(DOWNLOAD_TRIES)):
            try:
                return self._download(build_id, wanted, out)
            except _Broken as error:
                problem = f"the download of the files broke off: {error}"
            if not left:
                raise Unavailable(f"{problem}. That was attempt {DOWNLOAD_TRIES}")
            self.notice(f"{problem}. Trying again from the start.")
            self.pause(self.timing.retry)

    def _download(self, build_id: int, wanted: Artifacts, out: Path) -> None:
        request = self._http.build_request(
            "GET",
            f"{self.url}{BUILDS}/{build_id}/artifacts",
            headers={"Accept-Encoding": "identity"},  # the checksum is that of the zip itself
            timeout=self._timeout(self.timing.answer_download),
        )

        def send() -> httpx.Response:
            response = self._http.send(request, stream=True)
            if response.status_code != 200:
                response.read()  # for what it says
            return response

        response = self._ask(lambda: self.call(send), self.timing.lookup, self.timing.submit_busy)
        digest = hashlib.sha256()
        size = 0
        try:
            parts = response.iter_raw(DOWNLOAD_CHUNK)
            with out.open("wb") as file:
                while part := self.call(lambda: next(parts, b"")):
                    size += len(part)
                    if size > wanted.size:
                        raise _Broken("the server sent more than it had announced")
                    digest.update(part)
                    file.write(part)
        except (httpx.RequestError, httpx.StreamError) as error:
            raise _Broken(_reason(error)) from None
        finally:
            response.close()
        if size != wanted.size:
            raise _Broken(f"only {size} of {wanted.size} bytes arrived")
        if digest.hexdigest() != wanted.sha256:
            raise _Broken("what arrived does not have the right checksum")

    def find_pass(self, project: str, tree: str, command: Sequence[str]) -> BuildView | None:
        too_long = Refused("the command is too long to look up: the server cannot read the request")
        params = {"project": project, "tree": tree, "command": command}
        try:
            length = len(str(httpx.URL(self.url + PASSES, params=params)))
            view = self._get(BuildView, PASSES, **params)
        except httpx.InvalidURL:
            raise too_long from None
        except Refused as refusal:
            if refusal.status in (400, 414, 431) and not refusal.explained:
                raise too_long from None
            # Any other 404 means that this server cannot be asked.
            if refusal.status == 404 and refusal.explained and str(refusal) != "Not Found":
                return None
            raise
        except Unavailable:
            if length >= LONG_ADDRESS:  # the connection can end before the answer is read
                raise too_long from None
            raise
        if view.state is not State.PASSED or view.tree != tree:
            raise _BadAnswer()
        return view

    def follow(self, build_id: int, offset: int = 0) -> Iterator[BuildView | LogChunk]:
        """The build whenever it changes, and its log, until both are complete."""
        return _Follower(self, build_id, offset).run()


class _BadAnswer(Unavailable):
    """An answer that is not what a LocalMason server sends."""

    def __init__(self, *, is_json: bool = True) -> None:
        super().__init__(
            "the server sent an answer that this client cannot read: "
            "their versions may be too far apart"
        )
        self.is_json = is_json  # if not, it is hardly a LocalMason server


def _reason(error: Exception) -> str:
    return " ".join(str(error).split())[:200] or type(error).__name__


def _error_in(response: httpx.Response) -> str | None:
    try:
        said = response.json()["error"]
    except (ValueError, KeyError, TypeError, RecursionError):
        return None
    return said if isinstance(said, str) else None


def _had_no_room(response: httpx.Response) -> bool:
    """Whether a LocalMason server says that it turned the request away before doing anything.

    It gives a Retry-After only then: see unavailable() in server/http.py."""
    return (
        response.status_code == 503
        and "Retry-After" in response.headers
        and _error_in(response) is not None
    )


def _accepted(response: httpx.Response) -> httpx.Response:
    status = response.status_code
    if 200 <= status < 300:
        return response
    if 300 <= status < 400:
        raise Refused(
            "the server sent a redirect, which is not followed: check LOCALMASON_URL", status
        )
    said = _error_in(response)
    raise Refused(
        said or f"the server refused the request with HTTP status {status}",
        status,
        explained=said is not None,
    )


def _read[T](kind: type[T], response: httpx.Response) -> T:
    try:
        return TypeAdapter(kind).validate_json(response.content)
    except ValidationError as error:
        is_json = error.errors()[0]["type"] != "json_invalid"
        raise _BadAnswer(is_json=is_json) from None


class _Follower:
    def __init__(self, api: Api, build_id: int, offset: int):
        self._api = api
        self._id = build_id
        self._offset = offset
        self._view: BuildView | None = None
        self._heard = time.monotonic()
        self._told = False  # that the connection was lost

    def _answered(self) -> None:
        self._heard = time.monotonic()
        if self._told:
            self._api.notice("the server answers again")
            self._told = False

    def run(self) -> Iterator[BuildView | LogChunk]:
        api = self._api
        failures = 0
        polling = False
        while True:
            try:
                for item in self._poll() if polling else self._listen():
                    # Only news counts, or a connection that always breaks at the same place
                    # would be tried for ever.
                    if isinstance(item, BuildView):
                        if item != self._view:
                            self._answered()
                            failures = 0
                            self._view = item
                            yield item
                        continue
                    if item.offset != self._offset:
                        raise _Lost("the server sent a wrong part of the log")
                    self._offset = item.next_offset
                    if item.text:
                        self._answered()
                        failures = 0
                        yield item
                    if item.complete and self._ended:
                        return
                if self._ended:
                    return
                problem = "the server stopped sending before the build had ended"
            except _NoSocket as refusal:
                api.notice(
                    f"live updates are not possible ({refusal}): "
                    f"asking every {duration(api.timing.poll)} instead"
                )
                polling = True
                continue
            except (_Lost, Unavailable) as error:
                problem = str(error)
            failures += 1
            polling = polling or failures >= SOCKET_FAILURES
            if time.monotonic() - self._heard >= api.timing.lost:
                raise Unavailable(
                    f"no answer about build {self._id} for {duration(api.timing.lost)}. "
                    f"The last problem: {problem}"
                )
            if not self._told:
                api.notice(
                    f"lost the connection ({problem}). "
                    f"Trying again for up to {duration(api.timing.lost)}."
                )
                self._told = True
            api.pause(min(api.timing.retry, api.timing.poll))

    @property
    def _ended(self) -> bool:
        return self._view is not None and self._view.state in FINAL

    def _poll(self) -> Iterator[BuildView | LogChunk]:
        while True:
            # The build comes first: if it has ended, its log is whole.
            detail = self._api.get(self._id, patience=0)
            yield BuildView(**detail.model_dump(exclude={"tail"}))
            while True:
                chunk = self._api.logs(self._id, self._offset, patience=0)
                yield chunk
                if chunk.complete or not chunk.text:
                    break
            self._answered()
            if not chunk.complete:  # or it has ended since, and is asked for again at once
                self._api.pause(self._api.timing.poll)

    def _open(self):
        """A WebSocket on a connection made here, for which the library follows no redirect."""
        timing = self._api.timing
        parts = urlsplit(self._api.url)
        port = parts.port or (443 if parts.scheme == "https" else 80)
        sock = socket.create_connection((parts.hostname, port), timing.connect)
        return connect(
            f"ws{self._api.url.removeprefix('http')}{BUILDS}/{self._id}/events"
            f"?offset={self._offset}",
            sock=sock,
            proxy=None,
            additional_headers=self._api.headers,
            compression=None,
            open_timeout=timing.connect,
            close_timeout=0.5,  # nothing is lost by it, and Ctrl+C may have to wait for it
            max_size=MESSAGE_LIMIT,
        )

    def _listen(self) -> Iterator[BuildView | LogChunk]:
        try:
            connection = self._api.call(self._open)
        except InvalidStatus as refusal:
            status = refusal.response.status_code
            if status == 503:
                raise _Lost("the server is stopping or busy") from None
            raise _NoSocket(f"HTTP status {status}") from None
        except (OSError, EOFError, ValueError, WebSocketException) as error:
            raise _Lost(_reason(error)) from None
        with connection:
            while True:
                try:
                    message = connection.recv(self._api.timing.step)
                except TimeoutError:
                    # An open connection is an answer: the library ends one that is dead.
                    self._answered()
                    self._api.idle()
                    continue
                except ConnectionClosed as end:
                    code = end.rcvd.code if end.rcvd else None
                    if code == CLOSE_FINISHED:
                        return
                    if code == CLOSE_BAD_KEY:
                        raise Refused("the key was revoked", 401) from None
                    if code == CLOSE_NO_BUILD:
                        raise Refused(f"there is no build {self._id}", 404) from None
                    raise _Lost(_reason(end)) from None
                if item := _event(message):
                    yield item


def _event(message: str | bytes) -> BuildView | LogChunk | None:
    try:
        event = json.loads(message)
        if event["type"] == "state":
            return BuildView.model_validate(event["build"])
        if event["type"] == "log":
            return LogChunk.model_validate(event["chunk"])
    except (ValueError, KeyError, TypeError):
        raise _Lost("the server sent something that this client cannot read") from None
    return None

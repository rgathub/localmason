"""The package proxy: PyPI, npm and crates.io for builds, which keeps what it has downloaded.

It is a program of its own, in a container of its own without rights, as builds that nobody trusts
talk to it. They can only ask. It asks only the registries, passes on no key, and stores a package
only if it has the registry's own checksum. Each registry has a port, and all are in one process.

Packages can be larger than the memory, so they are passed on in parts as they arrive. Lists of
versions wait on the disk, and only one large one at a time is read as a whole.

Whatever there is only so much of, builds get in turns, so that one cannot keep it from the others.
What a build asked for ends when it leaves.
"""

import asyncio
import json
import logging
import math
import os
import re
import socket
import sys
import threading
import time
from base64 import b64decode
from collections import Counter, OrderedDict, deque
from collections.abc import AsyncIterator, Callable, Coroutine, Hashable, Iterable, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
from html import escape
from io import BytesIO
from itertools import accumulate
from pathlib import Path
from typing import BinaryIO
from urllib.parse import quote, unquote_to_bytes
from weakref import WeakValueDictionary

import httpx
import uvicorn
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from localmason.server import app as server_app
from localmason.server.app import StartError, listen, web_config
from localmason.server.config import PACKAGES_HOST, PACKAGES_LIMIT_NAME, PACKAGES_PORTS
from localmason.server.package_store import PART, PackageStore, StoredList, parts_of

HOST = PACKAGES_HOST
PORTS = PACKAGES_PORTS
FOLDER = Path("/packages")
LIMIT_NAME = PACKAGES_LIMIT_NAME

PYPI = "https://pypi.org"
PYPI_FILES = "https://files.pythonhosted.org"
NPM = "https://registry.npmjs.org"
CRATES_INDEX = "https://index.crates.io"
CRATES_FILES = "https://static.crates.io"
HOSTS = {httpx.URL(url).host for url in (PYPI, PYPI_FILES, NPM, CRATES_INDEX, CRATES_FILES)}
REDIRECTS = 3

# Sizes in bytes, times in seconds.
LIST_LIMIT = 100 * 10**6
VALUE_LIMIT = 8 * 10**6  # of one value in a list, if it is needed
SMALL_LIST = 5 * 10**6  # up to which a list does not wait behind large ones
QUESTION_LIMIT = 10 * 10**6  # of npm audit
PATH_LIMIT = 1000
FRESH = 300  # for how long a list is used without asking again
TRIM_EVERY = 600
TRIM_AFTER = 10**9  # received
LIST_PATIENCE = 12  # until a list begins to come, if there is no old one
OLD_PATIENCE = 8  # for a new list, and a place to fetch it, before an old one is used: pip waits 15
LIST_TIME = 300  # for all of a list
DOWN = 30  # for how long a registry that failed is not asked about lists that are stored
SEND_PATIENCE = 60  # for a build that takes nothing of its answer
QUESTION_PATIENCE = 30  # for all of a question to arrive, and for a place for it
CONNECTIONS_EACH = 64  # of one build
# How much there is at once, of which one build gets a third at most.
SHARE = 3
DOWNLOADS = 96
LISTS = 12  # of each registry
QUESTIONS = 6
LARGE_LISTS = 1  # read as a whole, each of which can take 200 MB
SMALL_LISTS = 6  # the same for small ones, with 10 MB each
MEMORY = 90 * 10**6  # bytes of lists that cannot be stored

TEXT = "text/plain; charset=utf-8"
HTML = "text/html; charset=utf-8"
BINARY = "application/octet-stream"
PYPI_JSON = "application/vnd.pypi.simple.v1+json"
NPM_SHORT = "application/vnd.npm.install-v1+json"
NPM_FULL = "application/json"

PYPI_NAME = re.compile(r"[A-Za-z0-9]([A-Za-z0-9._-]{0,198}[A-Za-z0-9])?")
NPM_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._~-]{0,213}")
# Unlike other names it may begin with "-", as in @-xun/debug.
NPM_SCOPE = re.compile(r"@[A-Za-z0-9_-][A-Za-z0-9._~-]{0,213}")
NPM_TARBALL = re.compile(r"https?://registry\.npmjs\.org(/.*)")
# Of a file in PyPI's list, as far as they are read here.
FILE_MEMBERS = ("filename", "url", "hashes", "requires-python", "yanked") + (
    "core-metadata",
    "dist-info-metadata",
)
NPM_AUDIT = {
    b"/-/npm/v1/security/advisories/bulk",
    b"/-/npm/v1/security/audits/quick",
}
CRATE_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
SHA256 = re.compile(r"[0-9a-f]{64}")
# In the "integrity" of npm, which may have several checksums.
SHA512 = re.compile(r"(?:^|\s)sha512-([A-Za-z0-9+/]{86}==)")

logger = logging.getLogger(__name__)


class Refusal(Exception):
    """What a build gets instead of its answer."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class TooLarge(Refusal):
    """A list cannot be read, as who published the package made a part of it too large."""

    def __init__(self):
        super().__init__(502, f"a value in this list is larger than {VALUE_LIMIT} bytes")


class Down(Refusal):
    """The registry itself does not work, whatever one asks it."""


class Gone(Exception):
    """The build does not wait for its answer any more."""


def nothing_here() -> Refusal:
    return Refusal(404, "there is nothing at this address")


# Sharing


async def in_thread[T](call: Callable[..., T], *args) -> T:
    """Run a blocking call. If this is cancelled, it still waits for the call, which cannot be
    stopped: what the call uses, and its place, must not be given to others before it is done."""
    running = asyncio.get_running_loop().run_in_executor(None, call, *args)
    try:
        return await asyncio.shield(running)
    except asyncio.CancelledError:
        await asyncio.wait({running})
        running.exception()  # which nobody else will look at
        raise


class Turns:
    """Places for those who want something, which go to one client after the other.

    So who waits with many requests is not served before somebody who waits with one.
    """

    def __init__(self, most: int, each: int):
        self._free = most
        self._each = each
        self._taken: Counter[Hashable] = Counter()
        # For each client, the urgent ones first. Each with whether it is urgent.
        self._waiting: OrderedDict[Hashable, deque[tuple[bool, asyncio.Future]]] = OrderedDict()

    @asynccontextmanager
    async def take(self, who: Hashable, first: bool = False) -> AsyncIterator[None]:
        """First is for what others may wait for as well: it comes before all else that the same
        client waits for, but not before other clients. Those that come first keep their order, or
        new ones could pass an old one for ever."""
        turn = asyncio.get_running_loop().create_future()
        turns = self._waiting.setdefault(who, deque())
        place = sum(urgent for urgent, _ in turns) if first else len(turns)
        turns.insert(place, (first, turn))
        self._give()
        try:
            await turn
        except asyncio.CancelledError:
            if not turn.cancelled():  # it came in the same moment
                self._put_back(who)
            elif who in self._waiting:
                with suppress(ValueError):
                    self._waiting[who].remove((first, turn))
                if not self._waiting[who]:
                    del self._waiting[who]
            raise
        try:
            yield
        finally:
            self._put_back(who)

    def _put_back(self, who: Hashable) -> None:
        self._free += 1
        self._taken -= Counter([who])  # which also forgets one who has none left
        self._give()

    def _give(self) -> None:
        while self._free:
            for who in self._waiting:
                if self._taken[who] < self._each:
                    break
            else:
                return
            turns = self._waiting.pop(who)
            _, turn = turns.popleft()
            if turns:
                self._waiting[who] = turns  # behind all others
            if not turn.done():  # otherwise it is cancelled, and about to leave
                self._free -= 1
                self._taken[who] += 1
                turn.set_result(None)


class Memory:
    """What lists that cannot be stored take of it."""

    def __init__(self, most: int, each: int):
        self._most = most
        self._each = each
        self._taken: Counter[Hashable] = Counter()
        self._lock = threading.Lock()

    def take(self, who: Hashable, size: int) -> None:
        with self._lock:
            if self._taken[who] + size > self._each or self._taken.total() + size > self._most:
                raise Refusal(503, "its disk is full, and this list is too large for its memory")
            self._taken[who] += size

    def give_back(self, who: Hashable, size: int) -> None:
        with self._lock:
            self._taken -= Counter({who: size})


class InMemory(BytesIO):
    """A list in the memory, which counts until it is closed."""

    def __init__(self, memory: Memory, who: Hashable):
        super().__init__()
        self._memory = memory
        self._who = who
        self._size = 0

    def write(self, data: bytes) -> int:
        self._memory.take(self._who, len(data))
        self._size += len(data)
        return super().write(data)

    def write_all(self, parts: Iterable[bytes]) -> None:
        for part in parts:
            self.write(part)

    def close(self) -> None:
        size, self._size = self._size, 0
        self._memory.give_back(self._who, size)
        super().close()


# Addresses


def segments(path: bytes) -> list[str]:
    """The decoded parts of a path as it was sent. Refused is all that another program could
    take for a way out of where the path seems to lead."""
    if not path.startswith(b"/") or len(path) > PATH_LIMIT:
        raise nothing_here()
    parts = [unquote_to_bytes(part).decode("latin-1") for part in path[1:].split(b"/")]
    for part in parts:
        if (
            part in ("", ".", "..")
            or not re.fullmatch(r"[ -~]+", part)
            or re.search(r"[/\\%]", part)
        ):
            raise nothing_here()
    return parts


def encoded(parts: Iterable[str]) -> str:
    """A path of these parts, which is always spelled in the same way."""
    return "/".join(quote(part, safe="@!~") for part in parts)


def may_ask(url: httpx.URL) -> bool:
    return url.scheme == "https" and url.host in HOSTS and url.port is None and not url.userinfo


# What the registries say


# JSON without decoding it: who publishes a package decides on much of what is in its list, and as
# Python's objects some of that would take 20 times its size. These patterns never go back
# (*+ and ++), which takes no memory for what they have passed.
_TEXT = r'"[^"\\\x00-\x1f]*+(?:\\.[^"\\\x00-\x1f]*+)*+"'
# What a bracket does to the depth, as signed bytes.
_STEPS = bytes.maketrans(b"[{]}", b"\x01\x01\xff\xff")
_NO_BRACKETS = bytes(set(range(256)) - set(b"[{]}"))
# The end of a value is looked for bracket by bracket at first, and then in so many characters at
# once: for some lists, a step for each bracket would take a minute.
BRACKETS = 50
LOOK_AHEAD = 65536


class _Reader:
    """Goes through JSON value by value, and says where each is in the text."""

    _space = re.compile(r"[ \t\r\n]*+")
    _simple = re.compile(rf"{_TEXT}|-?[0-9][0-9.eE+-]*+|true|false|null")
    _string = re.compile(_TEXT)
    _whole = re.compile(rf'(?:[^"]++|{_TEXT})*+')
    _to_bracket = re.compile(rf'(?:[^"{{}}\[\]]++|{_TEXT})*+')

    def __init__(self, text: str, at: int = 0):
        self._text = text
        self._at = at

    def peek(self) -> str:
        self._at = self._space.match(self._text, self._at).end()
        return self._text[self._at : self._at + 1]

    def take(self, expected: str) -> str:
        found = self.peek()
        if not found or found not in expected:
            raise ValueError(f"one of {expected} is missing")
        self._at += 1
        return found

    def value(self) -> slice:
        """Pass the next value, whatever is in it."""
        first = self.peek()
        start = self._at
        if first and first in "[{":
            self._at += 1
            self._leave()
        elif found := self._simple.match(self._text, start):
            self._at = found.end()
        else:
            raise ValueError("a value is missing")
        return slice(start, self._at)

    def _leave(self) -> None:
        """Pass the rest of the object or list that this is in."""
        depth = 1
        for _ in range(BRACKETS):
            ahead = self._at + LOOK_AHEAD
            self._at = self._to_bracket.match(self._text, self._at, ahead).end()
            bracket = self._text[self._at : self._at + 1]
            if not bracket or bracket not in "[{]}":
                break  # there is more, or it ends here
            self._at += 1
            depth += 1 if bracket in "[{" else -1
            if not depth:
                return
        start = self._at
        while True:
            # Not much more than what is passed already, or many values would take long.
            ahead = min(LOOK_AHEAD, 1000 + self._at - start)
            end = self._whole.match(self._text, self._at, self._at + ahead).end()
            if end == self._at:  # a long string, or nothing
                found = self._string.match(self._text, self._at)
                if not found:
                    raise ValueError("it does not end")
                self._at = found.end()
                continue
            part = self._string.sub("", self._text[self._at : end]).encode("latin-1")
            steps = memoryview(part.translate(_STEPS, _NO_BRACKETS)).cast("b")
            if min(accumulate(steps, initial=depth)) <= 0:
                break
            depth += sum(steps)
            self._at = end
        while depth:
            self._at = self._to_bracket.match(self._text, self._at).end() + 1
            depth += 1 if self._text[self._at - 1] in "[{" else -1

    def items(self) -> Iterator[str | None]:
        """Stop before each value of an object or list, which the caller takes. Gives its key."""
        end = "}" if self.take("{[") == "{" else "]"
        if self.peek() == end:
            self.take(end)
            return
        while True:
            key = None
            if end == "}":
                key = _string(self._text, self.value())
                if key is None:
                    raise ValueError("a name is missing")
                self.take(":")
            yield key
            if self.take("," + end) == end:
                return


def members(text: str, wanted: str) -> Iterator[tuple[str | None, slice]]:
    """The members of a JSON object, as key and place. The values in the wanted one, which is an
    object or a list and must be there, come one by one and with None as their key."""
    reader = _Reader(text)
    if reader.peek() != "{":  # of a list, each item would pass for a value of the wanted member
        raise ValueError("it is no object")
    found = False
    for key in reader.items():
        if key == wanted:
            found = True
            for _ in reader.items():
                yield None, reader.value()
        else:
            yield key, reader.value()
    if reader.peek() or not found:
        raise ValueError(f"it is no object with {wanted}")


def _places(text: str, value: slice | None, *names: str) -> dict[str, slice]:
    """Where an object has the members with these names, if it has them and is an object."""
    if value is None or text[value.start] != "{":
        return {}
    found = {}
    reader = _Reader(text, value.start)
    for key in reader.items():
        place = reader.value()
        if key in names:
            found[key] = place
    return found


def _string(text: str, value: slice | None) -> str | None:
    """The string at this place, if there is one. Nothing else is ever decoded."""
    if value is None or text[value.start] != '"':
        return None
    if value.stop - value.start > VALUE_LIMIT:
        raise TooLarge
    plain = text[value.start + 1 : value.stop - 1]
    if plain.isascii() and "\\" not in plain:
        return plain  # as most are, and this is much faster
    return json.loads(text[value].encode("latin-1"))


def _text(file: BinaryIO) -> str:
    """All of a list with one character for each byte, which takes the least memory. What is
    taken from it is encoded in the same way before it is read."""
    return file.read().decode("latin-1")


def _bytes(text: str, start: int, stop: int) -> Iterator[bytes]:
    """A part of such a text as it came, which can be most of it."""
    for at in range(start, stop, PART):
        yield text[at : min(at + PART, stop)].encode("latin-1")


@dataclass(frozen=True)
class _File:
    """A file in PyPI's list that can be checked."""

    places: dict[str, slice]  # of what is known about it
    digest: str
    address: str  # here


def _pypi_file(text: str, value: slice) -> _File | None:
    """None if it could not be checked."""
    places = _places(text, value, *FILE_MEMBERS)
    hashes = _places(text, places.get("hashes"), "sha256")
    digest = _string(text, hashes.get("sha256"))
    url = _string(text, places.get("url"))
    if digest is None or not SHA256.fullmatch(digest) or url is None:
        return None
    if not url.startswith(f"{PYPI_FILES}/") or _string(text, places.get("filename")) is None:
        return None
    try:
        path = encoded(segments(url.removeprefix(PYPI_FILES).encode()))
    except (Refusal, UnicodeEncodeError):  # the latter for half a character, which JSON may name
        return None
    return _File(places, digest, f"/files/{digest}/{path}")


def pypi_json(file: BinaryIO) -> Iterator[bytes]:
    """The list as it came, but with the addresses of the files here."""
    text = _text(file)
    before = b"{"
    inside = found = False
    for key, value in members(text, "files"):
        if key is not None:
            # Sent at once, as there can be too many to keep.
            yield (b"]," if inside else before) + json.dumps(key).encode() + b":"
            yield from _bytes(text, value.start, value.stop)
            inside = False
        elif entry := _pypi_file(text, value):
            url = entry.places["url"]
            yield b"," if inside else before + b'"files":['
            yield from _bytes(text, value.start, url.start)
            yield json.dumps(entry.address).encode()
            yield from _bytes(text, url.stop, value.stop)
            inside = found = True
        else:
            continue
        before = b","
    if not found:
        yield before + b'"files":['
    yield b"]}" if inside or not found else b"}"


def pypi_html(file: BinaryIO) -> Iterator[bytes]:
    """The same list for a pip from before 2022."""
    text = _text(file)
    yield b"<!DOCTYPE html>\n<html><head>"
    yield b'<meta name="pypi:repository-version" content="1.0"></head><body>\n'
    for key, value in members(text, "files"):
        if key is None and (entry := _pypi_file(text, value)):
            yield _link(text, entry).encode("utf-8", "replace")
    yield b"</body></html>\n"


def _link(text: str, file: _File) -> str:
    places = file.places
    attributes = {"href": f"{file.address}#sha256={file.digest}"}
    python = _string(text, places.get("requires-python"))
    if python is not None:
        attributes["data-requires-python"] = python
    if _is_true(text, places.get("yanked")):
        attributes["data-yanked"] = ""
    elif why := _string(text, places.get("yanked")):
        attributes["data-yanked"] = why
    metadata = places.get("core-metadata", places.get("dist-info-metadata"))
    digest = _string(text, _places(text, metadata, "sha256").get("sha256"))
    if digest or _is_true(text, metadata):
        for name in ("data-core-metadata", "data-dist-info-metadata"):
            attributes[name] = f"sha256={digest}" if digest else "true"
    inside = " ".join(f'{name}="{escape(value)}"' for name, value in attributes.items())
    return f"<a {inside}>{escape(_string(text, places['filename']))}</a><br>\n"


def _is_true(text: str, value: slice | None) -> bool:
    return value is not None and text[value.start] == "t"


def npm_digest(file: BinaryIO, path: str) -> str | None:
    """The sha512 of the version whose file is at this path. Old ones have none."""
    text = _text(file)
    name = path.rpartition("/")[2]
    for key, value in members(text, "versions"):
        if key is not None or text.find(name, value.start, value.stop) < 0:
            continue
        dist = _places(text, _places(text, value, "dist").get("dist"), "tarball", "integrity")
        address = NPM_TARBALL.fullmatch(_string(text, dist.get("tarball")) or "")
        try:
            if address is None or encoded(segments(address[1].encode())) != path:
                continue
        except (Refusal, UnicodeEncodeError):
            continue
        found = SHA512.search(_string(text, dist.get("integrity")) or "")
        return b64decode(found[1]).hex() if found else None
    return None


def crate_digest(file: BinaryIO, version: str) -> str | None:
    """The index has a line of JSON for each version."""
    text = _text(file)
    start = 0
    while start < len(text):
        end = text.find("\n", start)
        end = len(text) if end < 0 else end
        if text.find(version, start, end) >= 0:
            places = _places(text, _Reader(text, start).value(), "vers", "cksum")
            if _string(text, places.get("vers")) == version:
                digest = _string(text, places.get("cksum"))
                return digest if digest and SHA256.fullmatch(digest) else None
        start = end + 1
    return None


# Asking


@dataclass(frozen=True)
class Question:
    """What npm audit sends."""

    body: bytes
    headers: dict[str, str]


class Registries:
    """The only way out. It sends nothing but what its callers give it."""

    def __init__(self, client: httpx.AsyncClient):
        self._client = client

    @asynccontextmanager
    async def ask(
        self,
        url: str,
        headers: dict[str, str],
        patience: float | None = None,
        question: Question | None = None,
    ) -> AsyncIterator[httpx.Response]:
        """An answer of which the body is still to be read.

        Without a question it is 200, or 304 if the headers ask for that. Patience is for how long
        it may take to begin.
        """
        host = httpx.URL(url).host
        good = (200, 304) if "If-None-Match" in headers else (200,)
        try:
            async with asyncio.timeout(patience):
                response = await self._follow(url, headers, question)
            try:
                if question is None and response.status_code not in good:
                    if response.status_code in (404, 410, 451):
                        raise Refusal(404, f"{host} does not have this")
                    status = response.status_code
                    kind = Down if status >= 500 or status == 429 else Refusal
                    raise kind(502, f"{host} answered with {status}")
                yield response
            finally:
                await response.aclose()
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError) as error:
            logger.warning("%s: %s %s", host, type(error).__name__, error)
            raise Down(502, f"{host} does not answer, or broke off") from error

    async def _follow(
        self, url: str, headers: dict[str, str], question: Question | None
    ) -> httpx.Response:
        """Follow redirects here, as httpx would follow them anywhere."""
        target = httpx.URL(url)
        for _ in range(REDIRECTS + 1):
            if not may_ask(target):
                raise Refusal(502, f"{httpx.URL(url).host} redirects to where this may not ask")
            # Not made by the client, which would add cookies from earlier answers.
            request = httpx.Request(
                "POST" if question else "GET",
                target,
                headers={"User-Agent": "localmason-packages"}
                | headers
                | (question.headers if question else {}),
                content=question.body if question else None,
                extensions={"timeout": {"connect": 5, "read": 30, "write": 30, "pool": 30}},
            )
            response = await self._client.send(request, stream=True, follow_redirects=False)
            if not response.has_redirect_location:
                return response
            await response.aclose()
            target = target.join(response.headers["location"])
        raise Refusal(502, f"{httpx.URL(url).host} redirects too often")


# Answering


class Answer:
    """One answer to a build. Nothing of it is sent before its first part is there, so until then
    it can still become an error."""

    def __init__(self, who: Hashable, receive: Receive, send: Send):
        """Who is the build, as far as one can tell builds apart."""
        self.who = who
        self._receive = receive
        self._send = send
        self._work: asyncio.Task | None = None
        self._start: Message | None = None
        self._leaving: asyncio.Task | None = None
        self.begun = False
        self.gone = False  # the build, which has left

    async def run(self, work: Coroutine[None, None, None], watch: bool) -> None:
        """Do the work for this answer, which ends when the build leaves."""
        self._work = asyncio.create_task(work)
        if watch:
            self.watch()
        try:
            await self._work
        except asyncio.CancelledError:
            if not self.gone or asyncio.current_task().cancelling():
                raise
        finally:
            if self._leaving is not None:
                self._leaving.cancel()

    def watch(self) -> None:
        """Look from now on whether the build leaves. What it still sends is thrown away."""
        self._leaving = asyncio.create_task(self._wait_until_gone())

    def begin(self, status: int, headers: dict[str, str | None]) -> None:
        """Headers that are None are left out."""
        self._start = {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (name.encode(), value.encode("latin-1"))
                for name, value in headers.items()
                if value is not None
            ],
        }

    async def _wait_until_gone(self) -> None:
        while (await self._receive())["type"] != "http.disconnect":
            pass
        self.gone = True
        self._work.cancel()

    async def write(self, data: bytes, more: bool = True) -> None:
        if not more and self._leaving is not None:
            self._leaving.cancel()  # as uvicorn says after the end that the build has left
        if not self.begun:
            self.begun = True
            await self._send(self._start)
        await self._send({"type": "http.response.body", "body": data, "more_body": more})

    async def text(self, status: int, text: str, **headers: str) -> None:
        body = text.encode()
        length = str(len(body))
        self.begin(status, {"content-type": TEXT, "content-length": length} | headers)
        await self.write(body, more=False)

    async def file(self, parts: Iterator[bytes]) -> None:
        """Send what is read from the disk, and end."""
        while part := await in_thread(next, parts, b""):
            await self.write(part)
        await self.write(b"", more=False)


@dataclass(frozen=True)
class Listing:
    """A list of versions: where it is from, and how it is kept."""

    registry: str  # the same list in another form counts as another registry
    name: str
    url: str
    kind: str  # its Content-Type here
    accept: str = "*/*"
    convert: Callable[[BinaryIO], Iterable[bytes]] = parts_of

    @property
    def host(self) -> str:
        return httpx.URL(self.url).host


class Keeper:
    """Gives builds what is stored, and fetches and stores the rest."""

    def __init__(self, store: PackageStore, client: httpx.AsyncClient, clock: Callable[[], float]):
        self._store = store
        self._registries = Registries(client)
        self._clock = clock
        self._downloads = Turns(DOWNLOADS, DOWNLOADS // SHARE)
        self._questions = Turns(QUESTIONS, QUESTIONS // SHARE)
        # For each registry, so that a slow one does not keep the others.
        self._fetches = {host: Turns(LISTS, LISTS // SHARE) for host in HOSTS}
        self._reading = Turns(LARGE_LISTS, LARGE_LISTS)
        self._reading_small = Turns(SMALL_LISTS, SMALL_LISTS // SHARE)
        self._memory = Memory(MEMORY, MEMORY // SHARE)
        self._asking: WeakValueDictionary[tuple, asyncio.Lock] = WeakValueDictionary()
        self._down_until: dict[str, float] = {}
        self._renewals: set[asyncio.Task] = set()

    async def file(self, algorithm: str, digest: str, url: str, answer: Answer) -> None:
        """Send the package with this digest, which is at this address if it is not stored."""
        if await self._stored(algorithm, digest, answer):
            return
        headers = {"Accept": "*/*", "Accept-Encoding": "identity"}
        async with self._downloads.take(answer.who), self._registries.ask(url, headers) as response:
            length = response.headers.get("content-length", "")
            size = int(length) if re.fullmatch(r"[0-9]{1,18}", length) else 0
            incoming = self._store.receive(algorithm, digest, size)
            try:
                _begin_as(response, BINARY, answer)
                # The last part is kept back until all is checked, so that a wrong package never
                # arrives as a whole.
                last = b""
                async for data in response.aiter_raw():
                    await in_thread(incoming.write, data)
                    if last:
                        await answer.write(last)
                    last = data
                if not await in_thread(incoming.finish):
                    raise Refusal(502, f"{url} does not have the checksum that it should have")
                await answer.write(last, more=False)
            finally:
                await in_thread(incoming.discard)

    async def _stored(self, algorithm: str, digest: str, answer: Answer) -> bool:
        path = await in_thread(self._store.find, algorithm, digest)
        if path is None:
            return False
        try:
            file = await in_thread(path.open, "rb")
        except FileNotFoundError:  # deleted in between, to make room
            return False
        with file:
            size = os.fstat(file.fileno()).st_size
            answer.begin(200, {"content-type": BINARY, "content-length": str(size)})
            await answer.file(parts_of(file))
        return True

    async def pass_on(self, url: str, answer: Answer) -> None:
        """Send what cannot be checked and so is not stored."""
        headers = {"Accept": "*/*", "Accept-Encoding": "identity"}
        async with self._downloads.take(answer.who), self._registries.ask(url, headers) as response:
            _begin_as(response, BINARY, answer)
            async for data in response.aiter_raw():
                await answer.write(data)
            await answer.write(b"", more=False)

    @asynccontextmanager
    async def place_for_question(self, answer: Answer) -> AsyncIterator[None]:
        """Each waits with up to 10 MB. Before its question is read, nobody sees a build leave, so
        it cannot wait for ever."""
        async with AsyncExitStack() as stack:
            try:
                async with asyncio.timeout(QUESTION_PATIENCE):
                    await stack.enter_async_context(self._questions.take(answer.who))
            except TimeoutError:
                raise Refusal(503, "too many ask npm audit: try again") from None
            yield

    async def question(self, url: str, question: Question, answer: Answer) -> None:
        headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
        async with self._registries.ask(url, headers, question=question) as response:
            _begin_as(response, response.headers.get("content-type", BINARY), answer)
            async for data in response.aiter_raw():
                await answer.write(data)
            await answer.write(b"", more=False)

    async def send_list(self, listing: Listing, known: str | None, answer: Answer) -> None:
        """Known is the tag of the list that the build has already."""
        with await self._fresh(listing, answer.who) as stored:
            headers = {"etag": stored.etag, "cache-control": "no-cache", "vary": "Accept"}
            if known is not None and known == stored.etag:
                answer.begin(304, headers)
                return await answer.write(b"", more=False)
            headers |= {"content-type": stored.kind, "content-length": str(stored.size)}
            answer.begin(200, headers)
            await answer.file(stored.parts())

    async def digest(
        self,
        listing: Listing,
        look: Callable[[BinaryIO, str], str | None],
        of: str,
        answer: Answer,
    ) -> str | None:
        """The checksum that a list has for one version, if there is one."""
        stored = await self._fresh(listing, answer.who)
        while True:
            places = self._places_for(stored.size)
            if stored.is_stored:
                stored.close()  # many can wait, and each would keep a file open
            async with places.take(answer.who):
                if stored.is_stored:
                    stored = await self._stored_list(listing)
                    if stored is None:
                        raise deleted()
                    if self._places_for(stored.size) is not places:
                        continue  # a newer one has come, which is not as small or large
                with stored:
                    try:
                        return await in_thread(look, stored.file, of)
                    except ValueError as error:
                        logger.warning("%s is not a list of versions: %s", listing.url, error)
                        return None

    def _places_for(self, size: int) -> Turns:
        """Where a list of this size waits until it may be read as a whole."""
        return self._reading_small if size <= SMALL_LIST else self._reading

    async def _stored_list(self, listing: Listing) -> StoredList | None:
        return await in_thread(self._store.list, listing.registry, listing.name)

    def _is_down(self, listing: Listing) -> bool:
        return self._clock() < self._down_until.get(listing.host, -math.inf)

    def _will_do(self, stored: StoredList, listing: Listing) -> bool:
        """Whether a stored list is used without asking for a newer one."""
        return 0 <= time.time() - stored.fetched_at < FRESH or self._is_down(listing)

    async def _fresh(self, listing: Listing, who: Hashable) -> StoredList:
        """A list, which is an old one if no newer one comes in time."""
        stored = await self._stored_list(listing)
        if stored is None:
            return await self._renew(listing, who, asyncio.Event())
        if self._will_do(stored, listing):
            return stored
        stored.close()
        begun = asyncio.Event()
        renewal = asyncio.create_task(self._renew(listing, who, begun))
        try:
            await asyncio.wait({renewal}, timeout=OLD_PATIENCE)
        except asyncio.CancelledError:
            renewal.cancel()
            raise
        if renewal.done():
            try:
                return renewal.result()
            except Refusal as refusal:
                if refusal.status == 404:
                    raise
                problem = str(refusal)
        else:
            problem = f"{listing.host} takes too long"
            if begun.is_set():
                # It goes on, or a list that always takes long would stay old for ever. It has one
                # of the places of this build until it is done.
                self._renewals.add(renewal)
                renewal.add_done_callback(self._renewed)
            else:
                renewal.cancel()
        stored = await self._stored_list(listing)
        if stored is None:
            raise Refusal(502, problem)
        logger.warning("%s, so an old list is used for %s", problem, listing.name)
        return stored

    def _renewed(self, renewal: asyncio.Task) -> None:
        """A renewal that nobody waited for is done."""
        self._renewals.discard(renewal)
        if not renewal.cancelled():
            if renewal.exception() is None:
                renewal.result().close()
            elif not isinstance(renewal.exception(), Refusal):
                logger.error("could not renew a list", exc_info=renewal.exception())

    async def _renew(self, listing: Listing, who: Hashable, begun: asyncio.Event) -> StoredList:
        """Fetch a list, unless another request just did. Begun is set once it has its place."""
        lock = self._asking.setdefault((listing.registry, listing.name), asyncio.Lock())
        # First the place and then the lock: who has the lock must not wait behind the many
        # requests of one build, while others want the same list.
        async with self._fetches[listing.host].take(who), lock:
            begun.set()
            stored = await self._stored_list(listing)
            if stored is not None:
                if self._will_do(stored, listing):
                    return stored
                stored.close()
            try:
                async with asyncio.timeout(LIST_TIME):
                    unstored = await self._fetch(listing, stored and stored.etag, who)
            except TimeoutError:
                raise Refusal(502, f"{listing.url} takes too long") from None
            except Down as down:
                self._down_until[listing.host] = self._clock() + DOWN
                logger.warning("%s: stored lists are used for %d s without asking", down, DOWN)
                raise
            self._down_until.pop(listing.host, None)
            stored = unstored or await self._stored_list(listing)
            if stored is None:
                raise deleted()
            return stored

    async def _fetch(self, listing: Listing, etag: str | None, who: Hashable) -> StoredList | None:
        """Fetch and store a list, unless it is still the one with this tag. Gives the list only if
        it could not be stored, as a full disk must not stop a build."""
        place = (listing.registry, listing.name)
        try:
            async with self._new_list(listing, etag) as response:
                if response is None:
                    return None
                with await in_thread(self._store.spool) as spool:
                    async for data in _limited(response, listing):
                        await in_thread(spool.write, data)
                    async with self._places_for(spool.size).take(who, first=True):
                        await in_thread(spool.file.seek, 0)
                        parts = listing.convert(spool.file)
                        tag = _tag(response)
                        await in_thread(self._store.keep_list, *place, parts, listing.kind, tag)
                return None
        except OSError as error:
            logger.warning("could not store a list, which is only passed on: %s", error)
        async with self._new_list(listing, etag) as response:
            if response is None:
                return None
            with InMemory(self._memory, who) as received:
                async for data in _limited(response, listing):
                    received.write(data)
                async with self._places_for(received.tell()).take(who, first=True):
                    received.seek(0)
                    converted = InMemory(self._memory, who)
                    try:
                        await in_thread(converted.write_all, listing.convert(received))
                        size = converted.tell()
                        converted.seek(0)
                    except BaseException:
                        converted.close()
                        raise
            return StoredList(
                converted, size, listing.kind, _tag(response), time.time(), is_stored=False
            )

    @asynccontextmanager
    async def _new_list(
        self, listing: Listing, etag: str | None
    ) -> AsyncIterator[httpx.Response | None]:
        """What the registry answers, or None if the list with this tag is still the newest."""
        headers = {"Accept": listing.accept, "Accept-Encoding": "gzip"}
        if etag is not None:
            headers["If-None-Match"] = etag
        async with self._registries.ask(listing.url, headers, LIST_PATIENCE) as response:
            if response.status_code == 304:
                await in_thread(self._store.confirm_list, listing.registry, listing.name)
                yield None
                return
            kind = response.headers.get("content-type", "")
            if "json" in listing.accept and "json" not in kind:
                raise Refusal(502, f"{listing.url} is not a list of versions")
            try:
                yield response
            except ValueError as error:
                logger.warning("%s: %s", listing.url, error)
                raise Refusal(502, f"{listing.url} is not a list of versions") from error


def deleted() -> Refusal:
    return Refusal(503, "a list was deleted to make room: try again")


async def _limited(response: httpx.Response, listing: Listing) -> AsyncIterator[bytes]:
    size = 0
    async for data in response.aiter_bytes():
        size += len(data)
        if size > LIST_LIMIT:
            raise Refusal(502, f"{listing.url} is larger than {LIST_LIMIT} bytes")
        yield data


def _tag(response: httpx.Response) -> str | None:
    etag = response.headers.get("etag", "")
    return etag if re.fullmatch(r"[!-~]{1,200}", etag) else None


def _begin_as(response: httpx.Response, kind: str, answer: Answer) -> None:
    """Begin to pass on an answer of a registry."""
    if response.headers.get("content-encoding", "identity") != "identity":
        raise Refusal(502, f"{response.url.host} sends this in a form that was not asked for")
    length = response.headers.get("content-length")
    answer.begin(response.status_code, {"content-type": kind, "content-length": length})


# The sites


class Site:
    """What one port answers."""

    def __init__(self, keeper: Keeper):
        self._keeper = keeper

    async def get(self, path: bytes, headers: dict[str, str], answer: Answer) -> None:
        raise NotImplementedError

    async def post(
        self, path: bytes, headers: dict[str, str], receive: Receive, answer: Answer
    ) -> None:
        raise Refusal(405, "builds can only read here")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        answer = Answer((scope.get("client") or [None])[0], receive, send)
        # The body of a question comes first, and only then can one see whether the build leaves.
        await answer.run(self._work(scope, receive, answer), watch=scope["method"] != "POST")

    async def _work(self, scope: Scope, receive: Receive, answer: Answer) -> None:
        path = scope["raw_path"]
        headers = {
            name.decode("latin-1").lower(): value.decode("latin-1")
            for name, value in scope["headers"]
        }
        try:
            if path == b"/health":
                await answer.text(200, "ok\n")
            elif scope["method"] == "GET":
                await self.get(path, headers, answer)
            elif scope["method"] == "POST":
                await self.post(path, headers, receive, answer)
            else:
                raise Refusal(405, "builds can only read here")
        except Refusal as refusal:
            await self._refuse(refusal.status, str(refusal), path, answer)
        except Gone:
            pass
        except Exception:
            logger.exception("%s: unexpected error", _shown(path))
            await self._refuse(500, "internal error, see its log", path, answer)

    async def _refuse(self, status: int, why: str, path: bytes, answer: Answer) -> None:
        if status >= 500:
            logger.warning("%s: %s", _shown(path), why)
        # After a beginning there is no other way to say that something is wrong than to end
        # without the rest, on which uvicorn closes the connection.
        if not answer.begun:
            # Closed, as some of the request may not have been read.
            text = f"LocalMason's package cache: {why}\n"
            await answer.text(status, text, connection="close")


def _shown(path: bytes) -> str:
    """A path in the log, where it cannot forge a line."""
    return path[:200].decode("ascii", "backslashreplace")


class PyPI(Site):
    async def get(self, path: bytes, headers: dict[str, str], answer: Answer) -> None:
        if path.startswith(b"/simple/"):
            path = path.removesuffix(b"/")
        match segments(path):
            case ["simple", name] if PYPI_NAME.fullmatch(name):
                name = re.sub(r"[-_.]+", "-", name).lower()  # as PyPI itself writes it
                form = (PYPI_JSON, pypi_json, "pypi")
                if PYPI_JSON not in headers.get("accept", "").lower():
                    form = (HTML, pypi_html, "pypi-html")
                kind, convert, registry = form
                url = f"{PYPI}/simple/{name}/"
                listing = Listing(registry, name, url, kind, PYPI_JSON, convert)
                await self._keeper.send_list(listing, headers.get("if-none-match"), answer)
            case ["files", digest, *parts] if parts and SHA256.fullmatch(digest):
                url = f"{PYPI_FILES}/{encoded(parts)}"
                if parts[-1].endswith(".metadata"):  # its digest is not the one in the address
                    await self._keeper.pass_on(url, answer)
                else:
                    await self._keeper.file("sha256", digest, url, answer)
            case _:
                raise nothing_here()


class Npm(Site):
    async def get(self, path: bytes, headers: dict[str, str], answer: Answer) -> None:
        # npm writes the name @scope/name as one part of the path.
        path = re.sub(rb"^(/(?:@|%40)[^/%]+)%2f", rb"\1/", path, flags=re.IGNORECASE)
        parts = segments(path)
        scope = ""
        if NPM_SCOPE.fullmatch(parts[0]):
            scope = f"{parts.pop(0)}%2f"
        match parts:
            case [name] if NPM_NAME.fullmatch(name):
                short = NPM_SHORT in headers.get("accept", "").lower()
                listing = self._listing(scope + name, short)
                await self._keeper.send_list(listing, headers.get("if-none-match"), answer)
            case [name, "-", file] if NPM_NAME.fullmatch(name) and file.endswith(".tgz"):
                place = encoded(segments(path))
                listing = self._listing(scope + name, short=True)
                digest = await self._keeper.digest(listing, npm_digest, place, answer)
                if digest:
                    await self._keeper.file("sha512", digest, f"{NPM}/{place}", answer)
                else:
                    await self._keeper.pass_on(f"{NPM}/{place}", answer)
            case _:
                raise nothing_here()

    def _listing(self, name: str, short: bool) -> Listing:
        kind = NPM_SHORT if short else NPM_FULL
        return Listing("npm" if short else "npm-full", name, f"{NPM}/{name}", kind, kind)

    async def post(
        self, path: bytes, headers: dict[str, str], receive: Receive, answer: Answer
    ) -> None:
        """npm audit, which also runs at the end of each npm install."""
        if path not in NPM_AUDIT:
            raise Refusal(405, "builds can only read here")
        sent = {"Content-Type": "application/json"}
        encoding = headers.get("content-encoding", "identity").lower()
        if encoding == "gzip":  # which is how npm sends it
            sent["Content-Encoding"] = "gzip"
        elif encoding != "identity":
            raise Refusal(415, "a question of npm audit may only be packed with gzip")
        async with self._keeper.place_for_question(answer):
            body = await _read(receive)
            answer.watch()
            await self._keeper.question(f"{NPM}{path.decode()}", Question(body, sent), answer)


async def _read(receive: Receive) -> bytes:
    """The whole body of a request."""
    body = bytearray()
    try:
        async with asyncio.timeout(QUESTION_PATIENCE):
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    raise Gone
                body += message.get("body", b"")
                if len(body) > QUESTION_LIMIT:
                    raise Refusal(413, f"the question is larger than {QUESTION_LIMIT} bytes")
                if not message.get("more_body", False):
                    return bytes(body)
    except TimeoutError:
        raise Refusal(408, "the rest of the question did not arrive") from None


class Crates(Site):
    async def get(self, path: bytes, headers: dict[str, str], answer: Answer) -> None:
        match segments(path):
            case ["index", "config.json"]:
                # Cargo adds /NAME/VERSION/download.
                config = {"dl": f"http://{HOST}:{PORTS['crates']}/crates"}
                await answer.text(200, json.dumps(config))
            case ["index", *parts] if parts and CRATE_NAME.fullmatch(parts[-1]):
                listing = self._listing(parts[-1])
                if listing.url != f"{CRATES_INDEX}/{'/'.join(parts)}":
                    raise nothing_here()
                await self._keeper.send_list(listing, headers.get("if-none-match"), answer)
            case ["crates", name, version, "download"] if CRATE_NAME.fullmatch(name):
                digest = await self._keeper.digest(
                    self._listing(name), crate_digest, version, answer
                )
                if digest is None:
                    raise Refusal(404, f"crates.io has no checksum for {name} {version}")
                url = f"{CRATES_FILES}/crates/{encoded([name, f'{name}-{version}.crate'])}"
                await self._keeper.file("sha256", digest, url, answer)
            case _:
                raise nothing_here()

    def _listing(self, name: str) -> Listing:
        """The index has a folder for the beginning of each name."""
        name = name.lower()
        folder = {1: "1", 2: "2", 3: f"3/{name[0]}"}.get(len(name), f"{name[:2]}/{name[2:4]}")
        return Listing("crates", name, f"{CRATES_INDEX}/{folder}/{name}", TEXT)


def create_sites(
    store: PackageStore, client: httpx.AsyncClient, clock: Callable[[], float] = time.monotonic
) -> dict[str, ASGIApp]:
    keeper = Keeper(store, client, clock)
    return {"pypi": PyPI(keeper), "npm": Npm(keeper), "crates": Crates(keeper)}


# The program


class Connection(server_app.Connection):
    """Also leaves room for other builds than the one that it is from, and waits for none that
    takes nothing of its answer."""

    _unread: asyncio.TimerHandle | None = None
    _was_closing = False

    def connection_made(self, transport: asyncio.Transport) -> None:
        super().connection_made(transport)
        host = (self.client or [None])[0]
        if sum((other.client or [None])[0] == host for other in self.connections) > (
            CONNECTIONS_EACH
        ):
            transport.abort()

    def pause_writing(self) -> None:
        super().pause_writing()
        # Not closed, which would first wait until all that was sent is read.
        self._unread = self.loop.call_later(SEND_PATIENCE, self.transport.abort)

    def resume_writing(self) -> None:
        self._stop_waiting()
        super().resume_writing()

    def connection_lost(self, exc: Exception | None) -> None:
        self._stop_waiting()
        super().connection_lost(exc)

    def _stop_waiting(self) -> None:
        if self._unread is not None:
            self._unread.cancel()
            self._unread = None

    def _check_idle(self) -> None:
        """One that was closed in the middle of an answer may also have something unread."""
        if self._was_closing:
            self.transport.abort()
            return
        self._was_closing = self.transport.is_closing()
        super()._check_idle()


async def tidy(store: PackageStore, look: float = 5) -> None:
    """Keep the store within its limit. Look is how often to see how much has come, in seconds."""
    while True:
        try:
            await in_thread(store.trim)
        except Exception:
            logger.exception("could not look through the stored packages")
        end = time.monotonic() + TRIM_EVERY
        while not store.needs_trim(TRIM_AFTER) and time.monotonic() < end:
            await asyncio.sleep(look)


class Server(uvicorn.Server):
    """One web server on all ports, as each of several would want the stop signal for itself."""

    def __init__(self, store: PackageStore, client: httpx.AsyncClient, ports: dict[str, int]):
        sites = create_sites(store, client)
        by_port = {port: sites[name] for name, port in ports.items()}

        async def choose(scope: Scope, receive: Receive, send: Send) -> None:
            await by_port[scope["server"][1]](scope, receive, send)

        super().__init__(web_config(choose, http=Connection, ws="none"))
        self._store = store
        self._client = client
        self._tidying: asyncio.Task | None = None

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        self._tidying = asyncio.create_task(tidy(self._store))
        await super().startup(sockets)
        logger.info("listening")

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        logger.info("stopping")
        self._tidying.cancel()
        await super().shutdown(sockets)
        await self._client.aclose()
        # Or uvicorn sends itself the signal once more, which would not count as a clean end.
        self._captured_signals.clear()


def _run() -> None:
    limit = os.environ.get(LIMIT_NAME) or ""
    if not re.fullmatch(r"[1-9][0-9]{0,18}", limit):
        raise StartError(f"{LIMIT_NAME} must be a number of bytes")
    try:
        store = PackageStore(FOLDER, int(limit))
    except OSError as error:
        raise StartError(f"cannot use the folder {FOLDER}: {error}") from error
    client = httpx.AsyncClient(
        # Without the settings for a proxy and the passwords that the environment may have.
        trust_env=False,
        limits=httpx.Limits(max_connections=DOWNLOADS + 3 * LISTS + QUESTIONS),
    )
    sockets = []
    try:
        for port in PORTS.values():
            sockets.append(listen("0.0.0.0", port))
        Server(store, client, PORTS).run(sockets)
    finally:
        for sock in sockets:
            with suppress(OSError):
                sock.close()


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
        force=True,
    )
    # These log every request.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    # It warns of each request of Cargo, which offers to speak HTTP/2.
    logging.getLogger("uvicorn.error").setLevel(logging.ERROR)
    try:
        _run()
    except StartError as error:
        logger.error("cannot start: %s", error)
    except Exception:
        logger.exception("the package cache failed")
    else:
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())

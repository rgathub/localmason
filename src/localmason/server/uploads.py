"""Taking in new builds: reading what is submitted, and receiving uploaded files."""

import logging
import threading
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError
from python_multipart.exceptions import FormParserError
from python_multipart.multipart import MultipartParser, parse_options_header
from starlette.exceptions import HTTPException
from starlette.requests import Request

from localmason.protocol import BuildRequest, BuildView
from localmason.server.accounts import Caller
from localmason.server.config import Config
from localmason.server.engine import Engine
from localmason.server.http import Limits, Threads, explain, is_form, unavailable
from localmason.server.workspace import delete

FRAMING = 64 * 1024  # bytes that a form may have around its two parts

logger = logging.getLogger(__name__)


class GivenUp(Exception):
    """The request that sent an upload has ended, and its file is deleted."""


class UploadForm:
    """Takes the multipart form of a submission apart, and writes the zip in it to a file.

    Its methods block, and may come from different threads at once: if a request is given up, its
    last write or the hand-over may still go on while discard() is called, or only begin after it.
    """

    def __init__(self, content_type: str, path: Path, zip_limit: int, request_limit: int):
        self._path = path
        self._limits = {"request": request_limit, "source": zip_limit}
        self._sizes: dict[str, int] = {}  # of the parts so far
        self._part = ""
        self._header = self._value = b""
        self._disposition = b""
        self._request = bytearray()
        self._file = None
        self._ended = False
        self._discarded = self._handed_over = False
        self._lock = threading.Lock()
        boundary = parse_options_header(content_type)[1].get(b"boundary")
        if not boundary:
            raise HTTPException(422, "the form names no boundary")
        callbacks = {
            "on_part_begin": self._begin,
            "on_header_field": self._add_name,
            "on_header_value": self._add_value,
            "on_header_end": self._end_header,
            "on_headers_finished": self._name_part,
            "on_part_data": self._add_data,
            "on_end": self._end,
        }
        try:
            self._parser = MultipartParser(boundary, callbacks)
        except FormParserError:
            raise HTTPException(422, "the form's boundary cannot be used") from None

    def _begin(self) -> None:
        self._disposition = b""

    def _add_name(self, data: bytes, start: int, end: int) -> None:
        self._header += data[start:end]

    def _add_value(self, data: bytes, start: int, end: int) -> None:
        self._value += data[start:end]

    def _end_header(self) -> None:
        if self._header.lower() == b"content-disposition":
            self._disposition = self._value
        self._header = self._value = b""

    def _name_part(self) -> None:
        name = parse_options_header(self._disposition)[1].get(b"name", b"").decode("latin-1")
        if name not in self._limits or name in self._sizes:
            raise HTTPException(422, "the form must have one part 'request' and one 'source'")
        self._part = name
        self._sizes[name] = 0
        if name == "source":
            self._file = self._path.open("xb")

    def _add_data(self, data: bytes, start: int, end: int) -> None:
        self._sizes[self._part] += end - start
        limit = self._limits[self._part]
        if self._sizes[self._part] > limit:
            what = "zip" if self._part == "source" else "request in the form"
            raise HTTPException(413, f"the {what} is larger than {limit} bytes")
        target = self._file.write if self._part == "source" else self._request.extend
        target(memoryview(data)[start:end])

    def _end(self) -> None:
        self._ended = True

    def feed(self, data: bytes) -> None:
        with self._lock:
            if self._discarded:
                raise GivenUp
            try:
                self._parser.write(data)
            except FormParserError:
                raise HTTPException(422, "the form cannot be read") from None

    def finish(self) -> bytes:
        """Close the file, and return the request."""
        with self._lock:
            if not self._ended:
                raise HTTPException(422, "the form is not complete")
            if self._sizes.keys() != self._limits.keys():
                raise HTTPException(422, "the form must have one part 'request' and one 'source'")
            self._file.close()
            return bytes(self._request)

    def hand_over(self) -> Path:
        """The file, which the caller has to delete from here on."""
        with self._lock:
            if self._discarded:
                raise GivenUp
            self._handed_over = True
            return self._path

    def discard(self) -> None:
        """Delete the file, unless it was handed over."""
        with self._lock:
            if self._handed_over:
                return
            self._discarded = True
            if self._file:
                with suppress(OSError):  # it may still have something to write to a full disk
                    self._file.close()
            delete(self._path)


def _read_request(data: bytes) -> BuildRequest:
    try:
        return BuildRequest.model_validate_json(data)
    except ValidationError as error:
        problems = explain(
            error.errors(include_url=False, include_context=False, include_input=False)
        )
        raise HTTPException(422, problems) from None


class Submissions:
    def __init__(self, config: Config, engine: Engine, threads: Threads, limits: Limits):
        self._folder = config.data_dir / "uploads"
        self._zip_limit = config.upload_limit
        self._engine = engine
        self._threads = threads
        self._limits = limits
        self._receiving = 0
        # Apart from the others, as each may wait for GitHub.
        self._submitting = Threads(16)

    async def take(self, request: Request) -> tuple[BuildView, bool]:
        """The build, and whether it is a new one."""
        caller = request.state.caller
        if is_form(request.scope):
            return await self._take_form(request, caller)
        kind = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        if kind != "application/json":
            raise HTTPException(
                422, "send application/json, or multipart/form-data to upload files"
            )
        wanted = _read_request(await request.body())
        return await self._submitting.run(self._engine.submit, wanted, caller, None)

    async def _take_form(self, request: Request, caller: Caller) -> tuple[BuildView, bool]:
        await self._check_disk()
        # Not a name of the engine's, which would take it for a build's and delete it.
        path = self._folder / f"incoming-{uuid4().hex}"
        form = UploadForm(request.headers["content-type"], path, self._zip_limit, self._limits.body)

        def submit(wanted: BuildRequest) -> tuple[BuildView, bool]:
            return self._engine.submit(wanted, caller, form.hand_over())

        try:
            wanted = _read_request(await self._receive(request, form))
            return await self._submitting.run(submit, wanted)
        finally:
            try:
                await self._threads.run(form.discard)
            except RuntimeError:  # there is no thread to be had
                form.discard()

    async def _check_disk(self) -> None:
        try:
            low = await self._threads.run(self._engine.low_disk)
        except OSError as error:
            logger.warning("could not read the free disk space: %s", error)
            raise unavailable("the server cannot read its free disk space", 60) from None
        if low:
            raise unavailable("low disk space on the server", 60)

    async def _receive(self, request: Request, form: UploadForm) -> bytes:
        if self._receiving >= self._limits.uploads:
            raise unavailable("the server is receiving other uploads: try again shortly")
        self._receiving += 1
        try:
            waiting = bytearray()
            async for data in request.stream():
                waiting += data
                if len(waiting) >= self._limits.write:
                    await self._threads.run(form.feed, bytes(waiting))
                    waiting.clear()
            await self._threads.run(form.feed, bytes(waiting))
            return await self._threads.run(form.finish)
        finally:
            self._receiving -= 1

"""Models and constants shared by the client and the server.

The client imports this, so it must not depend on anything in the server extra.
"""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
)

# How the server closes the WebSocket of a build. A connection that is lost has no code of these,
# but 1006, or 1005 for one that ends without a reason.
CLOSE_FINISHED = 1000  # the final state and the whole log were sent
CLOSE_FAILED = 1011  # an error in the server, or no answer to its pings: connect again
CLOSE_STOPPING = 1012  # the server is stopping: connect again, from the last offset
CLOSE_BAD_KEY = 4401  # the key was revoked meanwhile: do not try again
CLOSE_NO_BUILD = 4404  # there is no such build, or no longer: do not try again
# A WebSocket that is refused is never opened. It gets an HTTP status as any request does: 401
# without a valid key, 422 for a bad offset, 503 while the server stops.

# The most that a command may have.
COMMAND_ARGUMENTS = 1024
COMMAND_BYTES = 128 * 1024  # in all its arguments together, as UTF-8

ARTIFACT_PATHS = 20  # that one build may ask for
ARTIFACT_PATH_BYTES = 1024  # of each, as UTF-8

ObjectId = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]  # of a Git tree or commit


class State(StrEnum):
    QUEUED = "queued"
    PREPARING = "preparing"
    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    ERROR = "error"


FINAL: frozenset[State] = frozenset(
    {State.PASSED, State.FAILED, State.TIMED_OUT, State.CANCELLED, State.ERROR}
)


class _Sent(BaseModel):
    """Part of a request. What the server does not know in it is refused, as an older server would
    run something else than a newer client asked for. Answers may have more than a client knows."""

    model_config = ConfigDict(extra="forbid")


class GitHubSource(_Sent):
    kind: Literal["github"]
    # Longer than any that GitHub has.
    repo: str = Field(max_length=200)
    ref: str = Field(max_length=255)


class FilesSource(_Sent):
    kind: Literal["files"]
    tree: ObjectId
    head: ObjectId | None
    dirty: bool


def _check_size(command: list[str]) -> list[str]:
    if sum(len(argument.encode()) for argument in command) > COMMAND_BYTES:
        raise ValueError(f"the command is larger than {COMMAND_BYTES} bytes")
    return command


def check_artifact_path(text: str) -> str:
    """A file or folder that a build is to hand back, from the root of its source.

    Returns it as it is, or raises ValueError with a message for who asked for it.
    """
    try:
        size = len(text.encode())
    except UnicodeEncodeError:
        raise ValueError("a path of files to keep is not valid Unicode") from None
    if size > ARTIFACT_PATH_BYTES:
        raise ValueError(f"a path of files to keep is longer than {ARTIFACT_PATH_BYTES} bytes")
    parts = text.split("/")
    if any(part in ("", ".", "..") for part in parts) or any(sign in text for sign in "\\:\0"):
        raise ValueError(
            f"{text!r} is not a path of files to keep: it has to be relative to the root of the "
            "repository, such as 'dist/app', without '..', '\\' or ':'"
        )
    if parts[0].casefold() == ".git":
        raise ValueError(f"the path {text!r} is inside .git, from where no files are kept")
    return text


def _check_apart(paths: list[str]) -> list[str]:
    known = set(paths)
    if len(known) < len(paths):
        raise ValueError("a path of files to keep is given twice")
    for path in paths:
        parts = path.split("/")
        for end in range(1, len(parts)):
            if (above := "/".join(parts[:end])) in known:
                raise ValueError(f"the path {path!r} is inside {above!r}, which is asked for too")
    return paths


class BuildRequest(_Sent):
    request_id: UUID
    project: str
    # Only the first bad argument is reported, as there may be very many.
    command: Annotated[
        list[str],
        Field(max_length=COMMAND_ARGUMENTS, fail_fast=True),
        AfterValidator(_check_size),
    ]
    source: GitHubSource | FilesSource = Field(discriminator="kind")
    # What the server is to keep of the files that the build leaves, if it passes.
    artifacts: (
        Annotated[
            list[Annotated[str, AfterValidator(check_artifact_path)]],
            Field(min_length=1, max_length=ARTIFACT_PATHS, fail_fast=True),
            AfterValidator(_check_apart),
        ]
        | None
    ) = None

    @model_serializer(mode="wrap")
    def _as_before(self, serialize: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """Without artifacts if there are none: an older server would refuse them, and a request
        from before there were any has to stay the same to be recognized."""
        values = serialize(self)
        if self.artifacts is None:
            values.pop("artifacts", None)
        return values


class Artifacts(BaseModel):
    """The files of a build that the server keeps, in one zip."""

    size: int  # of the zip, in bytes
    files: int
    skipped: int  # links and special files, which are not in it
    sha256: str  # of the zip
    expires_at: datetime  # when it is deleted, or sooner if the server needs the room


class BuildView(BaseModel):
    id: int
    project: str
    command: list[str]
    state: State
    source_kind: str
    repo: str | None
    commit: str | None
    tree: str | None
    dirty: bool
    config_version: str
    client: str
    # Whether it was sent from the server's web page, as client then says "page". Older servers
    # do not say.
    from_page: bool = False
    user: str | None = None  # whose it is: older servers do not say
    position: int | None
    waiting_reason: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    exit_code: int | None
    reason: str | None
    step: str | None
    progress: int | None
    progress_message: str | None
    log_size: int
    log_cut: bool
    # Older servers say nothing of these.
    artifacts: Artifacts | None = None
    artifacts_reason: str | None = None  # why there are none, if they were asked for
    artifacts_requested: list[str] = []


class BuildDetail(BuildView):
    tail: list[str]  # last 30 lines


class LogChunk(BaseModel):
    offset: int
    next_offset: int
    text: str
    complete: bool

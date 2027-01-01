"""Models and constants shared by the client and the server.

The client imports this, so it must not depend on anything in the server extra.
"""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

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


class BuildDetail(BuildView):
    tail: list[str]  # last 30 lines


class LogChunk(BaseModel):
    offset: int
    next_offset: int
    text: str
    complete: bool

"""A request for a build, and the paths of the files that it asks the server to keep.

Random bytes are seldom a request. So each input is read as it is, and also as choices of what a
request is made of, which gets to the checks that come after its form.
"""

import json

import common
from pydantic import ValidationError

from localmason.protocol import (
    ARTIFACT_PATH_BYTES,
    ARTIFACT_PATHS,
    COMMAND_ARGUMENTS,
    COMMAND_BYTES,
    BuildRequest,
    check_artifact_path,
)

_REQUEST = {
    "request_id": "12345678-1234-5678-1234-567812345678",
    "project": "example",
    "command": ["pytest", "-q"],
    "source": {"kind": "files", "tree": "a" * 40, "head": None, "dirty": True},
}
_GITHUB = _REQUEST | {"source": {"kind": "github", "repo": "owner/name", "ref": "main"}}
# Names of folders and files, good and bad, of which paths are made.
_PARTS = ("dist", "app", "a b", "é", "", ".", "..", ".git", ".GIT", "c:", "a\\b", "\0", "\ud800")
_LONG = "x" * (ARTIFACT_PATH_BYTES // 2)
SEEDS = [
    json.dumps(_REQUEST).encode(),
    json.dumps(_GITHUB | {"artifacts": ["dist/app", "out"]}).encode(),
    json.dumps(_GITHUB | {"artifacts": ["../a", ".git/config"]}).encode(),
    b"dist/app",
    b"a/../b",
    b"C:\\a",
    b"\xff/a",
    # Choices: see _made_of(). Each byte picks one thing.
    bytes((0, 0, 0, 0, 0, 2, 1, 0, 1, 1, 1)),
    bytes((1, 0, 0, 0, 0, 3, 2, 0, 1, 1, 0, 1, 2, 3)),
    bytes((0, 0, 0, 0, 0, 2, 2, 0, 0, 1, 1)),
    bytes((0, 0, 0, 0, 1, 1, len(_PARTS), len(_PARTS))),  # a path that is too long
]


def _made_of(data: bytes) -> dict:
    """A request whose every field the next byte chooses. A byte of 0, and the end of the data,
    choose what is right."""
    chosen = iter(data)

    def pick(*choices):
        return choices[next(chosen, 0) % len(choices)]

    def path() -> str:
        parts = [pick(*_PARTS, _LONG) for _ in range(pick(1, 2, 3))]
        return "/".join(parts)

    source = pick(_REQUEST["source"], _GITHUB["source"])
    made = _REQUEST | {"source": dict(source)}
    made["request_id"] = pick(_REQUEST["request_id"], "1" * 32, "", 5)
    made["project"] = pick("example", "", None, 5, "x" * 300)
    # Also around the most that a command may have.
    made["command"] = pick(
        ["pytest"],
        [],
        ["x" * (COMMAND_BYTES // 2)] * 2,
        ["x" * (COMMAND_BYTES // 2)] * 2 + ["x"],
        ["é" * (COMMAND_BYTES // 2 + 1)],
        [""] * COMMAND_ARGUMENTS,
        [""] * (COMMAND_ARGUMENTS + 1),
        ["\ud800"],
        "pytest",
    )
    count = pick(0, 1, 2, 3, 4, ARTIFACT_PATHS, ARTIFACT_PATHS + 1)
    if count > 4:
        made["artifacts"] = [f"file{number}" for number in range(count)]
    elif count:
        made["artifacts"] = [path() for _ in range(count)]
    if field := pick(None, None, "source", "kind", "extra", "tree", "ref"):
        if field == "source":
            del made["source"]
        elif field == "extra":
            made["image"] = "any"
        else:
            made["source"][field] = pick("f" * 40, "x" * 300, "", None, "files")
    return made


def _check_below_root(path: str) -> None:
    parts = path.split("/")
    assert not any(part in ("", ".", "..") for part in parts), path
    assert not any(sign in path for sign in "\\:\0"), path
    assert parts[0].casefold() != ".git", path


def _check_request(data: bytes | str) -> None:
    try:
        request = BuildRequest.model_validate_json(data)
    except ValidationError:
        return
    # The server stores it like this, and compares a repeated request with that.
    assert BuildRequest.model_validate_json(request.model_dump_json()) == request
    assert len(request.command) <= COMMAND_ARGUMENTS
    assert sum(len(argument.encode()) for argument in request.command) <= COMMAND_BYTES
    paths = request.artifacts or []
    assert len(paths) <= ARTIFACT_PATHS and len(set(paths)) == len(paths), paths
    for path in paths:
        _check_below_root(path)
        assert not any(path.startswith(f"{other}/") for other in paths), paths


def one_input(data: bytes) -> None:
    _check_request(data)
    _check_request(json.dumps(_made_of(data)))

    text = data.decode("utf-8", "surrogateescape")
    try:
        path = check_artifact_path(text)
    except ValueError:
        return
    assert path == text
    _check_below_root(path)


if __name__ == "__main__":
    common.run(one_input, SEEDS)

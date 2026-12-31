import json
import subprocess
import sys
from uuid import uuid4

import pytest
from pydantic import ValidationError

from localmason.protocol import (
    COMMAND_ARGUMENTS,
    COMMAND_BYTES,
    FINAL,
    BuildRequest,
    FilesSource,
    GitHubSource,
    State,
)


def request(source):
    return {"request_id": str(uuid4()), "project": "example", "command": ["true"], "source": source}


GITHUB = request({"kind": "github", "repo": "owner/name", "ref": "main"})


def test_final_states():
    assert {s.value for s in State} - {s.value for s in FINAL} == {"queued", "preparing", "running"}
    assert {s.value for s in FINAL} == {"passed", "failed", "timed_out", "cancelled", "error"}


@pytest.mark.parametrize(
    "source, model",
    [
        ({"kind": "github", "repo": "owner/name", "ref": "main"}, GitHubSource),
        ({"kind": "files", "tree": "a" * 40, "head": None, "dirty": True}, FilesSource),
    ],
)
def test_source_kind_selects_model(source, model):
    assert type(BuildRequest.model_validate(request(source)).source) is model


def test_unknown_source_kind_rejected():
    with pytest.raises(ValidationError):
        BuildRequest.model_validate(request({"kind": "svn", "repo": "owner/name", "ref": "main"}))


@pytest.mark.parametrize(
    "change",
    [
        {"tree": "a" * 39},
        {"tree": "a" * 41},
        {"tree": "A" * 40},
        {"tree": "a" * 40 + "\n"},
        {"tree": "٠" * 40},
        {"tree": ""},
        {"head": "x" * 40},
        {"head": ""},
        {"repo": "o/" + "n" * 199},
        {"ref": "r" * 256},
    ],
)
def test_a_bad_source_is_refused(change):
    if "repo" in change or "ref" in change:
        source = {"kind": "github", "repo": "o/" + "n" * 198, "ref": "r" * 255}
    else:
        source = {"kind": "files", "tree": "a" * 40, "head": "0" * 40, "dirty": True}
    BuildRequest.model_validate(request(source))
    with pytest.raises(ValidationError, match=next(iter(change))):
        BuildRequest.model_validate(request(source | change))


def test_the_size_of_a_command():
    assert (COMMAND_ARGUMENTS, COMMAND_BYTES) == (1024, 131_072)
    for command in (["x"] * 1024, ["x" * 131_072], ["€" * 43_690, "", "xx"], []):
        assert BuildRequest.model_validate(GITHUB | {"command": command}).command == command
    for command in (["x"] * 1025, ["x" * 131_072, "x"], ["€" * 43_691]):
        with pytest.raises(ValidationError, match="command"):
            BuildRequest.model_validate(GITHUB | {"command": command})


def test_many_bad_arguments_are_one_error():
    body = json.dumps(GITHUB | {"command": [1] * 500_000})
    with pytest.raises(ValidationError) as refusal:
        BuildRequest.model_validate_json(body)
    assert refusal.value.error_count() == 1


def test_import_does_not_load_server_packages():
    code = (
        "import sys, localmason.protocol;"
        "print([m for m in ('docker', 'fastapi', 'multipart', 'uvicorn', 'localmason.server')"
        " if m in sys.modules])"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "[]"

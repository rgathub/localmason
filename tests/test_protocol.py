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
    BuildView,
    FilesSource,
    GitHubSource,
    LogChunk,
    State,
    check_artifact_path,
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


FILES = request({"kind": "files", "tree": "a" * 40, "head": None, "dirty": True})


@pytest.mark.parametrize("whole", [GITHUB, FILES])
def test_what_is_not_known_in_a_request_is_refused(whole):
    """An older server would run something else than a newer client asked for."""
    for bad in (whole | {"new": 1}, whole | {"source": whole["source"] | {"new": 1}}):
        with pytest.raises(ValidationError, match="new\n  Extra inputs are not permitted"):
            BuildRequest.model_validate(bad)


def test_what_is_not_known_in_an_answer_is_ignored():
    chunk = {"offset": 0, "next_offset": 1, "text": "x", "complete": True}
    assert LogChunk.model_validate(chunk | {"new": 1}).model_dump() == chunk


def answer():
    """What a server of this version says of a build, as far as it has to be there."""
    return dict.fromkeys(BuildView.model_fields) | {
        "id": 1, "project": "example", "command": ["true"], "state": "queued",
        "source_kind": "files", "dirty": False, "config_version": "v", "client": "laptop",
        "created_at": "2027-01-01T00:00:00Z", "log_size": 0, "log_cut": False,
        "artifacts_requested": [], "from_page": False,
    }  # fmt: skip


def test_an_older_server_does_not_say_whose_a_build_is():
    fields = answer()
    del fields["user"]
    assert BuildView.model_validate(fields).user is None
    assert BuildView.model_validate(fields | {"user": "anna"}).user == "anna"


def test_an_older_server_says_nothing_of_files():
    fields = answer()
    for name in ("artifacts", "artifacts_reason", "artifacts_requested"):
        del fields[name]
    view = BuildView.model_validate(fields)
    assert (view.artifacts, view.artifacts_reason, view.artifacts_requested) == (None, None, [])


def test_a_request_without_files_is_as_before():
    """So an older server takes it, and one that is repeated is still recognized."""
    for plain in (GITHUB, GITHUB | {"artifacts": None}):
        sent = BuildRequest.model_validate(plain)
        assert sent.artifacts is None
        assert sent.model_dump(mode="json") == json.loads(sent.model_dump_json()) == GITHUB
    wanted = GITHUB | {"artifacts": ["dist"]}
    assert BuildRequest.model_validate(wanted).model_dump(mode="json") == wanted


@pytest.mark.parametrize(
    "path", ["dist", "src/app/static", "a b/é", ".github", "a/.git", "..a/b..", "x" * 1024]
)
def test_a_path_of_files(path):
    assert check_artifact_path(path) == path
    assert BuildRequest.model_validate(GITHUB | {"artifacts": [path]}).artifacts == [path]


@pytest.mark.parametrize(
    "path",
    [
        *("", ".", "..", "/", "/dist", "dist/", "a//b", "a/./b", "a/../b", "../a", "./a"),
        *("a\\b", "C:/a", "C:a", "a:b", "a\0b", ".git", ".GIT/config", ".git/hooks"),
        *("x" * 1025, "é" * 513, "\ud800"),
    ],
)
def test_a_bad_path_of_files(path):
    with pytest.raises(ValueError, match="path"):
        check_artifact_path(path)
    with pytest.raises(ValidationError, match="artifacts"):
        BuildRequest.model_validate(GITHUB | {"artifacts": [path]})


def test_paths_of_files_together():
    def check(paths):
        return BuildRequest.model_validate(GITHUB | {"artifacts": paths})

    check([f"p{n}" for n in range(20)])
    check(["a", "ab", "a-b/c"])
    for bad in ([], [f"p{n}" for n in range(21)], ["a", "a"], ["a", "b", "a/c"], ["a/b/c", "a/b"]):
        with pytest.raises(ValidationError, match="artifacts"):
            check(bad)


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

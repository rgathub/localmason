import subprocess
import sys
from uuid import uuid4

import pytest
from pydantic import ValidationError

from localmason.protocol import FINAL, BuildRequest, FilesSource, GitHubSource, State


def request(source):
    return {"request_id": str(uuid4()), "project": "example", "command": ["true"], "source": source}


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

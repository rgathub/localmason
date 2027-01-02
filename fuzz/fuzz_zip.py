"""The zip of files that a client sends, which the server reads and unpacks as root."""

import io
import os
import re
import stat
import tempfile
import zipfile
from collections.abc import Iterable, Iterator
from contextlib import closing
from pathlib import Path

import common

from localmason import source

LIMIT = 2**20  # bytes that an input may unpack to, so that none fills the disk


def _zip(*entries: tuple[str, int, bytes]) -> bytes:
    """Of (name, Unix mode, data). Stored, so that a change of a byte is a change of the data."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, mode, data in entries:
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = mode << 16
            archive.writestr(info, data)
    return out.getvalue()


SEEDS = [
    _zip(
        ("a.txt", 0o100644, b"a\n"),
        ("docs/run.sh", 0o100755, b"#!/bin/sh\n"),
        ("docs/link", stat.S_IFLNK, b"../a.txt"),
    ),
    _zip(("docs/up", stat.S_IFLNK, b".."), ("docs/up/x", 0o100644, b"x")),
    _zip(("../outside", 0o100644, b"x")),
    _zip(("../../../../../../outside", 0o100644, b"x")),
    _zip(("/outside", 0o100644, b"x")),
    _zip(("link", stat.S_IFLNK, b"../outside")),
    _zip(("a", 0o100644, b"x"), ("a/b", 0o100644, b"x")),
    _zip(),
]


def _check_names(entries: Iterable[source.Entry]) -> Iterator[source.Entry]:
    """Fail for a path that read_zip promises never to give, before it is written. Where it would
    lead cannot all be looked at afterwards, and a write that the system refuses shows nothing."""
    for entry in entries:
        parts = entry.path.split("/")
        assert not (
            any(part in ("", ".", "..") for part in parts)  # "" also of an absolute path
            or any(sign in entry.path for sign in "\\\0")
            or re.match("[A-Za-z]:", entry.path)
        ), f"{entry.path!r} leads outside"
        yield entry


def _check_inside(root: Path, target: Path) -> None:
    """Fail if anything was written beside the target, or if a link in it leads out of it."""
    folder = target
    while folder != root:
        above = folder.parent
        expected = {folder.name} | ({"upload.zip"} if above == root else set())
        if above.exists():
            assert set(os.listdir(above)) <= expected, f"written into {above}"
        folder = above
    inside = Path(os.path.realpath(target))
    for parent, folders, files in os.walk(target):
        for name in (*folders, *files):
            path = os.path.join(parent, name)
            if os.path.islink(path):
                assert Path(os.path.realpath(path)).is_relative_to(inside), f"{path} leads out"


def one_input(data: bytes) -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        upload = root / "upload.zip"
        upload.write_bytes(data)
        # Deep down, so that a path which climbs out of the source stays where it is seen.
        target = root / "a" / "b" / "c" / "src"
        try:
            # Closed also after a failure, as Windows deletes no folder with an open file in it.
            with closing(source.read_zip(upload, LIMIT)) as entries:
                source.unpack(_check_names(entries), target)
        except source.SourceError:
            pass
        _check_inside(root, target)


if __name__ == "__main__":
    common.run(one_input, SEEDS)

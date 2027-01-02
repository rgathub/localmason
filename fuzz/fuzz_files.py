"""The zip with a build's files, which the client gets from a server and puts into a repository.

Both ways into the disk run on a real folder: over the paths in a working folder, and into a new
folder. Git is a stand-in, as a process for each input would take far longer than all the rest.

An input that does not begin as a zip does is taken for a list of entries, "name<TAB>content" on
each line, so that a change of a name still leaves a zip that can be read.
"""

import io
import json
import os
import shutil
import stat
import struct
import tempfile
import warnings
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import common

from localmason.client import files

ASKED = ["out", "one.log", "dist/app"]  # the paths that the build was asked for
TRACKED = b"src/main.txt\0"
# In the working folder, beside the paths: these must stay as they are.
BESIDE = ("src/main.txt", "keep.log", "out.log", "dist/keep", "one.log.txt")


def _zip(*entries: tuple[str, bytes] | tuple[str, bytes, int]) -> bytes:
    """Of (name, data) or (name, data, Unix mode). Stored, and the names are as they are."""
    out = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # zipfile warns of a name that is there twice
        with zipfile.ZipFile(out, "w") as archive:
            for name, data, *mode in entries:
                info = zipfile.ZipInfo("x", date_time=(1980, 1, 1, 0, 0, 0))
                info.filename = info.orig_filename = name  # which ZipInfo() would change
                info.external_attr = (mode[0] if mode else 0o100644) << 16
                archive.writestr(info, data)
    return out.getvalue()


def _lying(size: int) -> bytes:
    """A zip with one file of 8 bytes, which says that it has another size."""
    data = bytearray(_zip(("out/a", b"12345678")))
    for signature, at in ((b"PK\x03\x04", 22), (b"PK\x01\x02", 24)):
        struct.pack_into("<I", data, data.index(signature) + at, size)
    return bytes(data)


SEEDS = [
    _zip(
        ("out/a", b"a"),
        ("out/deep/b.sh", b"#!/bin/sh\n", 0o100755),
        ("one.log", b"new"),
        ("dist/app/x", b"x"),
    ),
    _zip(),
    _zip(("out", b"a file in place of the folder")),
    *(
        _zip((name, b"x"))
        for name in (
            *("../outside", "out/../../outside", "out/../../../../../../outside", "/outside"),
            *("C:/outside", "out/C:/outside", "out\\..\\..\\outside", "out//a", "out/./a"),
            *("src/main.txt", "out.log", "dist/keep", "dist/appx", "OUT/a", "Out"),
            *("out/CON", "out/nul.txt", "out/a.", "out/a ", "out/a:b", "out/a\0b", "out/a?"),
            *("out/.git/config", "out/.GIT", "out/GIT~1/x", "out/.g\u200cit/x", "out/é"),
        )
    ),
    _zip(("out/link", b"../../beside.txt", stat.S_IFLNK | 0o777)),
    _zip(("out/fifo", b"", stat.S_IFIFO | 0o644)),
    _zip(("out/a", b"1"), ("out/a", b"2")),
    _zip(("out/a", b"1"), ("out/a/b", b"2")),
    _zip(("out/A/b", b"1"), ("out/a/c", b"2")),
    _lying(0),
    _lying(7),
    _lying(9),
    b"out/a\t1\nout/deep/b\t2\none.log\t3",
    b"out/a\t1\nout/../keep.log\t2",
]


def _listed(data: bytes) -> bytes:
    entries = []
    for line in data.split(b"\n")[:8]:
        name, _, content = line.partition(b"\t")
        if name:
            entries.append((name.decode(errors="replace")[:300], content))
    return _zip(*entries)


class _Git:
    """It tracks one file, and ignores what is in "out" and what ends in ".log"."""

    def output(self, *args) -> bytes:
        assert args == ("ls-files", "-z"), args
        return TRACKED

    def run(self, *args, check, stdin):
        assert args == ("check-ignore", "-z", "--stdin"), args
        names = stdin.read().split(b"\0")[:-1]
        ignored = [n for n in names if n.startswith(b"out/") or n.endswith(b".log")]
        return SimpleNamespace(
            returncode=0 if ignored else 1, stdout=b"".join(n + b"\0" for n in ignored), stderr=b""
        )


def _link(place: str, target: str) -> None:
    """A link to a folder, which on Windows is a junction, as that needs no rights."""
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(target, place)
    else:
        os.symlink(target, place)


def _set_up(root: Path) -> Path:
    """A working folder with something at the paths, beside them, and outside of it."""
    repo = root / "a" / "b" / "c" / "repo"  # deep down, so that what climbs out is still seen
    for name in (".git/localmason", "src", "out", "dist"):
        (repo / name).mkdir(parents=True)
    for name in BESIDE:
        (repo / name).write_bytes(b"mine")
    (repo / "one.log").write_bytes(b"ignored")
    (repo / "out" / "old").write_bytes(b"earlier")
    noted = {"files": {"out/old": sha256(b"earlier").hexdigest()}}
    (repo / ".git" / "localmason" / "files.json").write_text(json.dumps(noted), "utf-8")
    outside = root / "a" / "outside"
    outside.mkdir()
    (outside / "theirs").write_bytes(b"theirs")
    # A link at a path that is replaced goes, and what it leads to stays.
    _link(str(repo / "out" / "door").removeprefix("\\\\?\\"), str(outside).removeprefix("\\\\?\\"))
    return repo


def _snapshot(folder: str, above: str = "") -> dict[str, object]:
    """All below a folder: the content of each file, and what each link names. No link is
    followed, and none of the code under test is asked."""
    found: dict[str, object] = {}
    for entry in os.scandir(folder):
        name = f"{above}{entry.name}"
        if entry.is_symlink() or os.path.isjunction(entry.path):
            found[name] = ("link", os.readlink(entry.path))
        elif entry.is_dir(follow_symlinks=False):
            found[name] = "folder"
            found |= _snapshot(entry.path, f"{name}/")
        else:
            with open(entry.path, "rb") as file:
                found[name] = file.read()
    return found


def _changed(before: dict, after: dict) -> set[str]:
    return {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}


def _check_only(before: dict, after: dict, places: list[str]) -> None:
    """Fail for a change that is not at one of the places, or a folder that leads to one."""
    for name in _changed(before, after):
        if any(name == place or name.startswith(f"{place}/") for place in places):
            continue
        leads = any(place.startswith(f"{name}/") for place in places)
        made = name not in before and after[name] == "folder"
        assert leads and made, f"{name} was written, replaced or deleted"


@contextmanager
def _checked_names() -> Iterator[None]:
    """Fail for a name that the client promises never to write, before it is written: where it
    would lead cannot all be looked at afterwards, and a write that the system refuses shows
    nothing."""
    unpack = files._unpack

    def checked(archive, member, out):
        parts = member.path.split("/")
        assert not (
            any(part in ("", ".", "..") or part.casefold() == ".git" for part in parts)
            or any(sign in member.path for sign in "\\:\0")
            or not any(member.path == one or member.path.startswith(f"{one}/") for one in ASKED)
        ), f"{member.path!r} is not a name to write"
        return unpack(archive, member, out)

    with mock.patch.object(files, "_unpack", checked):
        yield


def _into_the_repository(zip_path: Path, repo: Path, root: str) -> None:
    place = files.Place(files.Repo(repo, repo / ".git"), replace=True)
    before = _snapshot(root)
    try:
        place.put(zip_path, ASKED)
        done = True
    except files.FilesError:
        done = False
    after = _snapshot(root)
    inside = repo.relative_to(root).as_posix()
    notes = f"{inside}/.git/localmason"
    left = [name for name in after if name.startswith(f"{notes}/get-")]
    assert not left, f"left behind: {left}"
    # All of them, or none.
    places = [f"{inside}/{path}" for path in ASKED] if done else []
    _check_only(before, after, [*places, f"{notes}/lock", f"{notes}/files.json"])


def _into_a_new_folder(zip_path: Path, folder: Path, root: str) -> None:
    before = _snapshot(root)
    try:
        files.NewFolder(folder).put(zip_path, ASKED)
        done = True
    except files.FilesError:
        done = False
    name = folder.relative_to(root).as_posix()
    # Or it is not even made.
    places = [f"{name}/{path}" for path in ASKED] if done else []
    _check_only(before, _snapshot(root), places)


def one_input(data: bytes) -> None:
    if not data.startswith(b"PK"):
        data = _listed(data)
    # Longer than Windows takes without this, as a name in the zip can be.
    temporary = files._long(tempfile.mkdtemp(prefix="fuzz-files-"))
    try:
        root = Path(temporary)
        zip_path = root / "files.zip"
        zip_path.write_bytes(data)
        repo = _set_up(root)
        # That the files survive a power cut is not looked at here, and takes long.
        with (
            mock.patch.object(files, "git_at", lambda folder: _Git()),
            mock.patch.object(os, "fsync", lambda descriptor: None),
            _checked_names(),
        ):
            _into_the_repository(zip_path, repo, temporary)
            _into_a_new_folder(zip_path, repo.parent / "new", temporary)
    finally:
        with suppress(OSError):
            shutil.rmtree(temporary)


if __name__ == "__main__":
    common.run(one_input, SEEDS)

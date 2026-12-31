"""Source files of a build: their Git tree ID, and reading and writing them safely.

The server unpacks as root, so every path and link is checked before it is written. The
client imports this, so it must not depend on anything in the server extra.
"""

import copy
import hashlib
import io
import os
import re
import stat
import struct
import sys
import zipfile
import zlib
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, get_args

Mode = Literal["100644", "100755", "120000"]
MODES = get_args(Mode)
LINK = "120000"

MAX_FILE = 512 * 1024**2  # a file is held in memory, and the server has 2 GB
MAX_PATH = 4096  # in bytes, as on Linux
MAX_LINK = 4096
LFS_PREFIX = b"version https://git-lfs.github.com/spec/v1"


@dataclass(frozen=True)
class Entry:
    path: str
    mode: Mode
    data: bytes  # for a link, its target


class SourceError(ValueError):
    """The source files cannot be used."""


def _git_hash(kind: bytes, data: bytes) -> bytes:
    digest = hashlib.sha1(b"%s %d\0" % (kind, len(data)))
    digest.update(data)
    return digest.digest()


class _Tree:
    """The paths seen so far, refusing any that could not all exist in one folder."""

    def __init__(self):
        # Folder path ("" is the root) to {name: (mode, hash)}; a subfolder's value is None.
        # A folder is always added after its parent.
        self._folders: dict[str, dict] = {"": {}}

    def add(self, path: str, mode: str, data: bytes | None = None) -> None:
        """Take in one path. The data is only needed for a path that hash() will cover."""
        parts = path.split("/")
        try:
            size = len(path.encode())
        except UnicodeEncodeError:
            raise SourceError(f"{path!r}: the name is not valid UTF-8") from None
        if (
            size > MAX_PATH
            or "\0" in path
            or "\\" in path
            or re.match("[A-Za-z]:", path)
            or any(part in ("", ".", "..") for part in parts)
        ):
            raise SourceError(f"{path!r}: unsafe path")
        if any(part.casefold() == ".git" for part in parts):
            raise SourceError(f"{path!r}: .git folders are not allowed")
        if mode not in MODES:
            raise SourceError(f"{path!r}: unsupported file mode {mode}")

        folder = ""
        for part in parts[:-1]:
            child = f"{folder}/{part}" if folder else part
            if child not in self._folders:
                if existing := self._folders[folder].get(part):
                    kind = "a link" if existing[0] == LINK else "a file"
                    raise SourceError(f"{path!r}: {child!r} is {kind}, not a folder")
                self._folders[folder][part] = None
                self._folders[child] = {}
            folder = child
        if path in self._folders:
            kind = "a link" if mode == LINK else "a file"
            raise SourceError(f"{path!r} is both a folder and {kind}")
        if parts[-1] in self._folders[folder]:
            raise SourceError(f"{path!r} appears twice")
        digest = None if data is None else _git_hash(b"blob", data)
        self._folders[folder][parts[-1]] = (mode, digest)

    def hash(self) -> str:
        """The Git tree ID."""
        hashes: dict[str, bytes] = {}
        for folder, children in reversed(self._folders.items()):
            records = []
            for name, value in children.items():
                if value is None:
                    mode, digest = "40000", hashes[f"{folder}/{name}" if folder else name]
                    order = name.encode() + b"/"  # Git sorts a folder as if it ended in "/"
                else:
                    mode, digest = value
                    order = name.encode()
                records.append((order, b"%s %s\0%s" % (mode.encode(), name.encode(), digest)))
            hashes[folder] = _git_hash(b"tree", b"".join(record for _, record in sorted(records)))
        return hashes[""].hex()


def _check_link(path: str, target: bytes) -> None:
    """Refuse a link that could lead outside the source root.

    ".." may only come first. After a folder name it would be worked out from wherever that
    name really leads, which may be another link: "d/up/.." is outside if d/up points to
    the root. With this rule, and no entry below a link, chains of links stay inside.
    """
    if len(target) > MAX_LINK:
        raise SourceError(f"{path!r}: link target longer than {MAX_LINK} bytes")
    if not target or b"\0" in target or b"\\" in target:
        raise SourceError(f"{path!r}: unusable link target")
    parts = [part for part in target.split(b"/") if part not in (b"", b".")]
    climbs = 0
    while climbs < len(parts) and parts[climbs] == b"..":
        climbs += 1
    if target.startswith(b"/") or re.match(rb"[A-Za-z]:", target) or climbs > path.count("/"):
        raise SourceError(f"{path!r}: link points outside the source")
    if b".." in parts[climbs:]:
        raise SourceError(f"{path!r}: link target has '..' after a folder name")


def _check_data(path: str, mode: str, data: bytes) -> None:
    if len(data) > MAX_FILE:
        raise SourceError(f"{path!r} is larger than {MAX_FILE} bytes")
    if mode == LINK:
        _check_link(path, data)
    elif len(data) < 1024 and data.startswith(LFS_PREFIX):
        raise SourceError(f"{path!r} is a Git LFS pointer, and Git LFS is not supported")


def tree_id(entries: Iterable[Entry]) -> str:
    """The ID Git would give a tree of these files."""
    tree = _Tree()
    for entry in entries:
        tree.add(entry.path, entry.mode, entry.data)
    return tree.hash()


def write_zip(entries: Iterable[Entry], out: Path) -> None:
    """The same entries in the same order give the same bytes."""
    with zipfile.ZipFile(out, "w") as archive:
        for entry in entries:
            info = zipfile.ZipInfo(entry.path, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3  # Unix, so that the mode is kept, also when written on Windows
            info.external_attr = int(entry.mode, 8) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, entry.data)


@contextmanager
def _reading_zip() -> Iterator[None]:
    """Turn whatever zipfile raises over a bad file into SourceError."""
    try:
        yield
    except SourceError:
        raise
    except (
        zipfile.BadZipFile,
        zlib.error,
        struct.error,
        EOFError,
        OSError,
        OverflowError,
        NotImplementedError,
        RuntimeError,
        ValueError,
    ) as error:
        raise SourceError(f"the zip is damaged or unsupported: {error}") from error


def _read_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int) -> bytes | None:
    """The content of one entry, or None as soon as it proves longer than the limit."""
    # zipfile stops at the size the header claims, so claim more than can be there.
    info = copy.copy(info)
    info.file_size = sys.maxsize
    content = io.BytesIO()
    with archive.open(info) as member:
        while chunk := member.read(65536):
            content.write(chunk)
            if content.tell() > limit:
                return None
    return content.getvalue()


def read_zip(path: Path, max_unpacked: int = 2 * 1024**3) -> Iterator[Entry]:
    """Yield the files in a zip, in its order.

    All names, modes and link targets are checked before the first entry is yielded.
    """
    total = 0

    def read(info: zipfile.ZipInfo) -> bytes:
        nonlocal total
        name = info.orig_filename
        with _reading_zip():
            data = _read_member(archive, info, min(MAX_FILE, max_unpacked - total))
        if data is None:
            if max_unpacked - total < MAX_FILE:
                raise SourceError(f"the files unpack to more than {max_unpacked} bytes")
            raise SourceError(f"{name!r} is larger than {MAX_FILE} bytes")
        total += len(data)
        return data

    with path.open("rb") as file:
        with _reading_zip():
            archive = zipfile.ZipFile(file)
        tree = _Tree()
        members = []  # (entry information, mode)
        for info in archive.infolist():
            # orig_filename: filename has been cut at a NUL and, on Windows, lost backslashes.
            name = info.orig_filename
            if name.endswith("/"):
                continue
            if info.flag_bits & 0x1:
                raise SourceError(f"{name!r} is encrypted")
            # Other methods expand a whole block in memory before it can be counted.
            if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise SourceError(f"{name!r}: unsupported compression method")
            unix_mode = info.external_attr >> 16
            mode = f"{unix_mode:o}"
            tree.add(name, mode)
            if stat.S_ISLNK(unix_mode):
                _check_data(name, mode, read(info))  # read again later rather than kept
            members.append((info, mode))

        total = 0  # the links are about to be counted again
        for info, mode in members:
            name = info.orig_filename
            data = read(info)
            _check_data(name, mode, data)
            yield Entry(name, mode, data)
            del data  # not to hold one file while reading the next


def _write(entry: Entry, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if entry.mode == LINK:
        os.symlink(os.fsdecode(entry.data), path)
        return
    with path.open("xb") as file:  # never through something that is already there
        file.write(entry.data)
    path.chmod(0o755 if entry.mode == "100755" else 0o644)


def unpack(entries: Iterable[Entry], target: Path) -> str:
    """Write the files into an empty or missing folder and return their tree ID.

    Each entry is checked before it is written. After a SourceError the folder holds the
    entries written so far.
    """
    try:
        target.mkdir(parents=True, exist_ok=True)
        if any(target.iterdir()):
            raise SourceError(f"{target} is not empty")
    except OSError as error:
        raise SourceError(f"cannot unpack into {target}: {error}") from error

    tree = _Tree()
    for entry in entries:
        # A path that passes has no link among its parents, so it stays inside the target.
        tree.add(entry.path, entry.mode, entry.data)
        _check_data(entry.path, entry.mode, entry.data)
        try:
            _write(entry, target / entry.path)
        except (OSError, ValueError) as error:
            raise SourceError(f"cannot write {entry.path!r}: {error}") from error
        del entry  # not to hold one file while the next is produced
    return tree.hash()

"""The files of a build that the server keeps: packing them, and the folder where the zips are.

What a build wrote is not trusted: nothing here follows a link, and everything has a limit. The
folder may be a network share, on which any call can hang, so the engine calls all of this in
threads that it does not wait for for long, and holds no lock meanwhile.
"""

import hashlib
import os
import secrets
import stat
import sys
import zipfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from localmason.server.config import MAX_FILES, MAX_NAMES, MIB, ConfigError, zip_size_at_most
from localmason.server.workspace import OpenFolder
from localmason.source import MAX_DEPTH, MAX_PATH

CHUNK = MIB  # bytes read at once
# The user who stands for everybody: on Unraid, where guests have it as well, and elsewhere.
NOBODY = (99, 65534)
STOPPED = "collecting the files was stopped"


class CollectError(Exception):
    """The files cannot be kept. The message is for the client."""


@dataclass(frozen=True)
class Collected:
    size: int  # of the zip, in bytes
    files: int
    skipped: int  # links and special files, which were left out
    sha256: str  # of the zip


def collect(
    source: Path,
    paths: Sequence[str],
    out: Path,
    limit: int,
    stop: Callable[[], bool],
    make_room: Callable[[int], None] = lambda size: None,
) -> Collected:
    """Pack these files and folders of a build into a new zip: all of them, or none.

    The paths are ones that check_artifact_path() lets through, and none is inside another. They
    may have this many bytes together before they are packed. Folders without a file are left
    out. The same files give the same zip.

    make_room is called before anything is written, with the most bytes that the zip can take.
    After an error, out may be there and is to be deleted.
    """
    try:
        root = OpenFolder(str(source))
    except OSError:
        raise CollectError("the build's workspace is gone from the server") from None
    found = _Found(limit, stop)
    for path in paths:
        found.add(root, path)
    make_room(found.most_packed())
    with open(out, "xb", buffering=CHUNK, opener=_private) as file:
        writer = _Hashing(file)
        with zipfile.ZipFile(writer, "w") as archive:
            left = limit
            for path, opened in _opened(root, sorted(found.files)):
                with opened:
                    left -= _pack(archive, path, opened, left, limit, stop)
        file.flush()
        os.fsync(file.fileno())
    return Collected(writer.size, len(found.files), found.skipped, writer.hash.hexdigest())


class _Found:
    """What there is to pack, which is known before anything is written."""

    def __init__(self, limit: int, stop: Callable[[], bool]):
        self.files: list[str] = []
        self.skipped = 0
        self._folders = 0
        self._size = 0
        self._names = 0  # bytes in the paths of the files
        self._memory = 0  # bytes that all paths take here
        self._limit = limit
        self._stop = stop

    def add(self, root: OpenFolder, path: str) -> None:
        """Take in a path that was asked for."""
        folder = root
        *parents, name = path.split("/")
        for parent in parents:
            kind = _kind(folder, parent, path)
            if kind == "link":
                raise CollectError(f"{path!r} goes through a link after the build")
            if kind != "folder":
                raise CollectError(f"{path!r} does not exist after the build")
            folder = _enter(folder, parent, path)
        kind = _kind(folder, name, path)
        if kind is None:
            raise CollectError(f"{path!r} does not exist after the build")
        if kind == "link":
            raise CollectError(f"{path!r} is a link after the build, and links are not followed")
        if kind == "other":
            raise CollectError(f"{path!r} is neither a file nor a folder after the build")
        if kind == "folder":
            self._add_folder(folder, name, path)
            return
        try:
            with folder.open_file(name) as file:
                size = os.fstat(file.fileno()).st_size
        except OSError:
            raise _changed(path) from None
        self._add_file(path, size)

    def _add_folder(self, base: OpenFolder, name: str, path: str) -> None:
        # Always the deepest first, so no more folders are open at once than a path has parts.
        waiting = [(base, name, path)]
        while waiting:
            self._check()
            base, name, path = waiting.pop()
            here = _enter(base, name, path)
            try:
                with here.entries() as entries:
                    for entry in entries:
                        self._check()
                        inner = f"{path}/{entry.name}"
                        if entry.is_junction() or entry.is_symlink():
                            self.skipped += 1
                        elif entry.is_dir(follow_symlinks=False):
                            self._count_folder(inner)
                            waiting.append((here, entry.name, inner))
                        elif entry.is_file(follow_symlinks=False):
                            self._add_file(inner, entry.stat(follow_symlinks=False).st_size)
                        else:
                            self.skipped += 1
            except OSError:
                raise _changed(path) from None

    def _check(self) -> None:
        if self._stop():
            raise CollectError(STOPPED)

    def _count_folder(self, path: str) -> None:
        size = _check_name(path)
        # Its name, too, and what else it takes to have it wait.
        self._take_memory(path, size, 250 + sys.getsizeof(path.rpartition("/")[2]))
        self._folders += 1
        if self._folders > MAX_FILES:
            raise CollectError(f"there are more than {MAX_FILES} folders to keep")

    def _add_file(self, path: str, size: int) -> None:
        length = _check_name(path)
        self._names += length
        self._take_memory(path, length, 24)  # with its place in the list and in a sorted one
        self.files.append(path)
        if len(self.files) > MAX_FILES:
            raise CollectError(f"there are more than {MAX_FILES} files to keep")
        self._size += size  # not the disk space, as a zip has the holes of a file as well
        if self._size > self._limit:
            raise _too_large(self._limit)

    def _take_memory(self, path: str, length: int, more: int) -> None:
        # One unusual character makes all others in a path take as much as it does. The bytes in
        # UTF-8 can still be more, and are what the zip has to have room for.
        self._memory += max(sys.getsizeof(path), length) + more
        if self._memory > MAX_NAMES:
            raise CollectError(
                "the names of the files and folders to keep take more than "
                f"{MAX_NAMES // MIB} MB of memory together"
            )

    def most_packed(self) -> int:
        return zip_size_at_most(self._size, len(self.files), self._names)


def _check_name(path: str) -> int:
    """Refuse a name that a zip cannot hold or that is odd enough to be trouble. Its bytes."""
    try:
        size = len(path.encode())
    except UnicodeEncodeError:
        raise CollectError(f"the name {path!r} is not valid UTF-8") from None
    if "\\" in path:  # which some programs for zips take for a separator
        raise CollectError(f"the name {path!r} has a backslash, which not every system can have")
    if size > MAX_PATH:
        raise CollectError(f"a path of a file or folder to keep is longer than {MAX_PATH} bytes")
    if path.count("/") >= MAX_DEPTH:
        raise CollectError(f"a path of a file or folder to keep has more than {MAX_DEPTH} parts")
    return size


def _kind(folder: OpenFolder, name: str, path: str) -> str | None:
    try:
        return folder.kind(name)
    except OSError:  # as for a name that is too long
        raise _changed(path) from None


def _enter(folder: OpenFolder, name: str, path: str) -> OpenFolder:
    try:
        return OpenFolder(name, folder)
    except OSError:
        raise _changed(path) from None


def _changed(path: str) -> CollectError:
    return CollectError(f"{path!r} changed while it was read, or cannot be read")


def _too_large(limit: int) -> CollectError:
    return CollectError(f"the files to keep are larger than {limit} bytes together")


def _opened(root: OpenFolder, files: list[str]) -> Iterator[tuple[str, object]]:
    """Open each file, from the root and by one name at a time. The list must be sorted."""
    way: list[tuple[str, OpenFolder]] = []  # the folders that lead to the last one
    for path in files:
        *parents, name = path.split("/")
        same = 0
        while same < min(len(way), len(parents)) and way[same][0] == parents[same]:
            same += 1
        del way[same:]
        for parent in parents[same:]:
            way.append((parent, _enter(way[-1][1] if way else root, parent, path)))
        try:
            file = (way[-1][1] if way else root).open_file(name)
        except OSError:
            raise _changed(path) from None
        yield path, file


def _pack(
    archive: zipfile.ZipFile, path: str, file, left: int, limit: int, stop: Callable[[], bool]
) -> int:
    """Add an open file to the zip if it is within what is left of the limit. Its size."""
    before = os.fstat(file.fileno())
    if before.st_size > left:
        raise _too_large(limit)
    info = zipfile.ZipInfo(path, date_time=(1980, 1, 1, 0, 0, 0))
    info.create_system = 3  # Unix, so that the mode is kept
    mode = 0o755 if before.st_mode & 0o100 else 0o644
    info.external_attr = (stat.S_IFREG | mode) << 16
    info.compress_type = zipfile.ZIP_DEFLATED
    info.file_size = before.st_size  # which tells zipfile whether it needs zip64
    size = 0
    with archive.open(info, "w") as packed:
        while True:
            if stop():
                raise CollectError(STOPPED)
            try:
                data = file.read(min(CHUNK, before.st_size - size + 1))
            except OSError:
                raise _changed(path) from None
            if not data:
                break
            size += len(data)
            if size > before.st_size:
                raise _changed(path)
            packed.write(data)
    after = os.fstat(file.fileno())
    if size != before.st_size or after.st_mtime_ns != before.st_mtime_ns:
        raise _changed(path)
    return size


class _Hashing:
    """What zipfile writes to. It cannot go back in it, so each byte is final and is hashed as it
    is sent, and nothing has to be read again from a slow share."""

    def __init__(self, file):
        self._file = file
        self.hash = hashlib.sha256()
        self.size = 0

    def write(self, data: bytes) -> int:
        self._file.write(data)
        self.hash.update(data)
        self.size += len(data)
        return len(data)

    def flush(self) -> None:
        self._file.flush()


def _private(path: str, flags: int) -> int:
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)


# The folder


def is_mounted(folder: Path) -> bool:
    return os.path.ismount(folder)


def check_folder(folder: Path) -> None:
    """Refuse to start with a folder that cannot be used. Without its mount, the zips would fill
    Docker's own storage, and be gone with the container."""
    if not folder.is_dir():
        raise ConfigError(f"artifacts_dir: the folder {folder} does not exist: is it mounted?")
    if not is_mounted(folder):
        raise ConfigError(f"artifacts_dir: {folder} is not a mount: give the container one there")
    test = folder / f".localmason-{secrets.token_hex(8)}.part"
    try:
        os.close(_private(str(test), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        test.unlink()
    except OSError as error:
        raise ConfigError(f"artifacts_dir: cannot write to {folder}: {error.strerror}") from error


def new_name(instance: str, project: str, build_id: int) -> str:
    """The random part keeps a second server, or one with a restored older database, from taking
    the files of one build for those of another."""
    return f"{instance or 'localmason'}-{project}-{build_id}-{secrets.token_hex(8)}.zip"


def part_of(path: Path) -> Path:
    """Where a zip is until it is whole."""
    return path.with_name(f".{path.name}.part")


def owner_for(user: int, group: int) -> tuple[int, int]:
    """Who gets the zips in a folder of this owner, who can then open them on a share. If that is
    nobody in particular, everybody could, so they belong to root."""
    return (0, 0) if user in NOBODY else (user, group)


def give_to_owner(path: Path) -> None:
    """Let only the owner of the folder read a file in it. Raises OSError if a share refuses."""
    if os.name == "nt":
        return
    folder = path.parent.stat()
    file = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        try:
            os.fchmod(file, 0o600)
        finally:
            os.fchown(file, *owner_for(folder.st_uid, folder.st_gid))
    finally:
        os.close(file)


def publish(part: Path, path: Path) -> None:
    """Give a whole zip its name, which also lasts if the machine loses power."""
    os.replace(part, path)
    if os.name != "nt":
        with suppress(OSError):  # not every share can do this
            folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(folder)
            finally:
                os.close(folder)


def discard(path: Path) -> None:
    """Delete a zip, whole or not, if it is there. Raises OSError if that fails."""
    for file in (part_of(path), path):
        file.unlink(missing_ok=True)

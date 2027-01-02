"""The packages and lists of versions that the package proxy keeps on its disk.

A package file is stored under its own digest and only once it has been checked against it. So no
request, whatever it asks for, can put another file in the place of one. All methods block.

What is stored and what is arriving never take more than the limit together. Each part of a file
needs room before it is written, and what finds none is not stored.
"""

import errno
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Self

DIGITS = {"sha256": 64, "sha512": 128}  # of a digest in hexadecimal
PART = 256 * 1024  # bytes of a file that are read at once
HEAD = 1024  # bytes of the line before a list, which is filled up with spaces
MINUTE = 60  # seconds: what was last used in the same one counts as equally old
LEFT = 0.9  # of the limit, after there was no more room
ARRIVING = 5 * 10**9  # bytes that may arrive at once, or a tenth of the limit if that is more

logger = logging.getLogger(__name__)


def parts_of(file: BinaryIO) -> Iterator[bytes]:
    while part := file.read(PART):
        yield part


@dataclass(frozen=True)
class StoredList:
    """A list as it was when it was opened, also if a newer one takes its place meanwhile."""

    file: BinaryIO  # at the start of the list
    size: int
    kind: str  # its Content-Type
    etag: str | None
    fetched_at: float
    is_stored: bool = True  # and not only in the memory

    @property
    def body(self) -> bytes:
        """All of it at once, which can be a lot of memory. It can be read only once."""
        return self.file.read()

    def parts(self) -> Iterator[bytes]:
        return parts_of(self.file)

    def close(self) -> None:
        self.file.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_) -> None:
        self.close()


class NoRoom(OSError):
    """As if the disk were full."""

    def __init__(self):
        super().__init__(errno.ENOSPC, "there is no room in the store")


class Spool:
    """A file without a name for what is too large for the memory. It goes when closed."""

    def __init__(self, store: "PackageStore"):
        self._store = store
        self.size = 0
        self.file: BinaryIO = tempfile.TemporaryFile(dir=store.incoming)

    def write(self, data: bytes) -> None:
        if not self._store.reserve(len(data), self._store.guess(self.size + len(data))):
            raise NoRoom
        self.size += len(data)
        self.file.write(data)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_) -> None:
        try:
            with suppress(OSError):  # what was not written yet may not fit on the disk
                self.file.close()
        finally:
            self._store.release(self.size)


class Incoming:
    """A file on its way into the store.

    If it cannot be kept, as when the disk is full, it is still checked: the build that waits for
    it gets it all the same.
    """

    def __init__(self, store: "PackageStore", algorithm: str, digest: str, size: int = 0):
        """Size is what the whole file is said to take, if that is known. Nothing is on the disk
        before the first write()."""
        self._store = store
        self._hash = hashlib.new(algorithm)
        self._digest = digest
        self._target = store.path(algorithm, digest)
        self._said = size
        self._reserved = 0
        self._is_kept = True
        self._file: BinaryIO | None = None
        self._temporary: Path | None = None
        # A request that is cancelled discards the file while a thread may still write to it.
        self._lock = threading.Lock()

    def write(self, data: bytes) -> None:
        with self._lock:
            self._hash.update(data)
            if not self._is_kept:
                return
            whole = self._reserved + len(data)
            whole = max(self._said, whole) if self._said else self._store.guess(whole)
            if not self._store.reserve(len(data), whole):
                return self._give_up("there is no room in the store")
            self._reserved += len(data)
            self._store.count(len(data))
            try:
                if self._file is None:
                    descriptor, name = tempfile.mkstemp(dir=self._store.incoming)
                    self._temporary = Path(name)
                    self._file = os.fdopen(descriptor, "wb")
                self._file.write(data)
            except (OSError, ValueError) as error:
                self._give_up(error)

    def finish(self) -> bool:
        """Store the file if it is the right one, and say whether it is."""
        with self._lock:
            fits = self._hash.hexdigest() == self._digest
            if fits and self._file is not None:
                try:
                    _save(self._file)
                    self._store.take_in(self._temporary, self._target, self._reserved)
                    self._temporary = None
                    self._reserved = 0
                except OSError as error:
                    self._give_up(error)
            self._drop()
            return fits

    def discard(self) -> None:
        """Forget what came, if it is not stored yet."""
        with self._lock:
            self._drop()

    def _give_up(self, why: object) -> None:
        logger.warning("could not store a package, which is only passed on: %s", why)
        self._drop()

    def _drop(self) -> None:
        self._is_kept = False
        file, self._file = self._file, None
        temporary, self._temporary = self._temporary, None
        if file is not None:
            with suppress(OSError):  # what was not written yet may not fit on the disk
                file.close()
        if temporary is not None:
            with suppress(OSError):  # the next start deletes it
                temporary.unlink(missing_ok=True)
        reserved, self._reserved = self._reserved, 0
        self._store.release(reserved)


def _save(file: BinaryIO) -> None:
    """Close a file once it is on the disk. After a power cut its name could else stand for
    something broken, which nothing would ever replace."""
    file.flush()
    os.fsync(file.fileno())
    file.close()


class PackageStore:
    """When a file was last used, and when a list was last asked for, is its time of change."""

    def __init__(self, folder: Path, limit: int):
        """The limit is in bytes, for files and lists together."""
        self.folder = folder
        self.limit = limit
        self.received = 0  # bytes of packages since the last trim()
        self.incoming = folder / "incoming"
        self._files = folder / "files"
        self._lists = folder / "lists"
        self._arriving_limit = min(max(limit // 10, ARRIVING), limit // 2)
        self._counting = threading.Lock()  # for all numbers here
        self._arriving = 0
        self._refused = 0  # bytes of the largest that found no room, so that old files should go
        for path in (self.incoming, self._files, self._lists):
            path.mkdir(parents=True, exist_ok=True)
        for path in self.incoming.iterdir():  # from a process that did not end well
            path.unlink(missing_ok=True)
        # Bytes of all that is stored. None as long as nobody has looked, which takes a while in a
        # large store: until the first trim() nothing more is stored then.
        self._stored = None if any(self._entries()) else 0
        self._added = 0  # to them since the last look began

    def count(self, size: int) -> None:
        with self._counting:
            self.received += size

    def needs_trim(self, received: int) -> bool:
        """Whether there was no room for something, or so many bytes came since the last time."""
        return self._refused > 0 or self.received >= received

    # Room

    def reserve(self, size: int, whole: int = 0) -> bool:
        """Take room for what is arriving, if there is any. It is part of something that takes as
        much as whole, for which the next trim() makes room."""
        whole = max(whole, size)
        with self._counting:
            if self._stored is None or whole > self._arriving_limit:
                return False
            if self._arriving + size > self._arriving_limit:
                return False
            if self._stored + self._arriving + size > self.limit:
                # Otherwise it is only what else arrives that is in the way.
                if self._stored > self._goal(whole):
                    self._refused = max(self._refused, whole)
                return False
            self._arriving += size
            return True

    def guess(self, size: int) -> int:
        """How much something may take of which so much has come, if nobody says. Twice that, so
        that after a few times there is room for all of it."""
        return max(size, min(2 * size, self._arriving_limit))

    def _goal(self, refused: int) -> int:
        """How much may stay stored, so that what was refused finds room."""
        return min(int(self.limit * LEFT), self.limit - refused)

    def release(self, size: int) -> None:
        with self._counting:
            self._arriving -= size

    def take_in(self, temporary: Path, target: Path, size: int) -> None:
        """Give what has arrived its place, and count it as stored from now on."""
        target.parent.mkdir(parents=True, exist_ok=True)
        with self._counting:  # so that of two that are the same only one counts
            try:
                old = target.stat().st_size
            except FileNotFoundError:
                old = 0
            os.replace(temporary, target)
            self._arriving -= size
            self._add(size - old)

    def _add(self, size: int) -> None:
        self._added += size
        if self._stored is not None:
            self._stored += size

    # Files

    def path(self, algorithm: str, digest: str) -> Path:
        digits = DIGITS.get(algorithm)
        if digits is None or not re.fullmatch(rf"[0-9a-f]{{{digits}}}", digest):
            raise ValueError("this is no digest of a package")
        return self._files / algorithm / digest[:2] / digest

    def find(self, algorithm: str, digest: str) -> Path | None:
        """Where a file is, which counts as using it."""
        path = self.path(algorithm, digest)
        try:
            os.utime(path)
        except FileNotFoundError:
            return None
        return path

    def receive(self, algorithm: str, digest: str, size: int = 0) -> Incoming:
        return Incoming(self, algorithm, digest, size)

    def spool(self) -> Spool:
        return Spool(self)

    # Lists

    def _list(self, registry: str, name: str) -> Path:
        # Hashed, as not every system tells A from a, or takes every name.
        return self._lists / registry / hashlib.sha256(name.encode()).hexdigest()

    def list(self, registry: str, name: str) -> StoredList | None:
        """The caller closes it."""
        try:
            file = self._list(registry, name).open("rb")
        except FileNotFoundError:
            return None
        try:
            head = json.loads(file.readline(HEAD))
            info = os.fstat(file.fileno())
            if head["size"] != info.st_size - file.tell():
                raise ValueError("it is not whole")
            return StoredList(file, head["size"], head["kind"], head["etag"], info.st_mtime)
        except (ValueError, KeyError, TypeError) as error:
            file.close()
            logger.warning("a stored list is damaged and fetched again: %s", error)
            return None
        except BaseException:
            file.close()
            raise

    def keep_list(
        self, registry: str, name: str, parts: Iterable[bytes], kind: str, etag: str | None
    ) -> None:
        """Store a list in the place of an older one, once all its parts have come.

        It raises NoRoom, or another OSError, if it cannot be stored.
        """
        descriptor, path = tempfile.mkstemp(dir=self.incoming)
        temporary = Path(path)
        reserved = 0
        try:
            with os.fdopen(descriptor, "wb") as file:

                def write(data: bytes) -> None:
                    nonlocal reserved
                    if not self.reserve(len(data), self.guess(reserved + len(data))):
                        raise NoRoom
                    reserved += len(data)
                    file.write(data)

                write(bytes(HEAD))  # room for what is known only at the end
                for part in parts:
                    write(part)
                head = json.dumps({"size": reserved - HEAD, "kind": kind, "etag": etag}).encode()
                file.seek(0)
                file.write(head.ljust(HEAD - 1) + b"\n")
                _save(file)
            self.take_in(temporary, self._list(registry, name), reserved)
            reserved = 0
        finally:
            self.release(reserved)
            with suppress(OSError):  # it is gone if all went well
                temporary.unlink()

    def confirm_list(self, registry: str, name: str) -> None:
        """Count a list as fetched now, as the registry says that it has not changed."""
        with suppress(FileNotFoundError):
            os.utime(self._list(registry, name))

    # The limit

    def trim(self) -> None:
        """If there was no room for something, delete what was used longest ago."""
        with self._counting:
            self.received = 0
            self._added = 0
            refused, self._refused = self._refused, 0
        # Only sums are kept and not each file, as there can be a million.
        ages: Counter[int] = Counter()
        for _, minute, size in self._entries():
            ages[minute] += size
        total = ages.total()
        with self._counting:
            # What came while this looked may be counted twice. The next look corrects that.
            self._stored = total + self._added
        too_much = total - self._goal(refused)
        if too_much <= 0 or total <= self.limit and not refused:
            return
        last = 0  # the last minute of which something goes
        found = 0
        for last in sorted(ages):
            found += ages[last]
            if found >= too_much:
                break
        deleted = 0
        # First all that is older, and of the last minute only as much as needed.
        for is_last in (False, True):
            for path, minute, size in self._entries():
                if deleted >= too_much:
                    break
                if minute < last or is_last and minute == last:
                    try:
                        os.unlink(path)
                        deleted += size
                        with self._counting:
                            self._add(-size)
                    except OSError as error:
                        logger.warning("could not delete a stored package: %s", error)
        logger.info("deleted %d MB of packages that were not used for longest", deleted // 10**6)

    def _entries(self) -> Iterator[tuple[str, int, int]]:
        """Path, minute of the last use and size of all that is stored."""
        for top in (self._files, self._lists):
            for folder, _, names in os.walk(top):  # which does not enter links
                for name in names:
                    path = os.path.join(folder, name)
                    with suppress(FileNotFoundError):
                        info = os.lstat(path)
                        yield path, int(info.st_mtime // MINUTE), info.st_size

"""Read a tree and its files from what Git writes.

The server and the client both use this, so it must not depend on anything in the server extra.
"""

from collections.abc import Iterator
from pathlib import Path
from typing import IO

from localmason import source
from localmason.source import Entry, SourceError

SUBMODULE = "160000"


def read_listing(stdout: IO[bytes]) -> list[tuple[str, str, str]]:
    """(path, mode, object ID) of every file in the output of `git ls-tree -rz`.

    Submodules are refused.
    """
    files = []
    # Counted as it arrives: a small repository can list an enormous number of files.
    rest = b""
    while chunk := stdout.read(65536):
        *records, rest = (rest + chunk).split(b"\0")
        for record in records:
            about, name = record.split(b"\t", 1)
            mode, _, object_id = about.decode().split()
            try:
                path = name.decode()
            except UnicodeDecodeError:
                raise SourceError(f"{name!r}: the name is not valid UTF-8") from None
            if mode == SUBMODULE:
                raise SourceError(f"{path!r} is a submodule, which is not supported")
            files.append((path, mode, object_id))
        if len(files) > source.MAX_ENTRIES:
            raise SourceError(f"there are more than {source.MAX_ENTRIES} files")
    return files


def write_requests(files: list[tuple[str, str, str]], path: Path) -> None:
    """The input of `git cat-file --batch` for these files.

    Git reads its requests from a file, so neither side can block the other by waiting.
    """
    path.write_text("".join(f"{object_id}\n" for _, _, object_id in files), "ascii")


def read_blobs(
    stdout: IO[bytes], files: list[tuple[str, str, str]], max_file: int, max_unpacked: int
) -> Iterator[Entry]:
    """The entries of these files, from the output of `git cat-file --batch`."""
    total = 0
    for path, mode, _ in files:
        header = stdout.readline().split()
        if len(header) != 3 or header[1] != b"blob":
            raise SourceError(f"Git could not read {path!r}")
        size = int(header[2])
        if size > max_file:
            raise SourceError(f"{path!r} is larger than {max_file} bytes")
        total += size
        if total > max_unpacked:
            raise SourceError(f"the files unpack to more than {max_unpacked} bytes")
        data = stdout.read(size)
        if len(data) != size or stdout.read(1) != b"\n":
            raise SourceError(f"Git could not read {path!r}")
        yield Entry(path, mode, data)
        del data  # not to hold one file while reading the next

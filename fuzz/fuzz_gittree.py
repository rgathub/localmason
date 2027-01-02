"""What Git writes of a repository, whose names and contents anybody may have chosen.

Random bytes are seldom in Git's form. So each input is read as it is, and also as a list of files,
from which the output of Git is made, with what can be wrong with it and what must come of that.
"""

from io import BytesIO
from unittest import mock

import common

from localmason import gittree, source
from localmason.source import Entry, SourceError

OID = "a" * 40
MODES = ("100644", "100755", "120000", "160000")  # the last one is a submodule
# Small, so that an input of a few bytes can go over each.
MAX_FILES, MAX_FILE, MAX_UNPACKED = 5, 8, 20


def _file(mode: int, fault: int, name: bytes) -> bytes:
    """As _from_git() takes one. Neither byte is a NUL, which separates the files."""
    return bytes((len(MODES) + mode, 8 + fault)) + name


SEEDS = [
    b"100644 blob " + OID.encode() + b"\ta.txt\0" + b"160000 commit " + OID.encode() + b"\tsub\0",
    OID.encode() + b" blob 2\na\n\n" + OID.encode() + b" missing\n",
    b"\0".join([_file(0, 0, b"a.txt"), _file(1, 0, b"run"), _file(2, 0, b"../a")]),
    b"\0".join([_file(0, 0, b"a"), _file(3, 0, b"sub")]),
    b"\0".join([_file(0, 0, b"with\ttab"), _file(0, 0, b"new\nline\n"), _file(0, 0, b"\xff")]),
    b"\0".join(_file(0, 0, b"%d" % number) for number in range(6)),  # more files than may be
    b"\0".join(_file(0, 0, b"1234567") for _ in range(3)),  # more bytes than may be
    *(b"\0".join([_file(0, 0, b"ok"), _file(0, fault, b"name\n")]) for fault in range(1, 8)),
]


def _from_git(data: bytes) -> None:
    """Each part between NULs is a file: its mode, what is wrong with its content, and its name,
    which is its content as well."""
    parts = [part for part in data.split(b"\0") if len(part) > 2][:7]
    listing = blobs = b""
    files, expected = [], []
    unlisted = False  # whether the listing is to be refused
    total, refused = 0, False  # and the contents, from some file on
    for part in parts:
        mode, fault, name = MODES[part[0] % len(MODES)], part[1] % 8, part[2:]
        listing += b"%s blob %s\t%s\0" % (mode.encode(), OID.encode(), name)
        try:
            path = name.decode()
        except UnicodeDecodeError:
            unlisted, path = True, "?"
        unlisted = unlisted or mode == "160000"
        files.append((path, mode, OID))

        header = b"%s blob %d\n" % (OID.encode(), len(name))
        blob = header + name + b"\n"
        if fault == 1:  # not a blob
            blob = b"%s tree %d\n%s\n" % (OID.encode(), len(name), name)
        elif fault == 2:
            blob = b"%s missing\n" % OID.encode()
        elif fault == 3:  # the size is more than there can be
            blob = b"%s blob %d\n%s\n" % (OID.encode(), 10**12, name)
        elif fault == 4:  # or less than there is, where no new line follows
            content = name if name[-1:] != b"\n" else name + b"x"
            blob = b"%s blob %d\n%s\n" % (OID.encode(), len(content) - 1, content)
        elif fault == 5:  # or one more, and the output ends there
            blob = b"%s blob %d\n%s\n" % (OID.encode(), len(name) + 1, name)
        elif fault == 6:  # Git is killed within the header
            blob = header[: 1 + part[0] % (len(header) - 1)]
        elif fault == 7:  # or within the content
            blob = header + name[: part[0] % len(name)]
        if not refused:
            blobs += blob
            total += len(name)
            refused = bool(fault) or len(name) > MAX_FILE or total > MAX_UNPACKED
            if not refused:
                expected.append(Entry(path, mode, name))

    unlisted = unlisted or len(parts) > MAX_FILES
    with mock.patch.object(source, "MAX_ENTRIES", MAX_FILES):
        try:
            # What follows the last NUL is cut off, and passed over.
            listed = gittree.read_listing(BytesIO(listing + b"100644 blob"))
        except SourceError:
            assert unlisted, "the listing was refused"
        else:
            assert not unlisted and listed == files, listed

    found, failed = [], False
    try:
        for entry in gittree.read_blobs(BytesIO(blobs), files, MAX_FILE, MAX_UNPACKED):
            found.append(entry)
    except SourceError:
        failed = True
    assert (found, failed) == (expected, refused), (found, failed)


def one_input(data: bytes) -> None:
    # Output that is cut off or not in Git's form ends in ValueError, which SourceError is one of.
    try:
        gittree.read_listing(BytesIO(data))
    except ValueError:
        pass
    try:
        for _ in gittree.read_blobs(BytesIO(data), [("a", "100644", OID)] * 3, 2**20, 2**20):
            pass
    except ValueError:
        pass
    _from_git(data)


if __name__ == "__main__":
    common.run(one_input, SEEDS)

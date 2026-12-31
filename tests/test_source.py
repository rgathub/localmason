import os
import stat
import struct
import subprocess
import tracemalloc
import warnings
import weakref
import zipfile

import pytest

from localmason import source
from localmason.source import Entry, SourceError, read_zip, tree_id, unpack, write_zip

FILE, EXECUTABLE, LINK = "100644", "100755", "120000"
UNIX_FILE = 0o100644
UNIX_LINK = 0o120000

# Sorting matters here: "a-b" < "a.txt" < folder "a" (as "a/") < "a0".
SAMPLE = [
    Entry("a.txt", FILE, b"one\r\ntwo\n"),
    Entry("a/b", FILE, b"inside a\n"),
    Entry("a-b", FILE, b""),
    Entry("a0", FILE, bytes(range(256))),
    Entry("bin/run.sh", EXECUTABLE, b"#!/bin/sh\n"),
    Entry("deep/er/est/file", FILE, b"deep\n"),
    Entry("deep/link", LINK, b"../a.txt"),
    Entry("n\u00e4me \u65e5.txt", FILE, "gr\u00fc\u00dfe\n".encode()),
]


def make_zip(path, *members, compression=zipfile.ZIP_DEFLATED):
    """Write a zip as a hostile client could: (name, data) or (name, data, unix mode)."""
    with zipfile.ZipFile(path, "w") as archive, warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)  # zipfile warns about duplicate names
        for name, data, *rest in members:
            info = zipfile.ZipInfo()
            info.filename = name  # the constructor would tidy the name up
            info.create_system = 3
            info.external_attr = (rest[0] if rest else UNIX_FILE) << 16
            info.compress_type = compression
            archive.writestr(info, data)
    return path


def patch_headers(path, central_offset, local_offset, value):
    """Overwrite a field in the only entry's central and local headers."""
    data = bytearray(path.read_bytes())
    for signature, offset in ((b"PK\x01\x02", central_offset), (b"PK\x03\x04", local_offset)):
        start = data.index(signature) + offset
        data[start : start + len(value)] = value
    path.write_bytes(data)


def first_entry(path, **limits):
    return next(iter(read_zip(path, **limits)))


@pytest.fixture
def fake_symlink(monkeypatch):
    """Record links instead of creating them, which Windows may not allow."""
    made = []

    def symlink(target, path):
        made.append((path.name, os.fsencode(target)))
        path.write_bytes(b"stands for a link")

    monkeypatch.setattr(source.os, "symlink", symlink)
    return made


@pytest.fixture
def real_symlinks(tmp_path):
    try:
        os.symlink("nowhere", tmp_path / "probe")
    except OSError as error:
        pytest.skip(f"this account may not create symbolic links: {error}")


def git(repo, *args, stdin=None):
    # Without the GIT_* of a calling git, such as a hook, which would point somewhere else.
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    done = subprocess.run(
        ["git", "-C", str(repo), *args], input=stdin, env=env, capture_output=True, check=True
    )
    return done.stdout.decode().strip()


def test_tree_id_matches_git(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "--quiet")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    for entry in SAMPLE:
        blob = git(repo, "hash-object", "-w", "--stdin", stdin=entry.data)
        git(repo, "update-index", "--add", "--cacheinfo", f"{entry.mode},{blob},{entry.path}")
    assert tree_id(SAMPLE) == git(repo, "write-tree")
    assert tree_id(reversed(SAMPLE)) == git(repo, "write-tree")


def test_tree_id_of_nothing_is_gits_empty_tree():
    assert tree_id([]) == "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


@pytest.mark.parametrize("paths", [("x", "x"), ("x", "x/y"), ("x/y", "x")])
def test_tree_id_refuses_clashing_paths(paths):
    with pytest.raises(SourceError, match="x"):
        tree_id(Entry(path, FILE, b"") for path in paths)


def test_round_trip_keeps_order_modes_and_bytes(tmp_path):
    write_zip(iter(SAMPLE), tmp_path / "s.zip")
    assert list(read_zip(tmp_path / "s.zip")) == SAMPLE


def test_written_zip_is_reproducible_and_compressed(tmp_path):
    entries = [*SAMPLE, Entry("big", FILE, b"a" * 100_000)]
    write_zip(iter(entries), tmp_path / "1.zip")
    write_zip(iter(entries), tmp_path / "2.zip")
    assert (tmp_path / "1.zip").read_bytes() == (tmp_path / "2.zip").read_bytes()
    assert (tmp_path / "1.zip").stat().st_size < 5_000
    with zipfile.ZipFile(tmp_path / "1.zip") as archive:
        for info in archive.infolist():
            assert (info.date_time, info.create_system) == ((1980, 1, 1, 0, 0, 0), 3)


BAD_NAMES = [
    "../x",
    "/x",
    "C:/x",
    "c:x",
    "a\\..\\x",
    "a/../x",
    "a/./x",
    "a//x",
    ".",
    "",
    "a\0b",
    ".git/config",
    "a/.GIT/x",
    "a/.Git",
    "a" * 5000,
]


@pytest.mark.parametrize("name", BAD_NAMES)
def test_read_zip_refuses_bad_names_before_yielding_anything(tmp_path, name):
    path = make_zip(tmp_path / "s.zip", ("good", b"1"), (name, b"2"))
    with pytest.raises(SourceError):
        first_entry(path)


@pytest.mark.parametrize("name", BAD_NAMES)
def test_unpack_refuses_bad_names(tmp_path, name):
    with pytest.raises(SourceError):
        unpack([Entry(name, FILE, b"x")], tmp_path / "out")
    assert list(tmp_path.rglob("*")) == [tmp_path / "out"]


def test_names_differing_in_case_are_allowed(tmp_path):
    path = make_zip(tmp_path / "s.zip", ("Read", b"1"), ("read", b"2"), (".github/x", b"3"))
    assert [entry.path for entry in read_zip(path)] == ["Read", "read", ".github/x"]


@pytest.mark.parametrize("names", [("x", "x"), ("x", "x/y"), ("x/y", "x")])
def test_read_zip_refuses_clashing_names(tmp_path, names):
    path = make_zip(tmp_path / "s.zip", ("good", b"1"), *((name, b"") for name in names))
    with pytest.raises(SourceError, match="x"):
        first_entry(path)


def test_folder_entries_are_ignored(tmp_path):
    path = make_zip(tmp_path / "s.zip", ("d/", b"", 0o40755), ("d/x", b"1"))
    assert list(read_zip(path)) == [Entry("d/x", FILE, b"1")]


@pytest.mark.parametrize("mode", [0, 0o100600, 0o100664, 0o120777, 0o040000, 0o010644, 0o104755])
def test_read_zip_refuses_other_modes(tmp_path, mode):
    path = make_zip(tmp_path / "s.zip", ("good", b"1"), ("x", b"2", mode))
    with pytest.raises(SourceError, match="x.*mode"):
        first_entry(path)


def test_unpack_refuses_other_modes(tmp_path):
    with pytest.raises(SourceError, match="x.*mode"):
        unpack([Entry("x", "100664", b"")], tmp_path / "out")


BAD_TARGETS = [
    ("l", b"/etc/passwd"),
    ("l", b"../x"),
    ("d/l", b"../../x"),
    ("l", b"C:/x"),
    ("l", b"..\\x"),
    ("l", b"a\0b"),
    ("l", b""),
    ("l", b"a" * 4097),
    # "d/up" may itself be a link to the root, and then this leads outside.
    ("l", b"d/up/.."),
    ("d/l", b"../d/../x"),
]


@pytest.mark.parametrize("name, target", BAD_TARGETS)
def test_read_zip_refuses_bad_link_targets_before_yielding_anything(tmp_path, name, target):
    path = make_zip(tmp_path / "s.zip", ("good", b"1"), (name, target, UNIX_LINK))
    with pytest.raises(SourceError, match="l"):
        first_entry(path)


@pytest.mark.parametrize("name, target", BAD_TARGETS)
def test_unpack_refuses_bad_link_targets(tmp_path, fake_symlink, name, target):
    with pytest.raises(SourceError):
        unpack([Entry(name, LINK, target)], tmp_path / "out")
    assert fake_symlink == []


@pytest.mark.parametrize(
    "name, target",
    [("l", b"."), ("d/l", b".."), ("d/e/l", b"../../x/y"), ("d/l", b"./f"), ("l", b"a" * 4096)],
)
def test_links_inside_the_root_are_accepted(tmp_path, fake_symlink, name, target):
    path = make_zip(tmp_path / "s.zip", (name, target, UNIX_LINK))
    assert list(read_zip(path)) == [Entry(name, LINK, target)]
    unpack(read_zip(path), tmp_path / "out")
    assert fake_symlink == [("l", target)]


@pytest.mark.parametrize("order", [1, -1], ids=["link first", "child first"])
def test_entry_below_a_link_is_refused(tmp_path, fake_symlink, order):
    members = [("d", b"e", UNIX_LINK), ("d/x", b"1", UNIX_FILE)][::order]
    path = make_zip(tmp_path / "s.zip", ("good", b"1"), *members)
    with pytest.raises(SourceError, match="link"):
        first_entry(path)
    entries = [Entry(name, f"{mode:o}", data) for name, data, mode in members]
    with pytest.raises(SourceError, match="link"):
        unpack(entries, tmp_path / "out")
    # Only the first of the two was written.
    assert len(list((tmp_path / "out").rglob("*"))) == (1 if order == 1 else 2)


def test_file_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(source, "MAX_FILE", 100)
    path = make_zip(tmp_path / "s.zip", ("fits", b"a" * 100), ("big", b"a" * 101))
    with pytest.raises(SourceError, match="big.*larger"):
        list(read_zip(path))
    with pytest.raises(SourceError, match="big.*larger"):
        unpack([Entry("big", FILE, b"a" * 101)], tmp_path / "out")


def test_unpacked_limit(tmp_path):
    members = [("one", b"a" * 60), ("two", b"a" * 30), ("l", b"a" * 10, UNIX_LINK)]
    path = make_zip(tmp_path / "s.zip", *members)
    assert len(list(read_zip(path, max_unpacked=100))) == 3
    with pytest.raises(SourceError, match="unpack"):
        list(read_zip(path, max_unpacked=99))


UNCOMPRESSED_SIZE = (24, 22)  # offsets in the central and local headers


def test_understated_size_still_stops_at_the_limit(tmp_path):
    path = make_zip(tmp_path / "s.zip", ("x", b"a" * 1_000_000))
    patch_headers(path, *UNCOMPRESSED_SIZE, (10).to_bytes(4, "little"))
    with pytest.raises(SourceError, match="unpack"):
        first_entry(path, max_unpacked=1000)
    # And the header's size does not cut the content short.
    assert first_entry(path).data == b"a" * 1_000_000


def test_overstated_size_is_not_believed(tmp_path):
    path = make_zip(tmp_path / "s.zip", ("x", b"small"))
    patch_headers(path, *UNCOMPRESSED_SIZE, (10**9).to_bytes(4, "little"))
    assert first_entry(path, max_unpacked=100).data == b"small"


def test_encrypted_entry_is_refused(tmp_path):
    path = make_zip(tmp_path / "s.zip", ("x", b"secret"))
    patch_headers(path, 8, 6, b"\x01\x00")
    with pytest.raises(SourceError, match="x.*encrypted"):
        first_entry(path)


@pytest.mark.parametrize("compression", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
def test_unbounded_compression_methods_are_refused(tmp_path, compression):
    # zipfile would expand a block of these in memory before anyone could count it.
    path = make_zip(tmp_path / "s.zip", ("x", b"data"), compression=compression)
    with pytest.raises(SourceError, match="x.*compression"):
        first_entry(path)


def test_name_that_is_not_utf8_is_refused(tmp_path):
    path = make_zip(tmp_path / "s.zip", ("\u00e9", b"1"))
    path.write_bytes(path.read_bytes().replace("\u00e9".encode(), b"\xff\xfe"))
    with pytest.raises(SourceError):
        first_entry(path)


@pytest.mark.parametrize("compression", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
def test_damaged_zips_only_raise_source_error(tmp_path, compression):
    members = [("a", b"hello " * 20), ("d/l", b"../a", UNIX_LINK)]
    good = make_zip(tmp_path / "good.zip", *members, compression=compression).read_bytes()
    path = tmp_path / "bad.zip"
    damaged = [good[:length] for length in range(len(good))]
    for position in range(len(good)):
        for mask in (0x01, 0x80, 0xFF):
            flipped = bytearray(good)
            flipped[position] ^= mask
            damaged.append(bytes(flipped))
    refused = []
    for data in damaged:
        path.write_bytes(data)
        try:
            list(read_zip(path))
        except SourceError:
            refused.append(True)
        else:
            refused.append(False)
    assert all(refused[: len(good)])  # every truncation
    assert sum(refused) > len(good)  # and some of the flipped bytes


LFS = b"version https://git-lfs.github.com/spec/v1\noid sha256:00\nsize 12345\n"


def test_lfs_pointer_is_refused(tmp_path):
    path = make_zip(tmp_path / "s.zip", ("art/big.png", LFS))
    with pytest.raises(SourceError, match="art/big.png.*LFS"):
        list(read_zip(path))
    with pytest.raises(SourceError, match="art/big.png.*LFS"):
        unpack([Entry("art/big.png", FILE, LFS)], tmp_path / "out")


def test_a_kilobyte_is_too_large_for_an_lfs_pointer(tmp_path):
    under = Entry("x", FILE, LFS.ljust(1023, b"x"))
    with pytest.raises(SourceError, match="LFS"):
        unpack([under], tmp_path / "under")
    unpack([Entry("x", FILE, LFS.ljust(1024, b"x"))], tmp_path / "at")


def test_unpack_writes_files_and_returns_the_tree_id(tmp_path, fake_symlink):
    target = tmp_path / "new" / "src"
    assert unpack(iter(SAMPLE), target) == tree_id(SAMPLE)
    for entry in SAMPLE:
        if entry.mode != LINK:
            assert (target / entry.path).read_bytes() == entry.data
    assert fake_symlink == [("link", b"../a.txt")]


@pytest.mark.skipif(os.name == "nt", reason="Windows has no executable bit")
def test_unpack_sets_the_executable_bit(tmp_path):
    unpack([Entry("run", EXECUTABLE, b""), Entry("plain", FILE, b"")], tmp_path)
    assert stat.S_IMODE((tmp_path / "run").stat().st_mode) == 0o755
    assert stat.S_IMODE((tmp_path / "plain").stat().st_mode) == 0o644


def test_unpack_creates_real_links(tmp_path, real_symlinks):
    target = tmp_path / "out"
    unpack([Entry("f", FILE, b"content"), Entry("l", LINK, b"f")], target)
    assert os.readlink(target / "l") == "f"
    assert (target / "l").read_bytes() == b"content"


def test_unpack_accepts_an_empty_folder(tmp_path):
    unpack([Entry("x", FILE, b"1")], tmp_path)
    assert (tmp_path / "x").read_bytes() == b"1"


def test_unpack_refuses_a_folder_with_content(tmp_path):
    (tmp_path / "x").write_bytes(b"old")
    with pytest.raises(SourceError, match="empty"):
        unpack([Entry("x", FILE, b"new")], tmp_path)
    assert (tmp_path / "x").read_bytes() == b"old"


def test_unpack_refuses_a_file_as_target(tmp_path):
    (tmp_path / "x").write_bytes(b"old")
    with pytest.raises(SourceError):
        unpack([], tmp_path / "x")


def test_unpack_reports_a_write_failure_as_source_error(tmp_path):
    # Longer than any file system allows for one name.
    with pytest.raises(SourceError, match="cannot write"):
        unpack([Entry("n" * 300, FILE, b"")], tmp_path / "out")


def test_unpack_takes_one_entry_at_a_time(tmp_path):
    def entries():
        yield Entry("first", FILE, b"1")
        assert (tmp_path / "out" / "first").read_bytes() == b"1"
        yield Entry("second", FILE, b"2")

    unpack(entries(), tmp_path / "out")


def test_git_helper_ignores_inherited_git_variables(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "index"))
    (tmp_path / "repo").mkdir()
    git(tmp_path / "repo", "init", "--quiet")
    assert (tmp_path / "repo" / ".git").is_dir()
    assert not (tmp_path / "elsewhere").exists()


def every_way_in(tmp_path, entries):
    """The four functions that take source in, each given the same entries."""
    path = make_zip(tmp_path / "in.zip", *((e.path, e.data, int(e.mode, 8)) for e in entries))
    return {
        "read_zip": lambda: list(read_zip(path)),
        "unpack": lambda: unpack(entries, tmp_path / "out"),
        "tree_id": lambda: tree_id(entries),
        "write_zip": lambda: write_zip(entries, tmp_path / "written.zip"),
    }


WAYS = ["read_zip", "unpack", "tree_id", "write_zip"]


@pytest.mark.parametrize("way", WAYS)
def test_a_path_has_at_most_100_parts(tmp_path, monkeypatch, way):
    assert source.MAX_DEPTH == 100
    limit = 100
    if way == "unpack":  # it writes the folders, and Windows stops short of 100 without long paths
        limit = 10
        monkeypatch.setattr(source, "MAX_DEPTH", limit)
    every_way_in(tmp_path, [Entry("/".join("d" * limit), FILE, b"")])[way]()
    (tmp_path / "over").mkdir()
    deeper = every_way_in(tmp_path / "over", [Entry("/".join("d" * (limit + 1)), FILE, b"")])
    with pytest.raises(SourceError, match=f"more than {limit} parts"):
        deeper[way]()


@pytest.mark.parametrize("way", WAYS)
def test_files_and_folders_together_are_limited(tmp_path, monkeypatch, way):
    assert source.MAX_ENTRIES == 200_000
    monkeypatch.setattr(source, "MAX_ENTRIES", 4)
    fits = [Entry("a/b/c", FILE, b""), Entry("a/d", FILE, b"")]  # two files, two folders
    every_way_in(tmp_path, fits)[way]()
    (tmp_path / "over").mkdir()
    over = every_way_in(tmp_path / "over", [*fits, Entry("e", FILE, b"")])
    with pytest.raises(SourceError, match="more than 4 files and folders"):
        over[way]()


def test_memory_does_not_grow_with_the_square_of_the_depth():
    # 50 files, each at the bottom of its own 99 folders: 5,000 files and folders.
    entries = [
        Entry("/".join(f"{file:02}-{level:02}".ljust(39, "x") for level in range(100)), FILE, b"")
        for file in range(50)
    ]
    tracemalloc.start()
    try:
        tree_id(entries)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    # Under 800 bytes for each. Keeping every folder's full path takes three times that.
    assert peak < 4_000_000


@pytest.fixture
def no_listing(monkeypatch):
    """Fail if zipfile gets as far as reading the listing."""

    def read_listing(self):
        pytest.fail("zipfile read the listing")

    def forbid():
        monkeypatch.setattr(zipfile.ZipFile, "_RealGetContents", read_listing)

    return forbid


END = struct.Struct("<4s4H2LH")  # end of the central directory


def split_end(data):
    """A zip without a comment, as what comes before the end record and its fields."""
    return data[: -END.size], list(END.unpack(data[-END.size :]))


def long_listing(tmp_path):
    return make_zip(tmp_path / "s.zip", *((f"{n:03}", b"") for n in range(20))).read_bytes()


def test_listing_is_bounded_by_its_size_not_the_stated_count(tmp_path, monkeypatch, no_listing):
    assert source.MAX_DIRECTORY == 32 * 1024**2
    body, end = split_end(long_listing(tmp_path))
    end[3] = end[4] = 1  # entries on this disk and in all
    (tmp_path / "s.zip").write_bytes(body + END.pack(*end))
    monkeypatch.setattr(source, "MAX_DIRECTORY", 500)
    no_listing()
    with pytest.raises(SourceError, match="listing"):
        first_entry(tmp_path / "s.zip")


@pytest.mark.parametrize("stated", ["small", "overflowed"])
def test_zip64_cannot_hide_the_size_of_the_listing(tmp_path, monkeypatch, no_listing, stated):
    body, end = split_end(long_listing(tmp_path))
    count, size, offset = end[4], end[5], end[6]
    record = struct.pack("<4sQ2H2L4Q", b"PK\x06\x06", 44, 45, 45, 0, 0, count, count, size, offset)
    locator = struct.pack("<4sLQL", b"PK\x06\x07", 0, len(body), 1)
    end[3] = end[4] = 1
    end[5] = 47 if stated == "small" else 0xFFFFFFFF
    path = tmp_path / "s.zip"
    path.write_bytes(body + record + locator + END.pack(*end))
    assert len(list(read_zip(path))) == 20  # a zip64 file zipfile accepts
    monkeypatch.setattr(source, "MAX_DIRECTORY", 500)
    no_listing()
    with pytest.raises(SourceError, match="listing"):
        first_entry(path)


@pytest.fixture
def bytes_read(monkeypatch):
    """The sizes of everything read out of zips."""
    sizes = []
    read = zipfile.ZipExtFile.read

    def counting_read(self, n=-1):
        data = read(self, n)
        sizes.append(len(data))
        return data

    monkeypatch.setattr(zipfile.ZipExtFile, "read", counting_read)
    return sizes


def test_only_the_start_of_a_long_link_target_is_read(tmp_path, bytes_read):
    path = make_zip(tmp_path / "s.zip", ("l", b"a" * 1_000_000, UNIX_LINK))
    with pytest.raises(SourceError, match="link target longer than 4096"):
        first_entry(path)
    assert sum(bytes_read) == 4097


@pytest.mark.parametrize("name", BAD_NAMES)
def test_write_zip_refuses_bad_names(tmp_path, name):
    with pytest.raises(SourceError):
        write_zip([Entry(name, FILE, b"x")], tmp_path / "s.zip")


@pytest.mark.parametrize("name, target", BAD_TARGETS)
def test_write_zip_refuses_bad_link_targets(tmp_path, name, target):
    with pytest.raises(SourceError):
        write_zip([Entry(name, LINK, target)], tmp_path / "s.zip")


@pytest.mark.parametrize(
    "entries, message",
    [
        ([Entry("x", "100664", b"")], "mode"),
        ([Entry("x", FILE, b""), Entry("x", FILE, b"")], "twice"),
        ([Entry("x", LINK, b"y"), Entry("x/z", FILE, b"")], "link"),
        ([Entry("x", FILE, LFS)], "LFS"),
        ([Entry("x", FILE, b"a" * 101)], "larger"),
    ],
)
def test_write_zip_checks_entries_as_unpack_does(tmp_path, monkeypatch, entries, message):
    monkeypatch.setattr(source, "MAX_FILE", 100)
    with pytest.raises(SourceError, match=message):
        write_zip(entries, tmp_path / "s.zip")


@pytest.mark.parametrize("way", ["unpack", "tree_id", "write_zip"])
def test_an_entry_is_released_before_the_next_is_fetched(tmp_path, way):
    def entries():
        previous = None
        for name in ("a", "b", "c"):
            assert previous is None or previous() is None, "still holding the last entry"
            entry = Entry(name, FILE, name.encode())
            previous = weakref.ref(entry)
            yield entry
            del entry

    {
        "unpack": lambda: unpack(entries(), tmp_path / "out"),
        "tree_id": lambda: tree_id(entries()),
        "write_zip": lambda: write_zip(entries(), tmp_path / "s.zip"),
    }[way]()


@pytest.mark.filterwarnings("error")
def test_entries_sharing_data_are_refused_without_a_warning(tmp_path):
    path = make_zip(tmp_path / "s.zip", ("x", b"1"), ("d/", b"", 0o40755))
    data = bytearray(path.read_bytes())
    folder = data.rindex(b"PK\x01\x02")
    data[folder + 42 : folder + 46] = bytes(4)  # the folder's data is now where x's is
    path.write_bytes(data)
    with pytest.raises(SourceError, match="share"):
        first_entry(path)

import contextlib
import hashlib
import os
import socket
import stat
import tracemalloc
import zipfile

import pytest
from test_workspace import few_descriptors, link, nest, write_at

from localmason.server import artifacts
from localmason.server.artifacts import CollectError, check_folder, collect, owner_for
from localmason.server.config import ConfigError
from localmason.server.workspace import delete

LINUX = pytest.mark.skipif(os.name == "nt", reason="Windows has no descriptors of folders")
LARGE = 10**9


def never():
    return False


@pytest.fixture
def src(tmp_path):
    """What a build left, beside something that is not its own."""
    folder = tmp_path / "7" / "src"
    for name, data in {
        "dist/app.js": b"app\n" * 100,
        "dist/css/site.css": b"css\n",
        "dist-old/x": b"old\n",
        "report.txt": b"fine\n",
        "secret": b"not asked for\n",
    }.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "app.js").write_bytes(b"of somebody else")
    return folder


@pytest.fixture
def out(tmp_path):
    return tmp_path / "out.zip"


def contents(path):
    with zipfile.ZipFile(path) as archive:
        assert archive.testzip() is None
        return {info.filename: archive.read(info) for info in archive.infolist()}


def test_a_folder_and_a_file(src, out):
    found = collect(src, ["report.txt", "dist"], out, LARGE, never)
    data = out.read_bytes()
    assert contents(out) == {
        "dist/app.js": b"app\n" * 100,
        "dist/css/site.css": b"css\n",
        "report.txt": b"fine\n",
    }
    assert (found.size, found.files, found.skipped) == (len(data), 3, 0)
    assert found.sha256 == hashlib.sha256(data).hexdigest()


def test_a_path_in_a_folder(src, out):
    collect(src, ["dist/css"], out, LARGE, never)
    assert list(contents(out)) == ["dist/css/site.css"]


def test_the_entries_say_nothing_of_when_and_by_whom(src, out):
    if os.name != "nt":
        (src / "dist/app.js").chmod(0o4711)
        (src / "report.txt").chmod(0o666)
    collect(src, ["dist", "report.txt"], out, LARGE, never)
    with zipfile.ZipFile(out) as archive:
        entries = archive.infolist()
    assert [entry.filename for entry in entries] == sorted(entry.filename for entry in entries)
    assert {entry.date_time for entry in entries} == {(1980, 1, 1, 0, 0, 0)}
    assert {entry.compress_type for entry in entries} == {zipfile.ZIP_DEFLATED}
    modes = {entry.filename: entry.external_attr >> 16 for entry in entries}
    program = 0o644 if os.name == "nt" else 0o755
    assert modes == {
        "dist/app.js": stat.S_IFREG | program,
        "dist/css/site.css": stat.S_IFREG | 0o644,
        "report.txt": stat.S_IFREG | 0o644,
    }


def test_the_same_files_give_the_same_zip(src, tmp_path):
    first = collect(src, ["dist", "report.txt"], tmp_path / "1", LARGE, never)
    os.utime(src / "report.txt", (1, 1))
    second = collect(src, ["report.txt", "dist"], tmp_path / "2", LARGE, never)
    assert first == second
    (src / "report.txt").write_bytes(b"Fine\n")
    assert collect(src, ["dist", "report.txt"], tmp_path / "3", LARGE, never) != first


@pytest.mark.parametrize("path", ["missing", "dist/missing", "report.txt/x", "missing/x"])
def test_a_missing_path_refuses_all(src, out, path):
    with pytest.raises(CollectError, match="does not exist") as refusal:
        collect(src, ["dist", path], out, LARGE, never)
    assert repr(path) in str(refusal.value) and not out.exists()


def test_a_name_that_no_folder_can_have(src, out):
    with pytest.raises(CollectError, match="does not exist|cannot be read"):
        collect(src, ["x" * 1000], out, LARGE, never)


def test_an_empty_folder_is_there(src, out):
    (src / "empty").mkdir()
    assert collect(src, ["empty"], out, LARGE, never).files == 0
    assert contents(out) == {}


def test_a_workspace_that_is_gone(tmp_path, out):
    with pytest.raises(CollectError, match="workspace is gone") as refusal:
        collect(tmp_path / "8" / "src", ["dist"], out, LARGE, never)
    assert str(tmp_path) not in str(refusal.value)


def test_the_limit_holds_before_anything_is_written(src, out):
    asked = []
    with pytest.raises(CollectError, match="larger than 403 bytes"):
        collect(src, ["dist"], out, 403, never, asked.append)
    assert not out.exists() and asked == []
    collect(src, ["dist"], out, 404, never, asked.append)
    assert out.stat().st_size <= asked[0] < 2000


def test_room_is_asked_for_as_much_as_the_zip_can_take(tmp_path, out):
    folder = tmp_path / "src"
    folder.mkdir()
    for n in range(50):
        (folder / (f"{n}" + "é" * 60)).write_bytes(os.urandom(n * 1000))
    (folder / "large").write_bytes(os.urandom(5_000_000))
    asked = []
    found = collect(tmp_path, ["src"], out, LARGE, never, asked.append)
    assert found.size <= asked[0] < found.size * 1.02


def test_a_large_file_with_a_hole_is_over_the_limit(src, out):
    with (src / "dist" / "hole").open("wb") as file:
        file.truncate(50_000_000)
    with pytest.raises(CollectError, match="larger than"):
        collect(src, ["dist"], out, 10_000_000, never)


def test_there_can_be_too_many_files(src, out, monkeypatch):
    assert artifacts.MAX_FILES == 50_000
    monkeypatch.setattr(artifacts, "MAX_FILES", 20)
    for n in range(18):
        (src / "dist" / str(n)).touch()
    assert collect(src, ["dist"], out, LARGE, never).files == 20
    out.unlink()
    with pytest.raises(CollectError, match="more than 20 files"):
        collect(src, ["dist", "report.txt"], out, LARGE, never)
    assert not out.exists()


def test_50_001_files(tmp_path, out):
    folder = tmp_path / "src" / "many"
    folder.mkdir(parents=True)
    for n in range(50_001):
        os.close(os.open(folder / str(n), os.O_CREAT | os.O_WRONLY))
    with pytest.raises(CollectError, match="more than 50000 files"):
        collect(tmp_path / "src", ["many"], out, LARGE, never)
    assert not out.exists()


def test_there_can_be_too_many_folders(src, out, monkeypatch):
    monkeypatch.setattr(artifacts, "MAX_FILES", 20)
    for n in range(21):
        (src / "dist" / "css" / str(n)).mkdir()
    with pytest.raises(CollectError, match="more than 20 folders"):
        collect(src, ["dist"], out, LARGE, never)


def test_links_are_left_out_and_counted(src, out, tmp_path):
    link(src / "dist" / "out", tmp_path / "outside")
    link(src / "dist" / "css" / "loop", src / "dist")
    found = collect(src, ["dist"], out, LARGE, never)
    assert (found.files, found.skipped) == (2, 2)
    assert set(contents(out)) == {"dist/app.js", "dist/css/site.css"}


@pytest.mark.parametrize("path", ["link", "link/app.js", "dist/link"])
def test_a_path_that_is_or_goes_through_a_link_is_refused(src, out, tmp_path, path):
    link(src / "link", tmp_path / "outside")
    link(src / "dist" / "link", tmp_path / "outside")
    with pytest.raises(CollectError, match="link"):
        collect(src, [path], out, LARGE, never)
    assert not out.exists()


def test_the_source_itself_may_be_a_link(src, out, tmp_path):
    """A build owns the folder above, so it can replace that as well."""
    src.rename(tmp_path / "7" / "away")
    link(src, tmp_path / "outside")
    with pytest.raises(CollectError, match="workspace is gone"):
        collect(src, ["app.js"], out, LARGE, never)


@LINUX
def test_sockets_and_pipes_are_left_out_and_counted(src, out, monkeypatch):
    monkeypatch.chdir(src / "dist")  # as the path of a socket must be short
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind("socket")
        os.mkfifo("pipe")
        os.symlink("/etc/passwd", "link")
        found = collect(src, ["dist"], out, LARGE, never)
        assert (found.files, found.skipped) == (2, 3)
        out.unlink()
        with pytest.raises(CollectError, match="neither a file nor a folder"):
            collect(src, ["dist/pipe"], out, LARGE, never)


def test_a_folder_swapped_for_a_link_while_it_is_read(src, out, tmp_path):
    def swap(size):
        (src / "dist").rename(src / "was")
        link(src / "dist", tmp_path / "outside")

    with pytest.raises(CollectError, match="changed while"):
        collect(src, ["dist"], out, LARGE, never, swap)
    assert b"of somebody else" not in out.read_bytes()


@LINUX
@pytest.mark.parametrize("kind", ["link", "pipe"])
def test_a_file_swapped_while_it_is_read(src, out, tmp_path, kind):
    def swap(size):
        (src / "report.txt").unlink()
        if kind == "link":
            (src / "report.txt").symlink_to(tmp_path / "outside" / "app.js")
        else:
            os.mkfifo(src / "report.txt")  # which would wait for a writer

    with pytest.raises(CollectError, match="changed while"):
        collect(src, ["report.txt"], out, LARGE, never, swap)


@pytest.mark.parametrize("change", ["gone", "larger"])
def test_a_file_that_changes_is_held_to_the_limit(src, out, change):
    def swap(size):
        if change == "gone":
            (src / "report.txt").unlink()
        else:
            (src / "report.txt").write_bytes(b"x" * 3000)

    message = {"gone": "changed while", "larger": "larger than 2000 bytes"}[change]
    with pytest.raises(CollectError, match=message):
        collect(src, ["report.txt"], out, 2000, never, swap)


@LINUX
def test_a_name_that_is_not_utf_8_refuses_all(src, out):
    with open(os.fsencode(src) + b"/dist/\xff", "wb"):
        pass
    with pytest.raises(CollectError, match="not valid UTF-8") as refusal:
        collect(src, ["dist"], out, LARGE, never)
    str(refusal.value).encode()  # so that it can be stored and sent


def test_a_name_with_a_backslash_refuses_all(src, out, monkeypatch):
    """Some programs for zips take it for a separator."""
    with pytest.raises(CollectError, match="backslash") as refusal:
        artifacts._check_name("dist/..\\x")
    assert repr("dist/..\\x") in str(refusal.value)
    if os.name != "nt":
        for name in ("a\\b", "c\\d/file"):
            path = src / "dist" / name
            path.parent.mkdir(exist_ok=True)
            path.touch()
            with pytest.raises(CollectError, match="backslash"):
                collect(src, ["dist"], out, LARGE, never)
            path.unlink()


@pytest.mark.parametrize("first", ["a", "é", "€", "\U0001f600"])
@pytest.mark.parametrize("folders", [False, True])
def test_names_take_little_memory(monkeypatch, first, folders):
    """A character takes up to 4 bytes in a path that has one of these in it."""
    fill = first if first == "é" else "b"

    class Many:
        """Very many empty files or folders below a long path, with no disk to make them on."""

        def __init__(self, name):
            self.name = name

        def entries(self):
            names = (f"{n:06}" for n in range(49_000 if self.name == "top" else 0))
            return contextlib.nullcontext(map(Entry, names))

    class Entry:
        def __init__(self, name):
            self.name = name

        def is_symlink(self):
            return False

        is_junction = is_symlink

        def is_dir(self, follow_symlinks):
            return folders

        def is_file(self, follow_symlinks):
            return not folders

        def stat(self, follow_symlinks):
            return os.stat_result([0] * 10)

    monkeypatch.setattr(artifacts, "_enter", lambda base, name, path: Many(name))
    found = artifacts._Found(LARGE, never)
    tracemalloc.start()
    try:
        with pytest.raises(CollectError, match="names of the files and folders"):
            found._add_folder(
                Many(""), "top", first + "/".join([fill * (249 // len(fill.encode()))] * 16)
            )
        assert tracemalloc.get_traced_memory()[1] < artifacts.MAX_NAMES + 2_000_000
        # What artifacts_total has to have room for counts bytes, which can be more.
        assert found._names < artifacts.MAX_NAMES + artifacts.MAX_PATH
    finally:
        tracemalloc.stop()


def test_folders_that_are_too_deep(src, out):
    deep = src / "dist"
    for _ in range(98):
        deep = deep / "d"
    deep.mkdir(parents=True)
    (deep / "f").touch()  # the 100th part
    assert collect(src, ["dist"], out, LARGE, never).files == 3
    out.unlink()
    (deep / "d").mkdir()
    (deep / "d" / "f").touch()
    with pytest.raises(CollectError, match="more than 100 parts"):
        collect(src, ["dist"], out, LARGE, never)


@LINUX
def test_very_deep_folders_and_few_descriptors(src, out):
    last = nest(src / "dist", ["d"] * 3000)
    write_at(last, "file", 1)
    os.close(last)
    with few_descriptors(200), pytest.raises(CollectError, match="more than 100 parts"):
        collect(src, ["dist"], out, LARGE, never)
    assert delete(src / "dist")  # which is too deep for what cleans up after the tests


@LINUX
def test_a_path_that_is_too_long(src, out):
    os.close(nest(src / "dist", ["d" * 200] * 21))
    with pytest.raises(CollectError, match="longer than 4096 bytes"):
        collect(src, ["dist"], out, LARGE, never)


@LINUX
def test_many_folders_need_few_descriptors(src, out):
    for n in range(300):
        (src / "dist" / f"{n}" / "in").mkdir(parents=True)
        (src / "dist" / f"{n}" / "in" / "file").touch()
    with few_descriptors(60):
        assert collect(src, ["dist"], out, LARGE, never).files == 302


@pytest.mark.parametrize("looks", [0, 2, 8])
def test_it_ends_when_it_is_told_to(src, out, looks):
    asked = []

    def stop():
        asked.append(1)
        return len(asked) > looks

    with pytest.raises(CollectError, match="stopped"):
        collect(src, ["dist", "report.txt"], out, LARGE, stop)
    assert len(asked) == looks + 1


def test_a_large_file_can_be_stopped(src, out):
    (src / "dist" / "large").write_bytes(bytes(artifacts.CHUNK * 20))
    asked = []

    def stop():
        asked.append(1)
        return out.exists() and out.stat().st_size >= 0 and len(asked) > 15

    with pytest.raises(CollectError, match="stopped"):
        collect(src, ["dist/large"], out, LARGE, stop)
    assert len(asked) == 16


def test_it_replaces_nothing(src, out):
    out.write_bytes(b"there")
    with pytest.raises(FileExistsError):
        collect(src, ["dist"], out, LARGE, never)
    assert out.read_bytes() == b"there"


# The folder


def test_publishing_and_discarding(src, tmp_path):
    folder = tmp_path / "artifacts"
    folder.mkdir()
    (folder / "other.zip").touch()
    final = folder / "localmason-example-7-0a.zip"
    part = artifacts.part_of(final)
    assert part.parent == folder and part != final
    artifacts.discard(final)  # nothing is there
    collect(src, ["dist"], part, LARGE, never)
    artifacts.publish(part, final)
    assert final.exists() and not part.exists()
    part.touch()
    artifacts.discard(final)
    assert [path.name for path in folder.iterdir()] == ["other.zip"]


def test_who_gets_the_files():
    assert owner_for(1000, 100) == (1000, 100)
    assert owner_for(0, 100) == (0, 100)
    for nobody in (99, 65534):  # on Unraid and elsewhere
        assert owner_for(nobody, 100) == (0, 0)


@LINUX
def test_the_zip_gets_the_owner_of_the_folder(tmp_path, monkeypatch):
    given = []
    monkeypatch.setattr(os, "fchown", lambda file, *owner: given.append(owner))
    path = tmp_path / "part"
    path.touch(0o666)
    artifacts.give_to_owner(path)
    info = tmp_path.stat()
    assert given == [owner_for(info.st_uid, info.st_gid)]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@LINUX
def test_the_mode_is_set_if_the_owner_cannot_be(tmp_path, monkeypatch):
    def refuse(*args):
        raise PermissionError("not on this share")

    monkeypatch.setattr(os, "fchown", refuse)
    path = tmp_path / "part"
    path.touch(0o666)
    with pytest.raises(PermissionError):
        artifacts.give_to_owner(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@LINUX
def test_nobody_else_can_read_the_zip_while_it_is_written(src, out):
    collect(src, ["dist"], out, LARGE, never)
    assert stat.S_IMODE(out.stat().st_mode) == 0o600


def test_the_folder_has_to_be_a_mount_that_can_be_written(tmp_path, monkeypatch):
    with pytest.raises(ConfigError, match="missing does not exist"):
        check_folder(tmp_path / "missing")
    with pytest.raises(ConfigError, match="not a mount"):
        check_folder(tmp_path)
    monkeypatch.setattr(artifacts, "is_mounted", lambda folder: True)
    check_folder(tmp_path)
    assert list(tmp_path.iterdir()) == []

    def refuse(*args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(os, "open", refuse)
    with pytest.raises(ConfigError, match="cannot write"):
        check_folder(tmp_path)

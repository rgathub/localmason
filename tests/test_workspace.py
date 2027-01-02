import contextlib
import logging
import os
import subprocess
import time
import tomllib
import tracemalloc

import pytest

from localmason.server import workspace
from localmason.server.workspace import Folders, delete, disk_use, over_limit


def never():
    return False


@pytest.fixture
def outside(tmp_path):
    """A folder that no deletion or measurement may reach."""
    folder = tmp_path / "outside"
    folder.mkdir()
    (folder / "keep").write_bytes(b"x" * 5000)
    return folder


def link(path, target):
    """A link to a folder, as a build could leave one."""
    if os.name == "nt":  # a junction, which needs no special rights
        subprocess.run(["cmd", "/c", "mklink", "/J", path, target], check=True, capture_output=True)
    else:
        path.symlink_to(target)


def nest(folder, names):
    """Folders in each other, and a descriptor of the last one: its path may be too long to use."""
    here = os.open(folder, os.O_RDONLY)
    for name in names:
        os.mkdir(name, dir_fd=here)
        inner = os.open(name, os.O_RDONLY, dir_fd=here)
        os.close(here)
        here = inner
    return here


def write_at(folder, name, size):
    with open(os.open(name, os.O_CREAT | os.O_WRONLY, dir_fd=folder), "wb") as file:
        file.write(os.urandom(size))


@contextlib.contextmanager
def few_descriptors(most):
    import resource

    before = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (most, before[1]))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, before)


def test_delete_removes_links_and_not_what_they_lead_to(tmp_path, outside):
    folder = tmp_path / "7"
    (folder / "a" / "b").mkdir(parents=True)
    link(folder / "a" / "link", outside)
    assert delete(folder)
    assert not folder.exists() and (outside / "keep").exists()


@pytest.mark.skipif(os.name == "nt", reason="Windows has no descriptors of folders")
def test_delete_of_more_levels_than_descriptors(tmp_path, outside):
    folder = tmp_path / "7"
    (folder / "beside").mkdir(parents=True)
    (folder / "beside" / "file").touch()
    last = nest(folder, ["d"] * 1500)
    write_at(last, "file", 1)
    os.symlink(outside, "link", dir_fd=last)
    os.close(last)
    with few_descriptors(200):
        assert delete(folder)
    assert not folder.exists() and (outside / "keep").exists()


@pytest.mark.skipif(os.name == "nt", reason="Windows has no descriptors of folders")
def test_delete_does_not_follow_a_folder_that_is_moved_away(tmp_path, outside, monkeypatch, caplog):
    folder = tmp_path / "7"
    (folder / "a" / "b" / "c").mkdir(parents=True)
    look = workspace._delete_files

    def move_then_look(descriptor):
        if os.path.samestat(os.fstat(descriptor), os.stat(tmp_path / "7/a/b/c")):
            (folder / "a" / "b").rename(outside / "b")
            monkeypatch.setattr(workspace, "_delete_files", look)
        return look(descriptor)

    monkeypatch.setattr(workspace, "_delete_files", move_then_look)
    assert not delete(folder) and "was moved" in caplog.text
    assert (outside / "keep").exists() and (outside / "b").exists()


@pytest.mark.skipif(os.name == "nt", reason="Windows has no descriptors of folders")
def test_delete_goes_on_if_something_else_deletes_as_well(tmp_path, monkeypatch):
    folder = tmp_path / "7"
    for name in ("a", "b", "c"):
        (folder / name / "in").mkdir(parents=True)
    look = workspace._delete_files

    def look_and_lose(descriptor):
        found = look(descriptor)
        if len(found) == 3:
            (folder / "b" / "in").rmdir()
            (folder / "b").rmdir()
        return found

    monkeypatch.setattr(workspace, "_delete_files", look_and_lose)
    assert delete(folder) and not folder.exists()


def test_delete_of_a_link_itself(tmp_path, outside):
    path = tmp_path / "7"
    link(path, outside)
    assert delete(path)
    assert not os.path.lexists(path) and (outside / "keep").exists()


def test_a_workspace_is_moved_away_whole_before_it_is_deleted(tmp_path, monkeypatch):
    folders = Folders(tmp_path / "data")
    (folders.workspace(7) / "src").mkdir(parents=True)
    (folders.workspace(7) / "src" / "file").touch()
    seen = []

    def look(path):
        if path.parent != folders.trash:
            return True
        assert not folders.workspace(7).exists() and (path / "src" / "file").exists()
        seen.append(path)
        return False

    monkeypatch.setattr(workspace, "delete", look)
    assert folders.clear(7)  # as nothing is in the way, and the rest is tried again
    assert len(seen) == 1


def test_a_workspace_that_cannot_be_moved_stays_whole(tmp_path, monkeypatch, caplog):
    folders = Folders(tmp_path / "data")
    (folders.workspace(7) / "src").mkdir(parents=True)

    assert folders.clear(8)  # which was never there

    def refuse(*args):
        raise PermissionError("held by something")

    monkeypatch.setattr(os, "rename", refuse)
    assert not folders.clear(7)
    assert (folders.workspace(7) / "src").exists() and "held by something" in caplog.text


def test_delete_of_a_file_a_read_only_file_and_nothing(tmp_path):
    file = tmp_path / "folder" / "file"
    file.parent.mkdir()
    file.write_bytes(b"x")
    file.chmod(0o444)
    assert delete(file.parent) and not file.parent.exists()
    file = tmp_path / "file"
    file.write_bytes(b"x")
    assert delete(file) and not file.exists()
    assert delete(file)


def test_a_failure_to_delete_is_logged(tmp_path, monkeypatch, caplog):
    def refuse(path):
        raise PermissionError("held by something")

    monkeypatch.setattr(workspace, "_remove_tree", refuse)
    with caplog.at_level(logging.WARNING, logger=workspace.__name__):
        assert not delete(tmp_path)
    assert "held by something" in caplog.text


def test_over_limit(tmp_path, outside):
    first, second = tmp_path / "1", tmp_path / "2"
    (first / "deep" / "er").mkdir(parents=True)
    second.mkdir()
    (first / "deep" / "er" / "file").write_bytes(os.urandom(300_000))
    (second / "file").write_bytes(os.urandom(300_000))
    link(first / "link", outside)
    folders = [first, second, tmp_path / "missing"]
    assert over_limit(folders, 500_000, never)
    assert not over_limit(folders, 700_000, never)
    assert not over_limit([first], 400_000, never)
    assert not over_limit(folders, 1, lambda: True)


def test_what_a_folder_takes(tmp_path):
    for name in ("a", "b"):
        (tmp_path / name).write_bytes(os.urandom(300_000))
    assert 600_000 <= disk_use(tmp_path) < 700_000
    assert disk_use(tmp_path, lambda: True) is None
    assert disk_use(tmp_path / "missing") == 0
    counted = []
    assert over_limit([tmp_path], 200_000, never, counted.append)
    assert 200_000 < counted[0] < 400_000  # no further than it had to


def test_links_do_not_count_as_what_they_lead_to(tmp_path, outside):
    (outside / "large").write_bytes(os.urandom(200_000))
    folder = tmp_path / "1"
    folder.mkdir()
    link(folder / "link", outside)
    assert not over_limit([folder], 100_000, never)


@pytest.mark.skipif(os.name == "nt", reason="Windows has no descriptors of folders")
def test_what_lies_below_a_path_that_is_too_long_counts(tmp_path, outside):
    folder = tmp_path / "1"
    folder.mkdir()
    last = nest(folder, [f"{n:03}" + "é" * 110 for n in range(60)])  # 13 KB of names
    write_at(last, "file", 300_000)
    os.symlink(outside, "link", dir_fd=last)
    os.close(last)
    assert over_limit([folder], 700_000, never) is False  # 61 folders may take 4 KB each
    assert over_limit([folder], 299_000, never)
    with few_descriptors(50):
        assert over_limit([folder], 299_000, never)


@pytest.mark.skipif(os.name == "nt", reason="Windows has no descriptors of folders")
def test_a_file_whose_own_path_is_just_too_long_counts(tmp_path):
    folder = tmp_path / "1"
    folder.mkdir()
    left = 4090 - len(str(folder))  # so that the folder can still be opened by its path
    last = nest(folder, ["d" * 99] * (left // 100) + ["d"] * (left % 100 // 2))
    write_at(last, "f" * 50, 600_000)
    os.close(last)
    assert over_limit([folder], 599_000, never)


@pytest.mark.skipif(os.name == "nt", reason="Windows has no descriptors of folders")
def test_very_many_levels_are_over_the_limit_soon(tmp_path):
    """One thread measures all caches, so no tree may keep it for long."""
    folder = tmp_path / "1"
    folder.mkdir()
    os.close(nest(folder, ["d"] * 40_000))
    end = time.monotonic() + 10
    assert over_limit([folder], 10**12, lambda: time.monotonic() > end)
    assert delete(folder)


@pytest.mark.skipif(os.name == "nt", reason="Windows has no descriptors of folders")
def test_many_folders_below_a_long_path_take_little_memory(tmp_path):
    folder = tmp_path / "1"
    folder.mkdir()
    last = nest(folder, ["d" * 199] * 160)  # 32,000 bytes
    for n in range(3000):
        os.mkdir(str(n), dir_fd=last)
    os.close(last)
    tracemalloc.start()
    try:
        assert not over_limit([folder], 10**12, never)
        assert tracemalloc.get_traced_memory()[1] < 5_000_000
    finally:
        tracemalloc.stop()


@pytest.mark.skipif(os.name == "nt", reason="Windows has no descriptors of folders")
def test_the_longest_path_that_is_measured(tmp_path):
    folder = tmp_path / "1"
    folder.mkdir()
    last = nest(folder, ["d" * 199] * 163 + ["d" * 167])  # with a slash each, 32 KB
    write_at(last, "file", 3_000_000)
    assert over_limit([folder], 2_999_000, never)
    assert not over_limit([folder], 5_000_000, never)  # 164 folders may take 4 KB each
    os.close(last)
    parent = folder / "e"
    parent.mkdir()
    os.close(nest(parent, ["d" * 199] * 163 + ["d" * 166]))  # one byte more
    assert over_limit([folder], 10**12, never)


@pytest.mark.skipif(os.name == "nt", reason="a listing on Windows has no count of names")
def test_a_file_with_two_names_counts_once(tmp_path):
    folder = tmp_path / "1"
    folder.mkdir()
    (folder / "a").write_bytes(os.urandom(200_000))
    os.link(folder / "a", folder / "b")
    assert not over_limit([folder], 300_000, never)


@pytest.mark.skipif(os.name == "nt", reason="Windows has no such owners")
def test_everything_in_a_workspace_is_given_to_the_build_user(tmp_path, outside, monkeypatch):
    given = {}
    monkeypatch.setattr(
        os, "chown", lambda path, *owner, follow_symlinks: given.update({str(path): owner})
    )
    folders = Folders(tmp_path / "data")
    src = folders.create(7, "example")
    (src / "file").touch()
    link(src / "link", outside)
    workspace.give_to_build_user(folders.workspace(7))
    top = folders.workspace(7)
    expected = [top, src, top / "home", top / "venv", src / "file", src / "link"]
    assert given == {str(p): (64000, 64000) for p in (*expected, folders.cache("example"))}


def test_a_build_is_told_of_the_package_cache(tmp_path, monkeypatch):
    given = []
    monkeypatch.setattr(workspace, "_give", lambda path, owner=workspace.USER: given.append(path))
    folders = Folders(tmp_path / "data")
    folders.create(7, "example")
    given.clear()
    folders.use_packages(7)
    top = folders.workspace(7)
    npm, cargo = top / "home" / ".npmrc", top / ".cargo" / "config.toml"
    assert npm.read_bytes() == b"registry=http://localmason-package-cache:8102/\n"
    assert tomllib.loads(cargo.read_text("utf-8")) == {
        "source": {
            "crates-io": {"replace-with": "localmason"},
            "localmason": {"registry": "sparse+http://localmason-package-cache:8103/index/"},
        }
    }
    assert sorted(given) == sorted([npm, cargo.parent, cargo])


def test_the_folder_of_the_package_cache_is_given_to_its_user(tmp_path, monkeypatch):
    given = []
    monkeypatch.setattr(workspace, "_give", lambda path, owner: given.append((path, owner)))
    folders = Folders(tmp_path / "data")
    assert folders.packages == tmp_path / "data" / "packages"
    folders.packages.rmdir()  # as if somebody cleared it
    folders.prepare_packages()
    assert folders.packages.is_dir() and given == [(folders.packages, "64001:64001")]

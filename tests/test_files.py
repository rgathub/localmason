"""Putting files into place: what is replaced, what never is, and what is left when it breaks off.

Without a server: the zips are made here.
"""

# ruff: noqa: F811 - the fixtures are imported
import json
import os
import shutil
import stat
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from test_snapshot import commit_all, init, no_developer_settings, write  # noqa: F401
from test_source import git

from localmason.client import files
from localmason.client.files import (
    FilesError,
    NewFolder,
    Place,
    find_repo,
    note_build,
    sent_paths,
)

URL = "http://server:8090"
BUILD = {"project": "example", "tree": "a" * 40}
WINDOWS = os.name == "nt"


def zipped(path, content, modes=None, kind=stat.S_IFREG):
    """A zip as the server makes one."""
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in content.items():
            info = zipfile.ZipInfo("x")
            info.filename = info.orig_filename = name  # as it is, which ZipInfo() would change
            info.external_attr = (kind | (modes or {}).get(name, 0o644)) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, data)
    return path


def tree(folder):
    """All files and folders below a folder, but those of Git."""
    found = {}
    for path in sorted(folder.rglob("*")):
        name = path.relative_to(folder).as_posix()
        if name.split("/")[0] != ".git":
            found[name] = path.read_bytes().decode(errors="replace") if path.is_file() else None
    return found


def link(place, target):
    """A link to a folder, which on Windows is a junction, as that needs no rights."""
    if WINDOWS:
        import _winapi

        _winapi.CreateJunction(str(target), str(place))
    else:
        place.symlink_to(target)


@pytest.fixture
def folder(tmp_path, no_developer_settings):
    """A working folder that ignores "out", "src/app" and logs."""
    folder = init(tmp_path / "repo")
    write(folder, {".gitignore": "/out/\n/src/app/\n*.log\n", "src/main.txt": "mine\n"})
    commit_all(folder)
    return folder


@pytest.fixture
def notes(folder):
    return folder / ".git" / "localmason"


@pytest.fixture
def put(folder, tmp_path):
    """Puts files at these paths, and keeps what it is told in put.told."""

    def put(content, *paths, replace=False, **options):
        path = zipped(tmp_path / "files.zip", content, **options)
        place = Place(find_repo(folder), replace=replace, notice=put.told.append)
        return place.put(path, paths)

    put.told = []
    return put


def left_over(notes):
    return [path.name for path in notes.iterdir() if path.name.startswith("get-")]


def refused(call, *args, **options):
    with pytest.raises(FilesError) as error:
        call(*args, **options)
    return str(error.value)


# What is replaced


def test_files_are_put_into_place(folder, put, notes):
    assert put({"out/a": "1", "out/deep/b": "2", "one.log": "3"}, "out", "one.log") == 3
    before = tree(folder)
    assert before["out/a"] == "1" and before["out/deep/b"] == "2" and before["one.log"] == "3"
    # The next one replaces the whole of it, without asking, as nothing was changed.
    put({"out/a": "new", "out/c": "4"}, "out")
    after = tree(folder)
    assert {name for name in after if name.startswith("out")} == {"out", "out/a", "out/c"}
    assert after["out/a"] == "new" and after["one.log"] == "3"
    put({"one.log": "5"}, "one.log")
    assert (folder / "one.log").read_text() == "5"
    assert left_over(notes) == [] and put.told == []
    assert git(folder, "status", "--porcelain") == ""


def test_what_git_does_not_ignore_can_be_put_and_replaced_too(folder, put):
    put({"dist/a": "1"}, "dist")
    put({"dist/a": "2"}, "dist")
    assert (folder / "dist/a").read_text() == "2"


@pytest.mark.parametrize("replace", [False, True])
def test_a_path_that_holds_nothing(folder, put, replace):
    (folder / "out/empty").mkdir(parents=True)
    put({"out/a": "1"}, "out", replace=replace)
    assert tree(folder / "out") == {"a": "1"}


def test_an_empty_folder_of_a_build(folder, put):
    put({"out/a": "1"}, "out")
    put({}, "out")
    assert tree(folder / "out") == {} and (folder / "out").is_dir()


def test_a_folder_becomes_a_file_and_back(folder, put):
    for content in ({"out": "file"}, {"out/a": "1"}, {"out": "file"}):
        put(content, "out")
        assert set(content) <= set(tree(folder))


def test_a_changed_file_is_never_replaced(folder, put):
    """Without --replace, whatever Git thinks of it."""
    for path in ("out", "dist"):
        put({f"{path}/a": "1", f"{path}/b": "2"}, path)
        write(folder, {f"{path}/b": "changed"})
        before = tree(folder)
        said = refused(put, {f"{path}/a": "new"}, path)
        assert f"{path}/b" in said and "--to" in said
        assert ("--replace" in said) == (path == "out")
        assert tree(folder) == before
    said = refused(put, {"dist/a": "new"}, "dist", replace=True)
    assert "dist/b" in said and "does not ignore" in said and tree(folder) == before


def test_an_added_file_is_never_replaced(folder, put):
    put({"out/a": "1"}, "out")
    write(folder, {"out/.env": "secret"})
    before = tree(folder)
    assert "out/.env" in refused(put, {"out/a": "2"}, "out")
    assert tree(folder) == before


def test_a_file_that_was_there_before_is_not_replaced(folder, put):
    write(folder, {"out/a": "1"})  # the same content, but nobody knows where it is from
    assert "--replace" in refused(put, {"out/a": "1"}, "out")


def test_replace_overrides_only_ignored_files(folder, put):
    write(folder, {"out/a": "mine", "out/.env": "secret"})
    put({"out/b": "1"}, "out", replace=True)
    assert tree(folder / "out") == {"b": "1"}
    write(folder, {"dist/x.log": "ignored", "dist/work.txt": "mine"})
    said = refused(put, {"dist/b": "1"}, "dist", replace=True)
    assert "dist/work.txt" in said and "--replace" not in said
    assert tree(folder / "dist") == {"x.log": "ignored", "work.txt": "mine"}


@pytest.mark.parametrize("replace", [False, True])
@pytest.mark.parametrize("path", ["src", "src/main.txt", "out"])
def test_a_tracked_file_is_never_replaced(folder, put, path, replace):
    if path == "out":  # tracked although it is ignored, and unchanged since an earlier get
        put({"out/a": "1"}, "out")
        git(folder, "add", "-f", "out/a")
    before = tree(folder)
    assert "Git tracks" in refused(put, {f"{path}/a": "x"}, path, replace=replace)
    assert tree(folder) == before


def test_a_path_below_a_file(folder, put):
    write(folder, {"out": "mine"})
    for path in ("src/main.txt/more", "out/more"):
        assert "not a folder" in refused(put, {f"{path}/a": "x"}, path, replace=True)
    assert tree(folder)["src/main.txt"] == "mine\n" and tree(folder)["out"] == "mine"


def test_a_tracked_file_that_is_not_there(folder, put):
    (folder / "src/main.txt").unlink()
    assert "Git tracks" in refused(put, {"src/main.txt": "x"}, "src/main.txt", replace=True)


@pytest.mark.skipif(not files.FOLDS, reason="only where case does not matter")
def test_names_that_differ_only_in_case(folder, put):
    write(folder, {"Bücher/a": "mine"})
    commit_all(folder)
    for path in ("SRC", "Src/MAIN.txt", "BÜCHER"):
        assert "Git tracks" in refused(put, {f"{path}/a": "x"}, path, replace=True)
    put({"out/A": "1"}, "out")
    put({"OUT/a": "2"}, "OUT")
    assert [name for name in os.listdir(folder) if name.lower() == "out"] == ["out"]
    assert tree(folder / "out") == {"a": "2"}
    write(folder, {"OUT/a": "changed"})
    assert "--replace" in refused(put, {"out/a": "3"}, "out")
    put({"out/a": "3"}, "out", replace=True)
    assert tree(folder / "out") == {"a": "3"}


@pytest.mark.skipif(not WINDOWS, reason="only Windows has short names")
def test_a_short_name_is_no_way_around(folder, put):
    write(folder, {"a long folder name/a": "mine"})
    commit_all(folder)
    short = "ALONGF~1"
    if not (folder / short).exists():
        pytest.skip("this drive has no short names")
    assert "another name" in refused(put, {f"{short}/a": "x"}, short, replace=True)


# Links, other repositories and other drives


@pytest.mark.parametrize("path", ["out", "out/inner", "out/inner/more"])
def test_a_link_is_never_followed(folder, put, tmp_path, path):
    write(tmp_path, {"elsewhere/inner/more/a": "mine"})
    link(folder / "out", tmp_path / "elsewhere")
    assert "link" in refused(put, {f"{path}/a": "x"}, path, replace=True)
    assert tree(tmp_path / "elsewhere")["inner/more/a"] == "mine"


def test_a_link_in_a_folder_is_replaced_but_not_what_it_leads_to(folder, put, tmp_path):
    write(tmp_path, {"elsewhere/a": "mine"})
    write(folder, {"out/a": "1"})
    link(folder / "out/link", tmp_path / "elsewhere")
    assert "--replace" in refused(put, {"out/a": "2"}, "out")
    put({"out/a": "2"}, "out", replace=True)
    assert tree(folder / "out") == {"a": "2"} and tree(tmp_path / "elsewhere") == {"a": "mine"}


def test_the_notes_are_not_kept_through_a_link(folder, put, notes, tmp_path):
    (tmp_path / "elsewhere").mkdir()
    link(notes, tmp_path / "elsewhere")
    assert "not a folder" in refused(put, {"out/a": "1"}, "out")
    assert tree(tmp_path / "elsewhere") == {}


@pytest.mark.parametrize("path", ["out", "out/inner", "out/inner/dist"])
def test_a_repository_in_the_folder_is_never_touched(folder, put, path):
    init(folder / "out/inner")
    write(folder, {"out/inner/dist/a": "mine"})
    assert "repository of its own" in refused(put, {f"{path}/a": "x"}, path, replace=True)
    assert (folder / "out/inner/dist/a").read_text() == "mine"


def test_a_folder_on_another_drive(folder, put, monkeypatch):
    original = os.lstat

    def lstat(path, **options):
        facts = original(path, **options)
        if os.path.basename(path) != "out":
            return facts
        values = list(facts)
        values[2] += 1  # st_dev
        also = ("st_mtime_ns", "st_reparse_tag")  # the second one is only on Windows
        return os.stat_result(values, {name: 0 for name in also if hasattr(facts, name)})

    (folder / "out").mkdir()
    monkeypatch.setattr(os, "lstat", lstat)
    said = refused(put, {"out/a": "x"}, "out")
    assert "not on the same drive" in said and "--to" in said


def test_a_linked_worktree_has_its_own_notes(folder, tmp_path):
    other = tmp_path / "other"
    git(folder, "worktree", "add", "--quiet", str(other))
    note_build(find_repo(folder), URL, 1, **BUILD, paths=["out"])
    assert sent_paths(find_repo(folder), URL, 1, **BUILD) == ["out"]
    assert sent_paths(find_repo(other), URL, 1, **BUILD) is None
    Place(find_repo(other)).put(zipped(tmp_path / "files.zip", {"out/a": "1"}), ["out"])
    assert (other / "out/a").read_text() == "1" and not (folder / "out").exists()


# Names in the zip

HARMFUL = [
    "../a", "out/../../a", "out/../a", "/a", "/out/a", "C:/a", "C:a", "out/C:a", "out\\..\\a",
    "out/./a", "out//a", "out/", "out/a:stream", "other", "outer/a", "OUT/a", "out/NUL",
    "out/nul.txt", "out/com1", "out/LPT9.log", "out/CON/a", "out/a.", "out/a ", "out/a./b",
    "out/a\0b", "out/.git/config", "out/.GIT", "out/git~1/config", "out/.g\u200cit/config",
    "out/a\nb", "out/" + "x/" * 100 + "a", "out/" + "x" * 5000, "",
]  # fmt: skip


@pytest.mark.parametrize("name", HARMFUL)
def test_harmful_names_are_refused(folder, put, tmp_path, name):
    write(folder, {"out/mine": "1"})
    before, outside = tree(folder), set(tmp_path.iterdir()) | {tmp_path / "files.zip"}
    refused(put, {"out/good": "x", name: "x"}, "out", replace=True)
    assert tree(folder) == before and set(tmp_path.iterdir()) == outside
    refused(NewFolder(tmp_path / "new").put, tmp_path / "files.zip", ["out"])
    assert set(tmp_path.iterdir()) == outside


@pytest.mark.parametrize(
    "path", ["", ".", "..", "../x", "/x", "a/../b", "C:/x", ".git", "a/.git/x", "nul", "a\\b"]
)
def test_harmful_paths_are_refused(folder, put, tmp_path, path):
    """The server says what was asked for, and is not trusted with it."""
    refused(Place(find_repo(folder)).check, [path])
    refused(NewFolder(tmp_path / "new").check, [path])


def test_paths_inside_each_other_are_refused(folder):
    place = Place(find_repo(folder))
    for paths in (["out", "out/a"], ["out/a", "out"], ["out", "out"], []):
        refused(place.check, paths)
    place.check(["out", "outer"])


def test_names_that_are_the_same_on_windows(folder, put, monkeypatch):
    monkeypatch.setattr(files, "FOLDS", True)
    for names in (("out/a", "out/A"), ("out/A/x", "out/a/y"), ("out/é", "out/É")):
        assert "the same here" in refused(put, dict.fromkeys(names, "x"), "out")
    assert not (folder / "out").exists()


@pytest.mark.skipif(files.FOLDS, reason="only where case matters")
def test_names_that_differ_in_case_elsewhere(folder, put):
    put({"out/a": "1", "out/A": "2"}, "out")
    assert tree(folder / "out") == {"a": "1", "A": "2"}


@pytest.mark.parametrize("kind", [stat.S_IFLNK, stat.S_IFIFO, stat.S_IFDIR])
def test_links_and_special_files_in_the_zip_are_refused(folder, put, kind):
    assert "link" in refused(put, {"out/a": "/etc"}, "out", kind=kind)


def test_a_file_that_is_a_folder_too(put):
    assert "both" in refused(put, {"out/a": "1", "out/a/b": "2"}, "out")


@pytest.mark.filterwarnings("ignore:Duplicate name")
def test_a_name_that_is_there_twice(folder, tmp_path):
    path = tmp_path / "files.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("out/a", "1")
        archive.writestr("out/a", "2")
    assert "twice" in refused(Place(find_repo(folder)).put, path, ["out"])


def test_a_file_that_is_larger_than_it_says(folder, put, notes, tmp_path):
    path = zipped(tmp_path / "files.zip", {"out/a": "x" * 1000})
    data = path.read_bytes()
    size = (1000).to_bytes(4, "little")
    assert data.count(size) == 2
    path.write_bytes(data.replace(size, (10).to_bytes(4, "little")))
    refused(Place(find_repo(folder)).put, path, ["out"])
    assert not (folder / "out").exists() and left_over(notes) == []


@pytest.mark.parametrize("damage", ["no zip", "cut", "content"])
def test_a_damaged_zip_replaces_nothing(folder, put, notes, tmp_path, damage):
    put({"out/a": "1"}, "out")
    path = zipped(tmp_path / "bad.zip", {"out/a": "x" * 1000, "out/b": os.urandom(1000).hex()})
    data = bytearray(path.read_bytes())
    if damage == "no zip":
        data = b"something else"
    elif damage == "cut":
        data = data[:-30]
    else:
        data[200] ^= 0xFF
    path.write_bytes(data)
    assert "damaged" in refused(Place(find_repo(folder)).put, path, ["out"])
    assert tree(folder / "out") == {"a": "1"} and left_over(notes) == []


def test_no_room_replaces_nothing(folder, put, notes, monkeypatch):
    usage = shutil.disk_usage(folder)._replace(free=1)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage)
    assert "no room" in refused(put, {"out/a": "12"}, "out")
    assert not (folder / "out").exists() and left_over(notes) == []


@pytest.mark.skipif(WINDOWS, reason="Windows has no such modes")
def test_the_modes_of_files(folder, put):
    put({"out/run": "x", "out/a": "x"}, "out", modes={"out/run": 0o755})
    assert os.access(folder / "out/run", os.X_OK) and not os.access(folder / "out/a", os.X_OK)


def test_long_paths(folder, put):
    """Over the 260 characters that Windows takes without more ado."""
    name = "out/" + "/".join(["a folder with a name of 40 characters ..x"] * 8) + "/a"
    put({name: "1"}, "out")
    put({name: "2"}, "out")
    with open(files._below(files._long(folder), name)) as file:
        assert file.read() == "2"
    put({}, "out")


# What goes wrong


def test_read_only_files_are_replaced(folder, put, notes):
    put({"out/a": "1", "out/deep/b": "2"}, "out")
    for path in (folder / "out/a", folder / "out/deep/b"):
        path.chmod(stat.S_IREAD)
    if not WINDOWS:
        (folder / "out/deep").chmod(0o500)
    put({"out/a": "3"}, "out")
    assert tree(folder / "out") == {"a": "3"} and left_over(notes) == [] and put.told == []


@pytest.mark.skipif(not WINDOWS, reason="only Windows keeps a file that is in use")
@pytest.mark.parametrize("name", ["a", "deep/b"])
def test_a_file_in_use_leaves_the_old_ones(folder, put, notes, monkeypatch, name):
    monkeypatch.setattr(files, "PAUSE", 0)
    put({"one.log": "1", "out/a": "1", "out/deep/b": "2"}, "one.log", "out")
    before = tree(folder)
    with open(folder / "out" / name):
        said = refused(put, {"one.log": "new", "out/a": "new"}, "one.log", "out")
    assert "'out'" in said and "using it" in said
    assert tree(folder) == before and left_over(notes) == []
    put({"one.log": "new", "out/a": "new"}, "one.log", "out")
    assert (folder / "one.log").read_text() == "new"


def test_a_change_at_the_last_moment_is_kept(folder, put, notes, monkeypatch):
    put({"out/a": "1"}, "out")
    original = Place._move

    def move(place, work, targets):
        write(folder, {"out/a": "mine, just now"})
        original(place, work, targets)

    monkeypatch.setattr(Place, "_move", move)
    assert "just now" in refused(put, {"out/a": "2"}, "out")
    assert tree(folder / "out") == {"a": "mine, just now"} and left_over(notes) == []


def test_a_file_that_appears_at_the_last_moment_is_kept(folder, put, notes, monkeypatch):
    original = Place._move

    def move(place, work, targets):
        write(folder, {"out": "mine, just now"})
        original(place, work, targets)

    monkeypatch.setattr(Place, "_move", move)
    assert "just now" in refused(put, {"out": "2"}, "out")
    assert (folder / "out").read_text() == "mine, just now" and left_over(notes) == []


class Cut(BaseException):
    """The process or the whole PC ends here."""


class Steps:
    """Counts what changes the disk, and raises before or after one of these calls."""

    def __init__(self, monkeypatch, stop_at, error):
        self.count, self.stop_at, self.error = 0, stop_at, error
        for owner, name in (
            (os, "rename"), (os, "replace"), (os, "mkdir"), (os, "unlink"),
            (shutil, "rmtree"), (files, "_unpack"),
        ):  # fmt: skip
            monkeypatch.setattr(owner, name, self._wrap(getattr(owner, name)))

    def _wrap(self, call):
        def step(*args, **options):
            self._reach()
            result = call(*args, **options)
            self._reach()
            return result

        return step

    def _reach(self):
        self.count += 1
        if self.count == self.stop_at:
            raise self.error


OLD = {"out/a": "1", "out/deep/b": "2", "one.log": "3"}
NEW = {"out/a": "new", "out/c": "4", "one.log": "5", "src/app/x": "6"}
ASKED = ("out", "one.log", "src/app")


def state_of(folder):
    """Which files there are at the paths."""
    found = tree(folder)
    return {
        name: text
        for name, text in found.items()
        if text is not None and f"{name}/".startswith(tuple(f"{path}/" for path in ASKED))
    }


def each_step(put, folder, notes, error, whole=None):
    """Yields after each place where it can be stopped, with a fresh start each time."""
    number = 0
    while True:
        number += 1
        for path in ("out", "src/app"):
            shutil.rmtree(folder / path, ignore_errors=True)
        (folder / "one.log").unlink(missing_ok=True)
        shutil.rmtree(notes, ignore_errors=True)
        put(OLD, "out", "one.log")
        put.told.clear()
        with pytest.MonkeyPatch.context() as patch:
            if whole:
                whole(patch)
            steps = Steps(patch, number, error)
            try:
                put(NEW, *ASKED)
            except type(error):
                pass
            except FilesError as other:
                assert isinstance(error, OSError), other
            if steps.count < number:
                assert number > 20  # or it was not stopped at all
                return
        yield number


@pytest.mark.parametrize("error", [KeyboardInterrupt(), OSError(28, "No space left on device")])
def test_whatever_stops_it_the_old_or_the_new_files_are_there(folder, put, notes, error):
    for number in each_step(put, folder, notes, error):
        state = state_of(folder)
        assert state in (OLD, NEW), number
        put(NEW, *ASKED)  # and nothing is taken for a change of the person
        assert state_of(folder) == NEW and left_over(notes) == [], number


def test_a_power_cut_at_any_moment(folder, put, notes):
    """Nothing is cleaned up then. The next call puts back what was there, or finishes."""

    def dead(patch):
        patch.setattr(Place, "_undo", lambda *_: None)

    for number in each_step(put, folder, notes, Cut(), dead):
        Place(find_repo(folder)).check(["another"])
        assert state_of(folder) in (OLD, NEW), number
        assert left_over(notes) == [], number
        put(NEW, *ASKED)
        assert state_of(folder) == NEW, number


def test_a_second_ctrl_c_while_it_is_undone(folder, put, notes):
    """The first one comes when the old files have been moved away."""
    put(OLD, "out", "one.log")
    for stop_at in range(1, 12):
        put.told.clear()
        with pytest.MonkeyPatch.context() as patch:
            original = Place._undo

            def undo(place, work, error, patch=patch, stop_at=stop_at, original=original):
                Steps(patch, stop_at, KeyboardInterrupt())
                original(place, work, error)

            def save(work, plan, state, original=Place._save):
                if state == files.PLACED:
                    raise KeyboardInterrupt
                original(work, plan, state)

            patch.setattr(Place, "_undo", undo)
            patch.setattr(Place, "_save", staticmethod(save))
            with pytest.raises(KeyboardInterrupt):
                put(NEW, *ASKED)
        if left_over(notes):
            assert str(notes) in put.told[0]
        Place(find_repo(folder)).check(["another"])
        assert state_of(folder) == OLD and left_over(notes) == []


def test_a_second_ctrl_c_when_the_new_files_are_in_place(folder, put, notes):
    """The first one comes just after that is saved, and the second at any moment after it."""
    said = 0
    for stop_at in range(1, 200):
        put(OLD, "out", "one.log", replace=True)
        put.told.clear()
        with pytest.MonkeyPatch.context() as patch:
            original = Place._undo
            steps = []

            def undo(
                place, work, error, patch=patch, stop_at=stop_at, original=original, steps=steps
            ):
                steps.append(Steps(patch, stop_at, KeyboardInterrupt()))
                original(place, work, error)

            def save(work, plan, state, original=Place._save):
                original(work, plan, state)
                if state == files.PLACED:
                    raise KeyboardInterrupt

            patch.setattr(Place, "_undo", undo)
            patch.setattr(Place, "_save", staticmethod(save))
            with pytest.raises(KeyboardInterrupt):
                put(NEW, *ASKED)
        assert state_of(folder) == NEW
        if steps[0].count < stop_at:
            assert put.told == []  # as all was done
            break
        [text] = put.told
        assert "new files are in place" in text and "before" not in text, stop_at
        said += 1
        put.told.clear()
        Place(find_repo(folder), notice=put.told.append).check(["another"])
        assert put.told == [] and state_of(folder) == NEW and left_over(notes) == []
    assert said > 5


def cut_after_moving(folder, put):
    """The power goes when everything is in place, and this is not written down yet."""

    def save(work, plan, state, original=Place._save):
        if state == files.PLACED:
            raise Cut
        original(work, plan, state)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Place, "_undo", lambda *_: None)
        patch.setattr(Place, "_save", staticmethod(save))
        with pytest.raises(Cut):
            put(NEW, *ASKED)
    assert state_of(folder) == NEW


def test_work_after_a_power_cut_is_not_lost(folder, put, notes):
    """Neither what was there before, nor what was done since."""
    put(OLD, "out", "one.log")
    cut_after_moving(folder, put)
    write(folder, {"out/a": "mine, since then", "src/app/mine": "too"})
    for _ in range(2):  # it is said each time
        put.told.clear()
        place = Place(find_repo(folder), notice=put.told.append)
        place.check(["another"])
        [said] = put.told
        [name] = left_over(notes)
        where = notes / name / "old" / "0"
        assert "'out'" in said and str(where) in said
        assert tree(where) == {"a": "1", "deep": None, "deep/b": "2"}
        state = state_of(folder)
        assert state["out/a"] == "mine, since then" and state["src/app/mine"] == "too"
        assert state["one.log"] == "3"  # which nobody had changed
    assert "--replace" in refused(put, NEW, *ASKED)


def test_a_damaged_plan_deletes_nothing(folder, put, notes):
    put(OLD, "out", "one.log")
    cut_after_moving(folder, put)
    [name] = left_over(notes)
    for damaged in ("", "{", "[]", '{"state": "moving"}', '{"state": 5, "paths": 5}'):
        (notes / name / "plan.json").write_text(damaged)
        put.told.clear()
        Place(find_repo(folder), notice=put.told.append).check(["another"])
        assert name in put.told[0]
        assert (notes / name / "old/0/a").read_text() == "1", damaged


def test_trouble_while_it_is_undone_says_where_the_files_are(folder, put, notes, monkeypatch):
    put(OLD, "out", "one.log")
    original, moved = os.rename, []

    def rename(source, target):
        # When out is away, and the new one is there.
        if len(moved) >= 2 and not source.endswith("plan.json"):
            raise OSError(5, "Input/output error")
        moved.append(source)
        original(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(os, "rename", rename)
        said = refused(put, NEW, *ASKED)
    [name] = left_over(notes)
    old = notes / name / "old" / "0"
    assert str(old) in said and "\\\\?\\" not in said
    # As the person was told where it is, it is theirs from now on.
    Place(find_repo(folder), notice=put.told.append).check(["another"])
    assert str(old) in put.told[0] and tree(old) == {"a": "1", "deep": None, "deep/b": "2"}


@pytest.mark.parametrize("gone", ["old/0", "old"])
def test_what_was_left_never_undoes_a_later_get(folder, put, notes, gone):
    put(OLD, "out", "one.log")
    cut_after_moving(folder, put)
    write(folder, {"out/a": "mine, since then"})
    put(NEW, *ASKED, replace=True)  # the same build once more
    assert state_of(folder) == NEW
    [name] = left_over(notes)
    old = notes / name / "old" / "0"
    for _ in range(2):
        put.told.clear()
        Place(find_repo(folder), notice=put.told.append).check(["another"])
        assert state_of(folder) == NEW
        assert str(old) in put.told[0] and (old / "a").read_text() == "1"
    shutil.rmtree(notes / name / gone)  # by the person, and then there is nothing more to say
    put.told.clear()
    Place(find_repo(folder), notice=put.told.append).check(["another"])
    assert put.told == [] and left_over(notes) == [] and state_of(folder) == NEW


def test_nothing_new_is_put_before_the_last_one_is_settled(folder, put, notes, monkeypatch):
    """Or it would be undone later, in place of the one that was broken off."""
    put(OLD, "out", "one.log")
    cut_after_moving(folder, put)
    original = os.unlink

    def unlink(path, *args, **options):
        if str(path).endswith("plan.json"):
            raise OSError(5, "Input/output error")
        original(path, *args, **options)

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", unlink)
        assert "broken off" in refused(put, {"another": "x"}, "another")
    Place(find_repo(folder)).check(["another"])
    assert state_of(folder) == OLD and left_over(notes) == []


def fill_disk(patch, and_then=lambda: None):
    """Nothing can be written from when the files have been moved."""
    original = files._write_json

    def write_json(path, value):
        if value.get("state") != files.MOVING:
            and_then()
            raise OSError(28, "No space left on device")
        original(path, value)

    patch.setattr(files, "_write_json", write_json)


def test_a_full_disk_says_that_all_is_as_before(folder, put, notes, monkeypatch):
    put(OLD, "out", "one.log")
    with monkeypatch.context() as patch:
        fill_disk(patch)
        said = refused(put, NEW, *ASKED)
    assert "No space left" in said and "is in place" in said and "ree some space" in said
    assert str(notes) not in said
    assert state_of(folder) == OLD and left_over(notes) == []
    put(NEW, *ASKED)
    assert state_of(folder) == NEW


def test_a_full_disk_when_something_has_to_stay(folder, put, notes, monkeypatch):
    """That it stays is remembered without writing anything, and the new files make room."""
    put(OLD, "out", "one.log")
    with monkeypatch.context() as patch:
        fill_disk(patch, lambda: write(folder, {"out/a": "mine, just now"}))
        said = refused(put, NEW, *ASKED)
        [name] = left_over(notes)
        old = notes / name / "old" / "0"
        assert "No space left" in said and str(old) in said and "may be" not in said
        assert not (notes / name / "new").exists()
        Place(find_repo(folder), notice=put.told.append).check(["another"])
    assert len(put.told) == 1 and str(old) in put.told[0]
    assert tree(old) == {"a": "1", "deep": None, "deep/b": "2"}
    assert (folder / "out/a").read_text() == "mine, just now"
    assert (folder / "one.log").read_text() == "3"


def test_only_what_is_still_there_is_named(folder, put, notes):
    put(OLD, "out", "one.log")
    cut_after_moving(folder, put)
    write(folder, {"out/a": "mine", "one.log": "mine"})

    def told():
        put.told.clear()
        Place(find_repo(folder), notice=put.told.append).check(["another"])
        return put.told

    assert len(told()) == 2 and len(told()) == 2
    [name] = left_over(notes)
    old = notes / name / "old"
    shutil.rmtree(folder / "out")
    (old / "0").rename(folder / "out")  # the person moves it back
    [said] = told()
    assert "'one.log'" in said and str(old / "1") in said
    (old / "1").unlink()
    (old / "1" / "empty").mkdir(parents=True)
    assert told() == [] and left_over(notes) == []
    assert (folder / "out/a").read_text() == "1"


def files_first(folder):
    """shutil.rmtree as it goes on Linux: what is in a folder before the folders in it."""
    entries = sorted(Path(folder).iterdir(), key=Path.is_dir)
    for entry in entries:
        if entry.is_dir():
            files_first(entry)
        else:
            os.unlink(entry)
    os.rmdir(folder)


@pytest.mark.parametrize("undone", [False, True])
def test_a_clean_up_that_is_cut_off_leaves_no_message(folder, put, notes, undone):
    """The plan goes last, as without it nobody knows what the rest is."""
    for stop_at in range(1, 20):
        put(OLD, "out", "one.log", replace=True)
        if undone:
            cut_after_moving(folder, put)
        deleted = []
        with pytest.MonkeyPatch.context() as patch:

            def cut(path, *args, original=os.unlink, deleted=deleted, stop_at=stop_at, **options):
                deleted.append(path)
                if len(deleted) == stop_at:
                    raise Cut
                original(path, *args, **options)

            patch.setattr(os, "unlink", cut)
            patch.setattr(shutil, "rmtree", files_first)
            patch.setattr(Place, "_undo", lambda *_: None)
            try:
                if undone:
                    Place(find_repo(folder)).check(["another"])
                else:
                    put(NEW, *ASKED)
            except Cut:
                pass
        put.told.clear()
        Place(find_repo(folder), notice=put.told.append).check(["another"])
        assert put.told == [] and left_over(notes) == [], stop_at
        assert state_of(folder) in (OLD, NEW)
        if len(deleted) < stop_at:
            break
    assert stop_at > 3


def test_trouble_with_the_notes_takes_nothing_away(folder, put, notes, monkeypatch):
    def fail(place, plan):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(Place, "_note_files", fail)
        put(OLD, "out", "one.log")
    assert state_of(folder) == OLD and "in place" in put.told[0]
    put({"out/a": "2"}, "out")  # which notes them first
    assert (folder / "out/a").read_text() == "2" and left_over(notes) == []


def test_another_client_at_the_same_time(folder, put, monkeypatch):
    monkeypatch.setattr(files, "LOCK_TRIES", 2)
    monkeypatch.setattr(files, "PAUSE", 0)
    code = (
        "import sys; from pathlib import Path; from localmason.client import files\n"
        "with files._locked(files.find_repo(Path(sys.argv[1]))): print('held', flush=True); input()"
    )
    other = subprocess.Popen(
        [sys.executable, "-c", code, str(folder)], stdin=subprocess.PIPE, stdout=subprocess.PIPE
    )
    try:
        assert other.stdout.readline().strip() == b"held"
        assert "another localmason" in refused(put, {"out/a": "1"}, "out")
    finally:
        other.kill()
        other.communicate()
    monkeypatch.setattr(files, "LOCK_TRIES", 600)
    monkeypatch.setattr(files, "PAUSE", 0.05)
    put({"out/a": "1"}, "out")  # as the lock went with the other process


# Notes


def test_builds_that_were_sent_are_noted(folder, notes):
    repo = find_repo(folder / "src")
    assert repo.top.samefile(folder) and sent_paths(repo, URL, 42, **BUILD) is None
    note_build(repo, URL, 42, **BUILD, paths=["old"])
    note_build(repo, URL, 42, **BUILD, paths=["out", "one.log"])
    for url in (URL, "HTTP://Server:8090/"):
        assert sent_paths(repo, url, 42, **BUILD) == ["out", "one.log"]
    assert sent_paths(repo, URL, 43, **BUILD) is None
    assert sent_paths(repo, "http://other:8090", 42, **BUILD) is None
    assert len(json.loads((notes / "builds.json").read_text())["builds"]) == 1


def test_a_number_that_a_new_database_uses_again(folder):
    repo = find_repo(folder)
    note_build(repo, URL, 1, **BUILD, paths=["out"])
    assert sent_paths(repo, URL, 1, project="other", tree=BUILD["tree"]) is None
    assert sent_paths(repo, URL, 1, project="example", tree="b" * 40) is None
    assert sent_paths(repo, URL, 1, project="example", tree=None) is None


def test_the_last_500_builds_are_noted(folder, notes):
    repo = find_repo(folder)
    note_build(repo, URL, 1, **BUILD, paths=["out"])
    path = notes / "builds.json"
    [note] = json.loads(path.read_text())["builds"]
    path.write_text(json.dumps({"builds": [note | {"id": n} for n in range(1, 501)]}))
    note_build(repo, URL, 501, **BUILD, paths=["out"])
    known = [n for n in (1, 2, 501) if sent_paths(repo, URL, n, **BUILD)]
    assert known == [2, 501]


@pytest.mark.parametrize(
    "damaged",
    [
        "", "[", "[]", '{"files": 5, "builds": 5}', "\0" * 100,
        '{"files": {"out/a": 5}, "builds": [["http://server:8090", 1], 5, {"id": 1}]}',
    ],
)  # fmt: skip
def test_damaged_notes_make_it_more_careful(folder, put, notes, damaged):
    put({"out/a": "1"}, "out")
    for name in ("files.json", "builds.json"):
        (notes / name).write_text(damaged)
    assert sent_paths(find_repo(folder), URL, 1, **BUILD) is None
    assert "--replace" in refused(put, {"out/a": "2"}, "out")
    note_build(find_repo(folder), URL, 1, **BUILD, paths=["out"])
    assert sent_paths(find_repo(folder), URL, 1, **BUILD) == ["out"]


def test_a_folder_without_a_repository(tmp_path, no_developer_settings):
    for folder in (tmp_path, tmp_path / "missing"):
        refused(find_repo, folder)


# --to


def test_files_go_into_a_new_folder(tmp_path):
    path = zipped(tmp_path / "files.zip", {"src/app/a": "1", "src/app/deep/b": "2", "c": "3"})
    new = tmp_path / "parent" / "new"
    place = NewFolder(new)
    place.check(["src/app", "c", "empty/one"])
    assert not new.exists()
    assert place.put(path, ["src/app", "c", "empty/one"]) == 3
    assert {name for name, text in tree(new).items() if text} == {
        "src/app/a", "src/app/deep/b", "c",
    }  # fmt: skip
    assert (new / "empty/one").is_dir()
    assert sorted(os.listdir(new)) == ["c", "empty", "src"]


def test_to_must_be_new_or_empty(tmp_path):
    path = zipped(tmp_path / "files.zip", {"a": "1"})
    write(tmp_path, {"full/mine": "1", "file": "1"})
    (tmp_path / "empty").mkdir()
    for name in ("full", "file", "file/below"):
        place = NewFolder(tmp_path / name)
        before = tree(tmp_path)
        refused(place.check, ["a"])
        refused(place.put, path, ["a"])
        assert tree(tmp_path) == before
    NewFolder(tmp_path / "empty").put(path, ["a"])
    assert tree(tmp_path / "empty") == {"a": "1"}


def test_the_current_folder(tmp_path, monkeypatch):
    path = zipped(tmp_path / "files.zip", {"a": "1"})
    (tmp_path / "here").mkdir()
    monkeypatch.chdir(tmp_path / "here")
    NewFolder(Path(".")).put(path, ["a"])
    assert tree(tmp_path / "here") == {"a": "1"}


@pytest.mark.parametrize("name", ["new", "some/new/folder", "./new", "here/../new"])
def test_a_folder_as_it_is_typed(tmp_path, monkeypatch, name):
    """Also where paths are not made long, and so not absolute either."""
    path = zipped(tmp_path / "files.zip", {"out/a": "1"})
    (tmp_path / "work").mkdir()
    monkeypatch.chdir(tmp_path / "work")
    monkeypatch.setattr(files, "_long", str)
    place = NewFolder(Path(name))
    place.check(["out"])
    place.put(path, ["out"])
    assert (tmp_path / "work" / name.replace("here/../", "") / "out/a").read_text() == "1"


def test_what_a_killed_client_left_in_the_folder_is_named(tmp_path, monkeypatch):
    path = zipped(tmp_path / "files.zip", {"a": "1"})
    new = tmp_path / "new"

    def cut(*args):
        raise Cut

    with monkeypatch.context() as patch:
        patch.setattr(files, "_unpack", cut)
        patch.setattr(NewFolder, "_clean_up", lambda *_: None)
        with pytest.raises(Cut):
            NewFolder(new).put(path, ["a"])
    [name] = os.listdir(new)
    said = refused(NewFolder(new).check, ["a"])
    assert "not empty" in said and name in said and "no other get is running" in said
    write(new, {"mine": "x"})
    assert name in refused(NewFolder(new).check, ["a"])


@pytest.mark.parametrize("error", [KeyboardInterrupt(), OSError(28, "No space left on device")])
@pytest.mark.parametrize("exists", [False, True])
def test_a_new_folder_is_left_as_it_was(tmp_path, error, exists):
    path = zipped(tmp_path / "files.zip", {"a": "1", "b/c": "2"})
    new = tmp_path / "new"
    stopped = 0
    for number in range(1, 100):
        shutil.rmtree(new, ignore_errors=True)
        if exists:
            new.mkdir()
        with pytest.MonkeyPatch.context() as patch:
            steps = Steps(patch, number, error)
            try:
                NewFolder(new).put(path, ["a", "b"])
            except (KeyboardInterrupt, FilesError):
                stopped += 1
                whole = tree(new) if new.exists() else {}
                files_there = {name: text for name, text in whole.items() if text is not None}
                # Only the deletion of its own empty folder comes after all is in place.
                assert files_there in ({}, {"a": "1", "b/c": "2"}), number
        if steps.count < number:
            break
    assert stopped > 8 and tree(new) == {"a": "1", "b": None, "b/c": "2"}

import logging
import os
import subprocess

import pytest

from localmason.server import workspace
from localmason.server.workspace import Folders, delete, over_limit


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


def test_delete_removes_links_and_not_what_they_lead_to(tmp_path, outside):
    folder = tmp_path / "7"
    (folder / "a" / "b").mkdir(parents=True)
    link(folder / "a" / "link", outside)
    assert delete(folder)
    assert not folder.exists() and (outside / "keep").exists()


def test_delete_of_a_link_itself(tmp_path, outside):
    path = tmp_path / "7"
    link(path, outside)
    assert delete(path)
    assert not os.path.lexists(path) and (outside / "keep").exists()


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
    def refuse(*args, **kwargs):
        raise PermissionError("held by something")

    monkeypatch.setattr(workspace.shutil, "rmtree", refuse)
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


def test_links_do_not_count_as_what_they_lead_to(tmp_path, outside):
    (outside / "large").write_bytes(os.urandom(200_000))
    folder = tmp_path / "1"
    folder.mkdir()
    link(folder / "link", outside)
    assert not over_limit([folder], 100_000, never)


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

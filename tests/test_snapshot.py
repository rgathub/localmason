"""Real repositories in temporary folders, with none of the developer's Git settings."""

import io
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_source import git

from localmason import gittree, source
from localmason.client.snapshot import _Git, _untracked, take_snapshot
from localmason.source import SourceError, read_zip, tree_id

LFS_POINTER = (
    b"version https://git-lfs.github.com/spec/v1\n"
    b"oid sha256:4d7a214614ab2935c943f9e0ff69d22eadbb8f32b1258daaa5e2ca24d17e2393\n"
    b"size 12345\n"
)


@pytest.fixture(autouse=True)
def no_developer_settings(tmp_path, monkeypatch):
    for name in list(os.environ):
        if name.upper().startswith("GIT_"):
            monkeypatch.delenv(name)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))


@pytest.fixture(autouse=True)
def temp(tmp_path, monkeypatch):
    """Where temporary folders are made, so that any left behind can be seen."""
    folder = tmp_path / "temp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    yield folder
    assert list(folder.iterdir()) == []


@pytest.fixture
def out(tmp_path):
    return tmp_path / "snapshot.zip"


def write(repo, files):
    for name, data in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.encode() if isinstance(data, str) else data)


def init(folder):
    folder.mkdir(parents=True, exist_ok=True)
    git(folder, "init", "--quiet", "--initial-branch=main")
    git(folder, "config", "user.name", "Test")
    git(folder, "config", "user.email", "test@example.invalid")
    return folder


def commit_all(repo):
    git(repo, "add", "-A")
    git(repo, "commit", "--quiet", "-m", "files")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    repo = init(tmp_path / "repo")
    write(repo, {".gitignore": "*.log\n", "a.txt": "one\n", "src/b.txt": "two\n"})
    commit_all(repo)
    return repo


def everything(folder):
    """Every file under a folder, the Git folder included."""
    return {
        path.relative_to(folder).as_posix(): path.read_bytes()
        for path in folder.rglob("*")
        if path.is_file()
    }


def paths(snapshot):
    return [entry.path for entry in read_zip(snapshot.zip_path)]


def contents(snapshot):
    return {entry.path: entry.data for entry in read_zip(snapshot.zip_path)}


def committed_tree(repo):
    commit_all(repo)
    return git(repo, "rev-parse", "HEAD^{tree}")


def refused(folder, out, message, **options):
    with pytest.raises(SourceError, match=message) as caught:
        take_snapshot(folder, out, **options)
    assert not out.exists()
    return str(caught.value)


# The fingerprint is that of the later commit


def change_everything(repo):
    write(repo, {"a.txt": "changed\n", "new/c.txt": "new\n", "debug.log": "ignored\n"})
    (repo / "src/b.txt").unlink()


def test_the_tree_is_that_of_the_commit(repo, out):
    change_everything(repo)
    head = git(repo, "rev-parse", "HEAD")
    snapshot = take_snapshot(repo, out)
    assert paths(snapshot) == [".gitignore", "a.txt", "new/c.txt"]
    assert snapshot.zip_path == out
    assert snapshot.head == head
    assert snapshot.dirty
    assert snapshot.files == 3
    assert snapshot.size == out.stat().st_size
    assert snapshot.untracked == ["new/c.txt"]
    assert snapshot.skipped == []
    assert tree_id(read_zip(out)) == snapshot.tree
    assert committed_tree(repo) == snapshot.tree


def test_an_unchanged_folder_is_not_dirty(repo, out):
    snapshot = take_snapshot(repo, out)
    assert not snapshot.dirty
    assert snapshot.tree == git(repo, "rev-parse", "HEAD^{tree}")
    assert snapshot.untracked == []


CRLF_FILES = {"a.txt": b"one\r\nthree\r\n", "crlf.txt": b"x\r\ny\r\n", "lf.txt": b"x\ny\n"}


@pytest.mark.parametrize("how", ["autocrlf", "attributes"])
def test_windows_line_endings_give_the_tree_of_the_commit(repo, out, how):
    if how == "autocrlf":
        git(repo, "config", "core.autocrlf", "true")
    else:
        write(repo, {".gitattributes": "* text=auto\n"})
    write(repo, CRLF_FILES)
    snapshot = take_snapshot(repo, out)
    assert contents(snapshot)["a.txt"] == b"one\nthree\n"
    assert contents(snapshot)["crlf.txt"] == b"x\ny\n"
    assert committed_tree(repo) == snapshot.tree


def test_the_users_own_configuration_is_used(repo, out, tmp_path, monkeypatch):
    ignore = tmp_path / "ignore"
    ignore.write_text("*.mine\n")
    settings = tmp_path / "gitconfig"
    settings.write_text(f"[core]\n\tautocrlf = true\n\texcludesFile = {ignore.as_posix()}\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(settings))
    write(repo, {"c.txt": b"x\r\n", "secret.mine": "x"})
    snapshot = take_snapshot(repo, out)
    assert snapshot.untracked == ["c.txt"]
    assert contents(snapshot)["c.txt"] == b"x\n"


def test_staged_intent_to_add_and_deleted_files_match_git_add_all(repo, out):
    write(repo, {"staged.txt": "staged\n", "gone.txt": "gone\n", "intent.txt": "intent\n"})
    write(repo, {"intent-gone.txt": "x\n", "a.txt": "staged change\n"})
    git(repo, "add", "staged.txt", "gone.txt", "a.txt")
    git(repo, "add", "--intent-to-add", "intent.txt", "intent-gone.txt")
    git(repo, "rm", "--quiet", "--cached", "src/b.txt")  # still on disk, so added again
    (repo / "gone.txt").unlink()
    (repo / "intent-gone.txt").unlink()
    write(repo, {"a.txt": "changed again\n"})
    snapshot = take_snapshot(repo, out)
    assert paths(snapshot) == [".gitignore", "a.txt", "intent.txt", "src/b.txt", "staged.txt"]
    assert contents(snapshot)["a.txt"] == b"changed again\n"
    assert snapshot.untracked == ["src/b.txt"]
    assert committed_tree(repo) == snapshot.tree


def test_a_file_changed_in_the_same_instant_as_the_index_is_noticed(repo, out):
    """Git compares the contents of a file that is no older than the index, so the copy of the
    index must keep its time."""
    git(repo, "config", "core.trustctime", "false")
    instant = (1_700_000_000, 1_700_000_000)
    os.utime(repo / "a.txt", instant)
    git(repo, "update-index", "--refresh")
    (repo / "a.txt").write_bytes(b"two\n")  # the same size as "one\n"
    os.utime(repo / "a.txt", instant)
    os.utime(repo / ".git/index", instant)
    assert contents(take_snapshot(repo, out))["a.txt"] == b"two\n"


def test_modes_and_links_are_kept(repo, out):
    git(repo, "config", "core.symlinks", "false")
    git(repo, "config", "core.filemode", "false")
    blob = git(repo, "hash-object", "-w", "--stdin", stdin=b"a.txt")
    git(repo, "update-index", "--add", "--cacheinfo", f"120000,{blob},link")
    git(repo, "update-index", "--chmod=+x", "a.txt")
    write(repo, {"link": "a.txt"})
    snapshot = take_snapshot(repo, out)
    modes = {entry.path: entry.mode for entry in read_zip(out)}
    assert (modes["link"], modes["a.txt"]) == ("120000", "100755")
    assert committed_tree(repo) == snapshot.tree


def test_a_real_symbolic_link(repo, out, tmp_path):
    try:
        os.symlink("a.txt", repo / "link")
    except OSError as error:
        pytest.skip(f"this account may not create symbolic links: {error}")
    git(repo, "config", "core.symlinks", "true")
    snapshot = take_snapshot(repo, out)
    assert {entry.path: entry.mode for entry in read_zip(out)}["link"] == "120000"
    assert committed_tree(repo) == snapshot.tree


def test_names_with_spaces_and_pathspec_characters(repo, out):
    write(repo, {"a b.txt": "1", "[a].txt": "2", "-x": "3", "n\u00e4me \u65e5.txt": "4"})
    if os.name != "nt":
        write(repo, {":(top)": "5", "*": "6", "a\nb": "7"})
    snapshot = take_snapshot(repo, out)
    assert committed_tree(repo) == snapshot.tree


def test_a_replaced_object_does_not_change_what_is_sent(repo, out):
    old = git(repo, "rev-parse", "HEAD:a.txt")
    new = git(repo, "hash-object", "-w", "--stdin", stdin=b"replacement\n")
    git(repo, "replace", old, new)
    snapshot = take_snapshot(repo, out)
    assert contents(snapshot)["a.txt"] == b"one\n"
    assert tree_id(read_zip(out)) == snapshot.tree


# The repository is not touched


def test_the_repository_is_not_changed(repo, out):
    write(repo, {"staged.txt": "staged\n"})
    git(repo, "add", "staged.txt")
    change_everything(repo)
    status = git(repo, "--no-optional-locks", "status", "--porcelain")
    count = git(repo, "count-objects", "-v")
    before = everything(repo)
    take_snapshot(repo, out)
    assert everything(repo) == before  # the index and every object among them
    assert git(repo, "--no-optional-locks", "status", "--porcelain") == status
    assert git(repo, "count-objects", "-v") == count


def test_a_split_index_is_not_changed(repo, out):
    git(repo, "config", "core.splitIndex", "true")
    git(repo, "update-index", "--split-index")
    change_everything(repo)
    before = everything(repo)
    assert any(name.startswith(".git/sharedindex.") for name in before)
    snapshot = take_snapshot(repo, out)
    assert everything(repo) == before
    assert committed_tree(repo) == snapshot.tree


def test_hooks_do_not_run(repo, out):
    hook = repo / ".git/hooks/post-index-change"
    write(repo, {".git/hooks/post-index-change": "#!/bin/sh\necho ran >> .git/ran\n"})
    hook.chmod(0o755)
    write(repo, {"new.txt": "x"})
    take_snapshot(repo, out)
    assert not (repo / ".git/ran").exists()
    git(repo, "add", "new.txt")
    assert (repo / ".git/ran").exists()  # it is a hook that Git would have run


def test_inherited_variables_do_not_point_git_elsewhere(repo, out, tmp_path, monkeypatch):
    write(repo, {"new.txt": "x"})
    elsewhere = str(tmp_path / "elsewhere")
    for name in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_NAMESPACE",
    ):
        monkeypatch.setenv(name, elsewhere)
    monkeypatch.setenv("GIT_GLOB_PATHSPECS", "1")
    assert take_snapshot(repo, out).untracked == ["new.txt"]
    assert not Path(elsewhere).exists()


def test_an_inherited_git_config_does_not_hide_the_lfs_filter(repo, out, monkeypatch):
    git(repo, "config", "filter.lfs.clean", "echo ran >> .git/ran; exit 1")
    git(repo, "config", "filter.lfs.required", "true")
    write(repo, {".gitattributes": "*.bin filter=lfs\n", "big.bin": "payload"})
    monkeypatch.setenv("GIT_CONFIG", os.devnull)  # "git config" would read only this
    refused(repo, out, "Git LFS is not supported")
    assert not (repo / ".git/ran").exists()


def test_an_inherited_attribute_source_is_not_used(repo, out, monkeypatch):
    write(repo, {".gitattributes": "* text=auto\n", "crlf.txt": b"x\r\n"})
    monkeypatch.setenv("GIT_ATTR_SOURCE", "HEAD")  # which has no .gitattributes
    assert contents(take_snapshot(repo, out))["crlf.txt"] == b"x\n"


# Untracked files are added in batches


def test_batches_give_the_tree_of_git_add_all(repo, out, monkeypatch):
    """Line endings, executable bits and links, with the attributes in a later batch."""
    monkeypatch.setattr("localmason.client.snapshot.ADD_BATCH", 2)
    git(repo, "config", "core.autocrlf", "true")
    write(repo, {f"many/{n}.txt": f"{n}\r\n" for n in range(5)})
    write(repo, {"many/.gitattributes": "keep.txt -text\n", "many/keep.txt": b"k\r\n"})
    write(repo, {"run.sh": "#!/bin/sh\n"})
    (repo / "run.sh").chmod(0o755)
    linked = os.name != "nt"
    if linked:
        os.symlink("run.sh", repo / "link")
    sizes = []
    real_run = _Git.run

    def counting(self, *args, **kwargs):
        for arg in args:
            if arg.startswith("--pathspec-from-file="):
                sizes.append(Path(arg.split("=", 1)[1]).read_bytes().count(b"\0"))
        return real_run(self, *args, **kwargs)

    monkeypatch.setattr(_Git, "run", counting)
    snapshot = take_snapshot(repo, out)
    assert len(sizes) > 1 and max(sizes) == 2 and sum(sizes) == len(snapshot.untracked)
    assert contents(snapshot)["many/0.txt"] == b"0\n"
    assert contents(snapshot)["many/keep.txt"] == b"k\r\n"
    assert committed_tree(repo) == snapshot.tree


# These two are why the files go to "git add" and not to the faster "git update-index --stdin".


def test_a_folder_renamed_only_in_case_is_added_as_git_add_all_does(repo, out):
    probe = ["git", "config", "--bool", "core.ignorecase"]
    if subprocess.run(probe, cwd=repo, capture_output=True).stdout.strip() != b"true":
        pytest.skip("this file system is case-sensitive")
    (repo / "src").rename(repo / "Src")
    write(repo, {"Src/new.txt": "x"})
    snapshot = take_snapshot(repo, out)
    assert "src/new.txt" in paths(snapshot)
    assert committed_tree(repo) == snapshot.tree


def test_an_untracked_file_outside_a_sparse_checkout_is_refused(repo, out):
    git(repo, "sparse-checkout", "set", "--no-cone", "/a.txt")
    write(repo, {"src/new.txt": "x"})
    refused(repo, out, "sparse-checkout")


# Which files are sent


def test_tracked_only_leaves_out_untracked_files(repo, out):
    write(repo, {"a.txt": "changed\n", "new.txt": "x", ".env": "x", "nested/x": "x"})
    init(repo / "nested")
    snapshot = take_snapshot(repo, out, tracked_only=True)
    assert paths(snapshot) == [".gitignore", "a.txt", "src/b.txt"]
    assert contents(snapshot)["a.txt"] == b"changed\n"
    assert snapshot.untracked == []


def test_exclude_applies_to_untracked_files_only(repo, out):
    write(repo, {"tracked.csv": "1\n"})
    commit_all(repo)
    write(repo, {"tracked.csv": "2\n", "new.csv": "x", "src/deep.csv": "x", "kept.CSV": "x"})
    snapshot = take_snapshot(repo, out, exclude=["*.csv"])
    assert snapshot.untracked == ["kept.CSV"]
    assert contents(snapshot)["tracked.csv"] == b"2\n"


UNTRACKED = ["build/x", "src/build/x", "src/data/x.csv", "src/data/sub/y.csv", "other/build"]


@pytest.mark.parametrize(
    ("pattern", "left"),
    [
        ("build", ["src/data/sub/y.csv", "src/data/x.csv"]),
        ("build/", ["other/build", "src/build/x", "src/data/sub/y.csv", "src/data/x.csv"]),
        ("x", ["other/build", "src/data/sub/y.csv", "src/data/x.csv"]),
        ("src/data", ["build/x", "other/build", "src/build/x"]),
        ("/src/data/", ["build/x", "other/build", "src/build/x"]),
        ("src/data/*.csv", ["build/x", "other/build", "src/build/x", "src/data/sub/y.csv"]),
        ("data/x.csv", sorted(UNTRACKED)),  # not from the root
        ("Build", sorted(UNTRACKED)),  # the case differs
    ],
)
def test_exclude_patterns(repo, out, pattern, left):
    write(repo, dict.fromkeys(UNTRACKED, "x"))
    assert take_snapshot(repo, out, exclude=[pattern]).untracked == left


@pytest.mark.parametrize("pattern", ["**", "**/x", "src/**", "a**b"])
def test_a_double_star_is_refused_with_the_rules(repo, out, pattern):
    message = refused(repo, out, "not supported", exclude=["build", pattern])
    assert repr(pattern) in message
    assert 'without "/" matches a name in any folder' in message
    assert '"*" does not match "/"' in message


SECRETS = [
    ".env",
    ".env.local",
    ".ENV",
    "server.pem",
    "deploy/tls.KEY",
    "a.pfx",
    "a.p12",
    "vault.kdbx",
    "id_rsa",
    "id_rsa.pub",
    "id_ed25519",
    "id_ecdsa",
    "id_ecdsa_sk.pub",
    ".npmrc",
    "web/.NPMRC",
    ".netrc",
    "_netrc",
    ".pypirc",
    ".git-credentials",
    "sub/Credentials.json",
]
HARMLESS = [".env.example", ".env.sample", ".env.TEMPLATE", "env", "key.txt", "my_id_rsa"]


@pytest.mark.parametrize("name", SECRETS)
def test_an_untracked_secret_stops_the_snapshot(repo, out, name):
    write(repo, {name: "secret"})
    message = refused(repo, out, "secret")
    assert name in message
    assert "--exclude" in message and ".gitignore" in message and "--allow-secret" in message


def test_names_that_only_resemble_secrets_are_accepted(repo, out):
    write(repo, dict.fromkeys(HARMLESS, "x"))
    assert sorted(take_snapshot(repo, out).untracked) == sorted(HARMLESS)


def test_every_secret_is_named_at_once(repo, out):
    write(repo, {".env": "x", "deploy/server.pem": "x"})
    message = refused(repo, out, "secret")
    assert ".env" in message and "deploy/server.pem" in message


def test_allow_secret_takes_exact_paths(repo, out):
    write(repo, {"deploy/server.pem": "x"})
    refused(repo, out, "deploy/server.pem", allow_secret=["server.pem"])
    refused(repo, out, "deploy/server.pem", allow_secret=["deploy/*.pem"])
    snapshot = take_snapshot(repo, out, allow_secret=["deploy/server.pem"])
    assert snapshot.untracked == ["deploy/server.pem"]


@pytest.mark.skipif(os.name != "nt", reason="a backslash is part of a name outside Windows")
def test_allow_secret_takes_either_slash_on_windows(repo, out):
    write(repo, {"deploy/server.pem": "x"})
    snapshot = take_snapshot(repo, out, allow_secret=["deploy\\server.pem"])
    assert snapshot.untracked == ["deploy/server.pem"]


def test_excluding_or_ignoring_a_secret_clears_it(repo, out):
    write(repo, {".env": "x"})
    assert take_snapshot(repo, out, exclude=[".env"]).untracked == []
    write(repo, {".gitignore": "*.log\n.env\n"})
    assert take_snapshot(repo, out).untracked == []


@pytest.mark.parametrize("name", [".env", ".npmrc"])
def test_a_tracked_secret_is_sent(repo, out, name):
    write(repo, {name: "x"})
    git(repo, "add", name)
    assert name in paths(take_snapshot(repo, out))
    commit_all(repo)
    write(repo, {name: "changed"})
    snapshot = take_snapshot(repo, out.with_name("second.zip"))
    assert contents(snapshot)[name] == b"changed" and snapshot.untracked == []


def test_a_nested_repository_is_skipped(repo, out):
    nested = init(repo / "vendor/lib")
    write(nested, {"f": "x"})
    commit_all(nested)
    init(repo / "empty-nested")
    write(repo, {"empty-nested/.env": "x"})
    snapshot = take_snapshot(repo, out)
    assert snapshot.skipped == ["empty-nested", "vendor/lib"]
    assert paths(snapshot) == [".gitignore", "a.txt", "src/b.txt"]


# Other layouts


def test_a_subfolder_gives_the_whole_repository(repo, out):
    write(repo, {"new.txt": "x", "src/new.txt": "x"})
    snapshot = take_snapshot(repo / "src", out)
    assert snapshot.untracked == ["new.txt", "src/new.txt"]
    assert committed_tree(repo) == snapshot.tree


def test_a_linked_worktree(repo, out, tmp_path):
    linked = tmp_path / "linked"
    git(repo, "worktree", "add", "--quiet", "-b", "other", str(linked))
    change_everything(linked)
    before = everything(repo), everything(linked)
    snapshot = take_snapshot(linked, out)
    assert (everything(repo), everything(linked)) == before
    assert committed_tree(linked) == snapshot.tree


def test_a_repository_with_alternates_of_its_own(repo, out, tmp_path):
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "--quiet", "--shared", str(repo), str(clone))
    write(clone, {"new.txt": "x"})
    before = everything(repo), everything(clone)
    snapshot = take_snapshot(clone, out)
    assert (everything(repo), everything(clone)) == before
    assert contents(snapshot)["src/b.txt"].splitlines() == [b"two"]
    assert snapshot.untracked == ["new.txt"]


def test_a_repository_without_commits(tmp_path, out):
    repo = init(tmp_path / "unborn")
    write(repo, {"staged.txt": "1\n", "new.txt": "2\n"})
    git(repo, "add", "staged.txt")
    before = everything(repo)
    snapshot = take_snapshot(repo, out)
    assert everything(repo) == before
    assert (snapshot.head, snapshot.dirty) == (None, True)
    assert snapshot.untracked == ["new.txt"]
    assert committed_tree(repo) == snapshot.tree


def test_a_repository_without_an_index(tmp_path, out):
    repo = init(tmp_path / "unborn")
    write(repo, {"new.txt": "2\n"})
    assert paths(take_snapshot(repo, out)) == ["new.txt"]
    assert not (repo / ".git/index").exists()


# What cannot be sent


def test_a_folder_outside_git(tmp_path, out):
    folder = tmp_path / "plain"
    folder.mkdir()
    refused(folder, out, "is not a Git repository")


def test_a_folder_that_does_not_exist(tmp_path, out):
    refused(tmp_path / "missing", out, "is not a folder")


def test_a_bare_repository(tmp_path, out):
    git(tmp_path, "init", "--quiet", "--bare", "bare.git")
    refused(tmp_path / "bare.git", out, "bare repository")


def test_inside_the_git_folder(repo, out):
    refused(repo / ".git", out, "working folder")


def test_git_not_installed(repo, out, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "home"))
    refused(repo, out, "Git is not installed")


def test_a_submodule(repo, out):
    head = git(repo, "rev-parse", "HEAD")
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{head},module")
    (repo / "module").mkdir()
    refused(repo, out, "'module' is a submodule")


def test_an_unresolved_merge(repo, out):
    git(repo, "checkout", "--quiet", "-b", "other")
    write(repo, {"a.txt": "theirs\n"})
    commit_all(repo)
    git(repo, "checkout", "--quiet", "main")
    write(repo, {"a.txt": "ours\n"})
    commit_all(repo)
    with pytest.raises(subprocess.CalledProcessError):
        git(repo, "merge", "other")
    before = everything(repo)
    refused(repo, out, "unresolved merge")
    assert everything(repo) == before


def test_an_lfs_pointer(repo, out):
    write(repo, {"big.bin": LFS_POINTER})
    refused(repo, out, "Git LFS")


@pytest.mark.parametrize("installed", ["filter.lfs.process", "filter.lfs.clean"])
def test_the_lfs_filter_does_not_run(repo, out, installed):
    """git-lfs would keep a copy of the file in the repository and change its configuration."""
    git(repo, "config", installed, "echo ran >> .git/ran; exit 1")
    git(repo, "config", "filter.lfs.required", "true")
    write(repo, {".gitattributes": "*.bin filter=lfs\n", "big.bin": b"payload" * 100_000})
    before = everything(repo)
    assert "big.bin" in refused(repo, out, "Git LFS is not supported")
    assert everything(repo) == before


def test_the_real_lfs_filter_changes_nothing(repo, out):
    if not shutil.which("git-lfs"):
        pytest.skip("git-lfs is not installed")
    git(repo, "config", "filter.lfs.clean", "git-lfs clean -- %f")
    git(repo, "config", "filter.lfs.process", "git-lfs filter-process")
    git(repo, "config", "filter.lfs.required", "true")
    write(repo, {".gitattributes": "*.bin filter=lfs\n", "big.bin": "payload"})
    before = everything(repo)
    refused(repo, out, "Git LFS")
    assert everything(repo) == before


def test_without_the_lfs_filter_the_file_is_sent_as_it_is(repo, out):
    write(repo, {".gitattributes": "*.bin filter=lfs\n", "big.bin": "payload"})
    snapshot = take_snapshot(repo, out)
    assert contents(snapshot)["big.bin"] == b"payload"
    assert committed_tree(repo) == snapshot.tree


@pytest.mark.parametrize("options", [{}, {"tracked_only": True}, {"exclude": ["*"]}])
def test_nothing_to_send(tmp_path, out, options):
    repo = init(tmp_path / "unborn")
    if options:
        write(repo, {"new.txt": "x"})
    refused(repo, out, "nothing to send", **options)


@pytest.mark.skipif(
    sys.platform in ("win32", "darwin"), reason="the file system takes only UTF-8 names"
)
def test_a_name_that_is_not_utf8(repo, out):
    with open(os.fsencode(repo) + b"/bad-\xff", "wb"):
        pass
    refused(repo, out, "not valid UTF-8")


@pytest.mark.parametrize(
    "exclude", [["bad-*"], ["junk"], ["junk/"]], ids=["by name", "by folder", "folder only"]
)
def test_excluding_a_name_that_is_not_utf8(exclude):
    """Without the file system, as some take only UTF-8 names."""
    folder = b"" if exclude == ["bad-*"] else b"junk/"
    listed = folder + b"bad-\xff\0" + folder + b"bad-\xfe/\0kept\0"
    listing = SimpleNamespace(output=lambda *args: listed)
    assert _untracked(listing, exclude) == (["kept"], [])


def test_a_name_that_is_not_utf8_and_not_excluded_is_refused():
    listing = SimpleNamespace(output=lambda *args: b"bad-\xff\0")
    with pytest.raises(SourceError, match="not valid UTF-8"):
        _untracked(listing, ["other"])


@pytest.mark.skipif(
    sys.platform in ("win32", "darwin"), reason="the file system takes only UTF-8 names"
)
def test_excluding_a_real_file_whose_name_is_not_utf8(repo, out):
    with open(os.fsencode(repo) + b"/bad-\xff", "wb"):
        pass
    assert take_snapshot(repo, out, exclude=["bad-*"]).untracked == []


def test_a_sha256_repository(tmp_path, out):
    git(tmp_path, "init", "--quiet", "--object-format=sha256", "new")
    refused(tmp_path / "new", out, "SHA-256 object IDs")


def test_a_listed_name_that_is_not_utf8():
    listing = io.BytesIO(b"100644 blob " + b"0" * 40 + b"\tbad-\xff\0")
    with pytest.raises(SourceError, match="not valid UTF-8"):
        gittree.read_listing(listing)


@pytest.mark.parametrize(
    ("limit", "value", "message"),
    [
        ("MAX_UPLOAD", 100, "the zip is larger than 100 bytes"),
        ("MAX_UNPACKED", 10, "unpack to more than 10 bytes"),
        ("MAX_DIRECTORY", 100, "listing is larger than 100 bytes"),
        ("MAX_FILE", 5, "is larger than 5 bytes"),
        ("MAX_ENTRIES", 2, "more than 2 files"),
    ],
)
def test_what_the_server_would_refuse(repo, out, monkeypatch, limit, value, message):
    monkeypatch.setattr(source, limit, value)
    refused(repo, out, message)


def test_the_limits_are_those_of_the_server():
    assert source.MAX_UPLOAD == 500 * 1024**2
    assert source.MAX_UNPACKED == 2 * 1024**3


def test_an_old_zip_is_removed_on_failure(tmp_path, out):
    out.write_bytes(b"from before")
    refused(tmp_path / "missing", out, "not a folder")


def test_a_zip_that_cannot_be_written(repo, tmp_path):
    refused(repo, tmp_path / "missing" / "out.zip", "cannot take a snapshot")


@pytest.mark.skipif(os.name != "nt", reason="an open file keeps a folder only on Windows")
def test_a_file_that_is_held_a_little_longer_leaves_nothing(repo, out, temp, monkeypatch):
    """As by a Git that was ended, whose own child goes on for a moment."""
    held, pauses, sleep = [], [], time.sleep

    def refuse(entries, path):
        [folder] = temp.iterdir()
        held.append((folder / "held").open("w"))
        raise SourceError("too large")

    def pause(seconds):
        pauses.append(seconds)
        if len(pauses) == 2:
            held[0].close()
        sleep(seconds)  # as something else may hold it, too

    monkeypatch.setattr("localmason.client.snapshot.write_zip", refuse)
    monkeypatch.setattr("localmason.client.snapshot.time.sleep", pause)
    refused(repo, out, "too large")
    assert len(pauses) >= 2


def test_an_interruption_leaves_nothing(repo, out, monkeypatch):
    def interrupted(entries, path):
        path.write_bytes(b"part")
        next(iter(entries))
        raise KeyboardInterrupt

    monkeypatch.setattr("localmason.client.snapshot.write_zip", interrupted)
    write(repo, {"new.txt": "an object in the temporary folder"})
    with pytest.raises(KeyboardInterrupt):
        take_snapshot(repo, out)
    assert not out.exists()


def test_the_client_needs_nothing_of_the_server():
    code = (
        "import sys, localmason.client.snapshot\n"
        "bad = ('localmason.server', 'docker', 'fastapi', 'uvicorn', 'multipart')\n"
        "print([m for m in sys.modules if m.startswith(bad)])"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"

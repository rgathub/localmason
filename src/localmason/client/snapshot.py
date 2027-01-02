"""Turn a Git working folder, uncommitted changes included, into a zip to build.

The zip has the tree ID that the same files would have once committed. To get it, Git adds
the files to a copy of the index and writes the new objects to a temporary folder, so the
repository itself is never changed. Git runs with the user's own configuration, as line
endings and filters must act as they will in the commit.
"""

import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

from localmason import gittree, source
from localmason.source import SourceError, check_listing, write_zip

# Matched against the file name in lower case.
SECRET_NAMES = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.pfx",
    "*.p12",
    "*.kdbx",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    ".npmrc",
    ".netrc",
    "_netrc",
    ".pypirc",
    ".git-credentials",
    "credentials.json",
)
# Each untracked file is a pathspec to "git add", which matches every file against every one of
# them, so they are added this many at a time. "git update-index --stdin" would not have that
# cost, but it differs from "git add -A": it records a folder renamed only in case under its new
# name, and adds files outside a sparse checkout.
ADD_BATCH = 1000
# Git LFS's filter writes to the repository: a copy of each file it cleans, and a setting. With no
# command and still required, Git fails for a file that needs the filter instead of running it.
# These go over the user's filter only where there is one, as the commit has none otherwise.
NO_LFS = ("filter.lfs.clean=", "filter.lfs.process=", "filter.lfs.required=true")
NOT_SECRET = (".env.example", ".env.sample", ".env.template")

# Variables that a calling Git, such as a hook, leaves behind and that would point Git at
# another repository, index or objects, or change what a path means.
INHERITED = {
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_ATTR_SOURCE",
    "GIT_COMMON_DIR",
    "GIT_CONFIG",
    "GIT_DIR",
    "GIT_GLOB_PATHSPECS",
    "GIT_GRAFT_FILE",
    "GIT_ICASE_PATHSPECS",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_LITERAL_PATHSPECS",
    "GIT_NAMESPACE",
    "GIT_NOGLOB_PATHSPECS",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_SHALLOW_FILE",
    "GIT_WORK_TREE",
}


# To delete what another program may still hold, which matters only on Windows.
TRIES = 20 if os.name == "nt" else 1
PAUSE = 0.1  # seconds between tries


@dataclass(frozen=True)
class Snapshot:
    zip_path: Path
    tree: str
    head: str | None  # none before the first commit
    dirty: bool  # the tree is not that of HEAD
    files: int
    size: int  # of the zip, in bytes
    untracked: list[str]  # the untracked files that were included
    skipped: list[str]  # nested repositories


def take_snapshot(
    folder: Path,
    out: Path,
    *,
    tracked_only: bool = False,
    exclude: Sequence[str] = (),
    allow_secret: Sequence[str] = (),
) -> Snapshot:
    """Write the files of the repository around folder to the zip at out.

    out must be a new path that the caller owns, because whatever is there is removed on
    failure. Raises SourceError for what cannot be sent.
    """
    try:
        with _temporary_folder() as temp:
            return _take(folder, out, temp, tracked_only, exclude, allow_secret)
    except BaseException as error:
        with suppress(OSError):
            out.unlink(missing_ok=True)
        if isinstance(error, OSError):
            raise SourceError(f"cannot take a snapshot of {folder}: {error}") from error
        raise


@contextmanager
def _temporary_folder() -> Iterator[Path]:
    """On Windows a program that is about to end, or one that looks for viruses, can hold a file in
    it a little longer. If that lasts, the folder stays."""
    # Python removes the read-only object files too, which Windows would otherwise keep.
    folder = tempfile.TemporaryDirectory(prefix="localmason-", ignore_cleanup_errors=True)
    try:
        yield Path(folder.name)
    finally:
        folder.cleanup()
        for _ in range(TRIES - 1):
            if not os.path.lexists(folder.name):
                break
            time.sleep(PAUSE)
            folder.cleanup()


def _take(
    folder: Path,
    out: Path,
    temp: Path,
    tracked_only: bool,
    exclude: Sequence[str],
    allow_secret: Sequence[str],
) -> Snapshot:
    for pattern in exclude:
        if "**" in pattern:
            raise SourceError(
                f'the exclude pattern {pattern!r} has "**", which is not supported. A pattern '
                'without "/" matches a name in any folder, one with "/" a path from the root. '
                'A matched folder covers everything below it, "*" does not match "/", and a '
                'pattern ending in "/" matches only folders.'
            )
    git = _open(folder, temp)

    unmerged = git.output("ls-files", "-u", "-z")  # before "add -u", which would settle them
    if unmerged:
        raise SourceError("there are unresolved merge conflicts: resolve them first")
    found = git.run("rev-parse", "--verify", "--quiet", "HEAD^{commit}", check=False)
    head = found.stdout.decode().strip() if found.returncode == 0 else None

    git.output("add", "-u")
    untracked, skipped = [], []
    if not tracked_only:
        untracked, skipped = _untracked(git, exclude)
        _check_secrets(untracked, allow_secret)
        chosen = temp / "chosen"
        for start in range(0, len(untracked), ADD_BATCH):
            batch = untracked[start : start + ADD_BATCH]
            chosen.write_bytes(b"".join(path.encode() + b"\0" for path in batch))
            git.output(
                "--literal-pathspecs",
                "add",
                f"--pathspec-from-file={chosen}",
                "--pathspec-file-nul",
            )
    tree = git.output("write-tree").decode().strip()
    dirty = head is None or git.output("rev-parse", "HEAD^{tree}").decode().strip() != tree

    files = _write_tree(git, tree, out)
    size = out.stat().st_size
    if size > source.MAX_UPLOAD:
        raise SourceError(f"the zip is larger than {source.MAX_UPLOAD} bytes")
    with out.open("rb") as file:
        check_listing(file)
    return Snapshot(out, tree, head, dirty, files, size, untracked, skipped)


def tree_of(folder: Path, commit: str) -> str:
    """The tree ID of a commit, branch or tag of the repository around folder."""
    unknown = SourceError(f"{commit!r} is not a commit in the Git repository around {folder}")
    if not commit or commit.startswith("-"):  # no name can, and Git would take it for an option
        raise unknown
    git = git_at(folder)
    if git.run("rev-parse", "--git-dir", check=False).returncode != 0:
        raise SourceError(f"{folder} is not a Git repository that Git can use")
    try:
        found = git.run(
            "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}^{{tree}}", check=False
        )
    except ValueError:  # it has a character that no argument can have
        raise unknown from None
    if found.returncode != 0:
        raise unknown
    return found.stdout.decode().strip()


def git_at(folder: Path) -> "_Git":
    """Git for questions about the repository around a folder, which change nothing."""
    return _Git(folder, _environment(), folder)


def _environment() -> dict[str, str]:
    env = {name: value for name, value in os.environ.items() if name.upper() not in INHERITED}
    return env | {"GIT_OPTIONAL_LOCKS": "0"}


def _open(folder: Path, temp: Path) -> "_Git":
    """Git at the root of the repository, set to leave the repository as it is."""
    if not folder.is_dir():
        raise SourceError(f"{folder} is not a folder")
    env = _environment()
    git = _Git(folder, env, temp)

    found = git.run("rev-parse", "--is-bare-repository", "--is-inside-work-tree", check=False)
    if found.returncode != 0:
        said = found.stderr.decode(errors="replace").strip()
        raise SourceError(f"{folder} is not a Git repository that Git can use: {said}")
    bare, inside = found.stdout.decode().split()
    if bare == "true":
        raise SourceError(f"{folder} is a bare repository, which has no files to send")
    if inside != "true":
        raise SourceError(f"{folder} is not inside a working folder of its repository")
    if git.output("rev-parse", "--show-object-format").strip() == b"sha256":
        raise SourceError(
            f"{folder} is a repository with SHA-256 object IDs, which LocalMason does not "
            "support: it needs SHA-1"
        )
    git.cwd = Path(os.fsdecode(git.output("rev-parse", "--show-toplevel").rstrip(b"\r\n")))

    # From Git, as a linked worktree keeps them elsewhere than in .git.
    index, objects = (
        git.cwd / os.fsdecode(git.output("rev-parse", "--git-path", name).rstrip(b"\r\n"))
        for name in ("index", "objects")
    )
    if index.exists():
        # With its time: Git compares the contents of files that are no older than the index.
        shutil.copy2(index, temp / "index")
    # The repository's objects, and through them its own alternates, are read from here.
    info = temp / "objects" / "info"
    info.mkdir(parents=True)
    (info / "alternates").write_bytes(os.fsencode(objects.resolve().as_posix()) + b"\n")
    if git.run("config", "--get-regexp", r"^filter\.lfs\.(clean|process)$", check=False).stdout:
        git.configure(*NO_LFS)
    env["GIT_INDEX_FILE"] = str(temp / "index")
    env["GIT_OBJECT_DIRECTORY"] = str(temp / "objects")
    return git


class _Git:
    def __init__(self, cwd: Path, env: dict[str, str], temp: Path):
        self.cwd = cwd
        self.temp = temp
        self._env = env
        self._command = ["git", "--no-replace-objects"]
        self.configure(
            f"core.hooksPath={os.devnull}",
            "core.fsmonitor=false",
            "core.splitIndex=false",  # or a shared index could be written to the repository
            "gc.auto=0",
            "maintenance.auto=false",
        )

    def configure(self, *settings: str) -> None:
        """Set these for every command from here on, over the user's configuration."""
        for setting in settings:
            self._command += ["-c", setting]

    @contextmanager
    def _starting(self) -> Iterator[None]:
        try:
            yield
        except FileNotFoundError as error:
            raise SourceError("Git is not installed, or is not on PATH") from error

    def run(
        self, *args: str, check: bool = True, stdin=subprocess.DEVNULL
    ) -> subprocess.CompletedProcess:
        with self._starting():
            process = subprocess.Popen(
                [*self._command, *args],
                cwd=self.cwd,
                env=self._env,
                stdin=stdin,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        try:
            stdout, stderr = process.communicate()
        except BaseException:
            # Its pipes stay open, as subprocess.run would not leave them: closing one waits for
            # a filter that Git has started, which may go on in spite of Ctrl+C.
            process.kill()
            process.wait()
            raise
        if check and process.returncode != 0:
            raise _failed(args, stderr)
        return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)

    def output(self, *args: str) -> bytes:
        return self.run(*args).stdout

    @contextmanager
    def stream(self, *args: str, stdin=subprocess.DEVNULL) -> Iterator:
        """Git's output as it comes. Git must have succeeded on leaving."""
        with (self.temp / "git.log").open("w+b") as log:
            with self._starting():
                process = subprocess.Popen(
                    [*self._command, *args],
                    cwd=self.cwd,
                    env=self._env,
                    stdin=stdin,
                    stdout=subprocess.PIPE,
                    stderr=log,
                )
            try:
                yield process.stdout
                if process.wait() != 0:
                    log.seek(0)
                    raise _failed(args, log.read())
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
                process.stdout.close()


def _failed(args: Sequence[str], stderr: bytes) -> SourceError:
    command = next(arg for arg in args if not arg.startswith("-"))
    said = stderr.decode(errors="replace").strip()
    if command == "add" and "'lfs'" in said:  # the filter that NO_LFS leaves without a command
        last = said.splitlines()[-1]  # the file it failed on, without the warnings before it
        return SourceError(f"Git LFS is not supported, and a file needs it ({last})")
    return SourceError(f"git {command} failed: {said[-2000:]}")


def _untracked(git: _Git, exclude: Sequence[str]) -> tuple[list[str], list[str]]:
    """The untracked files to send, and the nested repositories among what is untracked."""
    listed = git.output("ls-files", "--others", "--exclude-standard", "-z")
    patterns = [_slashes(pattern) for pattern in exclude]
    files, skipped = [], []
    for name in listed.split(b"\0")[:-1]:
        # A name that is not UTF-8 is refused only if it is to be sent or reported.
        path = name.decode(errors="surrogateescape")
        nested = path.endswith("/")
        path = path.removesuffix("/")
        excluded = _excluded(path, patterns, folder=nested)
        if excluded and not nested:
            continue
        try:
            path.encode()
        except UnicodeEncodeError:
            if excluded:
                continue
            raise SourceError(f"{name!r}: the name is not valid UTF-8") from None
        (skipped if nested else files).append(path)
    return files, skipped


def _slashes(path: str) -> str:
    return path.replace("\\", "/") if os.name == "nt" else path


def _excluded(path: str, patterns: Sequence[str], *, folder: bool) -> bool:
    """A pattern without "/" matches a name in any folder, one with "/" a path from the root.

    Either way, a pattern that matches a folder covers everything below it. "*" does not
    match "/", and a pattern ending in "/" matches only folders.
    """
    parts = path.split("/")
    for pattern in patterns:
        if "/" not in pattern:
            if any(fnmatchcase(part, pattern) for part in parts):
                return True
            continue
        wanted = pattern.strip("/").split("/")
        needed = len(wanted) + (pattern.endswith("/") and not folder)
        if len(parts) >= needed and all(map(fnmatchcase, parts, wanted)):
            return True
    return False


def _check_secrets(untracked: list[str], allowed: Sequence[str]) -> None:
    allowed = {_slashes(path) for path in allowed}
    secrets = []
    for path in untracked:
        name = path.rsplit("/", 1)[-1].lower()
        if path not in allowed and name not in NOT_SECRET:
            if any(fnmatchcase(name, pattern) for pattern in SECRET_NAMES):
                secrets.append(path)
    if secrets:
        raise SourceError(
            f"these untracked files look like they hold secrets: {', '.join(secrets)}. "
            "Leave them out with --exclude, add them to .gitignore, or send one anyway by "
            "naming it with --allow-secret."
        )


def _write_tree(git: _Git, tree: str, out: Path) -> int:
    """Write the files of the tree to the zip and return how many there are."""
    with git.stream("ls-tree", "-rz", "--full-tree", tree) as stdout:
        files = gittree.read_listing(stdout)
    if not files:
        raise SourceError("there is nothing to send")
    requests = git.temp / "requests"
    gittree.write_requests(files, requests)
    with requests.open("rb") as stdin, git.stream("cat-file", "--batch", stdin=stdin) as stdout:
        write_zip(gittree.read_blobs(stdout, files, source.MAX_FILE, source.MAX_UNPACKED), out)
    return len(files)

"""The folders that builds use on the data disk: making, measuring, deleting and hiding them.

Builds write here as they like, so nothing in this file follows a link.
"""

import io
import logging
import os
import re
import shutil
import stat
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, suppress
from pathlib import Path
from typing import Literal
from uuid import UUID

from localmason.server.config import MAX_SIZE, PACKAGES_HOST, PACKAGES_PORTS
from localmason.server.runner import PACKAGES_USER, USER

# Bytes of a path below a measured folder. No tree may keep the thread that measures all caches.
PATH_MEASURED = 32 * 1024
# Bytes of a path, after which folders are opened from there and not from the top. With one more
# name, of 255 at most, it stays below the 4,095 that Linux takes.
PATH_OPENED = 3800
# What tells npm and Cargo of the package cache. A project's own settings are in /work/src, which
# both of them prefer.
NPM_SETTINGS = f"registry=http://{PACKAGES_HOST}:{PACKAGES_PORTS['npm']}/\n"
CARGO_SETTINGS = f"""\
[source.crates-io]
replace-with = "localmason"

[source.localmason]
registry = "sparse+http://{PACKAGES_HOST}:{PACKAGES_PORTS["crates"]}/index/"
"""

logger = logging.getLogger(__name__)

if os.name != "nt":  # Windows has no descriptors of folders
    FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class Folders:
    """Where the engine keeps things. All of it is inside the data folder."""

    def __init__(self, data: Path):
        self.workspaces = data / "workspaces"
        self.scratch = data / "scratch"  # fetches from GitHub
        self.uploads = data / "uploads"
        self.logs = data / "logs"
        self.caches = data / "cache"
        self.trash = data / "trash"  # caches and workspaces on their way out
        self.packages = data / "packages"  # the package cache of all projects, which fills it
        for folder in vars(self).values():
            folder.mkdir(parents=True, exist_ok=True)

    def workspace(self, build_id: int) -> Path:
        return self.workspaces / str(build_id)

    def fetch(self, build_id: int) -> Path:
        return self.scratch / str(build_id)

    def upload(self, request_id: UUID) -> Path:
        return self.uploads / f"build-{request_id}.zip"

    def log(self, build_id: int) -> Path:
        return self.logs / f"{build_id}.log"

    def cache(self, project: str) -> Path:
        return self.caches / project

    def clear(self, build_id: int) -> bool:
        """Delete what a build had besides its upload and log. False if some of it is in the way.

        The workspace is moved away first. So it is whole or gone for a server that starts after
        this one ended in the middle, and that server may still want to keep files from it.
        """
        workspace = self.workspace(build_id)
        doomed = self.trash / f"workspace-{build_id}-{time.time_ns()}"
        moved = True
        try:
            os.rename(workspace, doomed)
        except FileNotFoundError:
            pass
        except OSError as error:
            logger.warning(
                "could not move %s away, which is tried again later: %s", workspace, error
            )
            moved = False
        else:
            delete(doomed)  # what is left goes with the next sweep
        return delete(self.fetch(build_id)) and moved

    def create(self, build_id: int, project: str) -> Path:
        """Make a build's empty workspace and its project's cache, and return its src folder."""
        workspace = self.workspace(build_id)
        workspace.mkdir()
        for name in ("src", "home", "venv"):
            (workspace / name).mkdir()
        cache = self.cache(project)
        cache.mkdir(exist_ok=True)
        _give(cache)
        return workspace / "src"

    def use_packages(self, build_id: int) -> None:
        """Tell npm and Cargo of the package cache, in a workspace that no step has used yet."""
        workspace = self.workspace(build_id)
        cargo = workspace / ".cargo"
        cargo.mkdir()
        _give(cargo)
        for path, text in (
            (workspace / "home" / ".npmrc", NPM_SETTINGS),
            (cargo / "config.toml", CARGO_SETTINGS),
        ):
            path.write_text(text, encoding="utf-8", newline="\n")
            _give(path)

    def prepare_packages(self) -> None:
        """Let the package cache write into its folder. What is in there is its own already."""
        self.packages.mkdir(exist_ok=True)
        _give(self.packages, PACKAGES_USER)


def _give(path: str | Path, owner: str = USER) -> None:
    if os.name != "nt":
        user, group = map(int, owner.split(":"))
        os.chown(path, user, group, follow_symlinks=False)


def give_to_build_user(folder: Path) -> None:
    """Make the build's user the owner of a folder and all that is in it."""
    _give(folder)
    for parent, folders, files in os.walk(folder):  # which does not enter links
        for name in (*folders, *files):
            _give(os.path.join(parent, name))


def delete(path: Path) -> bool:
    """Delete a file, a link or a whole folder. If something is left, log it and return False."""
    try:
        if path.is_dir() and not path.is_symlink() and not path.is_junction():
            _remove_tree(path)
        else:
            path.unlink(missing_ok=True)
    except FileNotFoundError:
        pass  # something else was deleting it, too
    except Exception as error:  # a build's folders can be odd enough for more than OSError
        logger.warning("could not delete %s, which is tried again later: %s", path, error)
        return False
    return True


def _remove_tree(path: Path) -> None:
    """Delete a folder with all that is in it, which no build uses any more.

    shutil.rmtree keeps a folder open for each level, and a build can make more levels than this
    process may open files. So only one is open here, and the way back up is "..", which must
    still be the folder that it came from.
    """
    if os.name == "nt":
        return shutil.rmtree(path, onexc=_writable_first)
    here = os.open(path, FOLDER)
    try:
        # For each folder on the way to this one: which it is, and the folders left in it.
        levels = [(os.fstat(here), _delete_files(here))]
        while True:
            _, folders = levels[-1]
            if folders:
                try:
                    inner = os.open(folders[-1], FOLDER, dir_fd=here)
                except FileNotFoundError:  # something else is deleting it, too
                    folders.pop()
                    continue
                os.close(here)
                here = inner
                levels.append((os.fstat(here), _delete_files(here)))
                continue
            levels.pop()
            if not levels:
                break
            above = os.open("..", FOLDER, dir_fd=here)
            os.close(here)
            here = above
            expected, folders = levels[-1]
            if not os.path.samestat(os.fstat(here), expected):
                raise OSError("a folder in it was moved meanwhile")
            with suppress(FileNotFoundError):
                os.rmdir(folders.pop(), dir_fd=here)
    finally:
        os.close(here)
    os.rmdir(path)


def _delete_files(folder: int) -> list[str]:
    """Delete all in an open folder but the folders, and return their names."""
    with os.scandir(folder) as entries:
        found = [(entry.name, entry.is_dir(follow_symlinks=False)) for entry in entries]
    for name, is_folder in found:
        if not is_folder:
            with suppress(FileNotFoundError):
                os.unlink(name, dir_fd=folder)
    return [name for name, is_folder in found if is_folder]


def _writable_first(function, name, error) -> None:
    # Windows does not delete read-only files. chmod would follow a link.
    if function is os.open or os.path.islink(name):
        raise error
    os.chmod(name, stat.S_IWRITE)
    function(name)


class OpenFolder:
    """A folder that was opened without following a link. It closes itself once nothing uses it.

    What is in it is reached from here by one name at a time, so that no link in the path of a
    parent counts either. Windows has no descriptors of folders: there, where only the tests run,
    each call looks at the path once more.
    """

    descriptor = None

    def __init__(self, path: str, base: "OpenFolder | None" = None):
        if os.name == "nt":
            self._path = os.path.join(base._path, path) if base else path
            if _is_link(self._path) or not os.path.isdir(self._path):
                raise NotADirectoryError(f"not a folder: {path}")
        else:
            self.descriptor = os.open(path, FOLDER, dir_fd=base.descriptor if base else None)

    def __del__(self) -> None:
        if self.descriptor is not None:
            os.close(self.descriptor)

    def entries(self) -> AbstractContextManager[Iterator[os.DirEntry[str]]]:
        """As of os.scandir. What an entry says about itself may be out of date."""
        return os.scandir(self._path if self.descriptor is None else self.descriptor)

    def kind(self, name: str) -> Literal["file", "folder", "link", "other"] | None:
        """What there is of this name. None if there is nothing."""
        try:
            if self.descriptor is None:
                mode = os.lstat(path := os.path.join(self._path, name)).st_mode
                if _is_link(path):
                    return "link"
            else:
                mode = os.stat(name, dir_fd=self.descriptor, follow_symlinks=False).st_mode
        except (FileNotFoundError, NotADirectoryError):
            return None
        if stat.S_ISLNK(mode):
            return "link"
        return "folder" if stat.S_ISDIR(mode) else "file" if stat.S_ISREG(mode) else "other"

    def open_file(self, name: str) -> io.FileIO:
        """Open a file to read it. Raises OSError for anything else, a link included."""

        def opener(name: str, flags: int) -> int:
            if self.descriptor is None:
                path = os.path.join(self._path, name)
                if _is_link(path):
                    raise OSError("it is a link")
                return os.open(path, flags)
            # Not to wait for somebody at the other end of a pipe.
            flags |= os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
            return os.open(name, flags, dir_fd=self.descriptor)

        file = open(name, "rb", buffering=0, opener=opener)  # noqa: SIM115 - the caller closes it
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            file.close()
            raise OSError("it is not a file")
        return file


def _is_link(path: str) -> bool:
    return os.path.islink(path) or os.path.isjunction(path)


def disk_use(folder: Path, interrupted: Callable[[], bool] = lambda: False) -> int | None:
    """How many bytes of disk a folder takes. None if interrupted, or if a path in it is longer
    than PATH_MEASURED."""
    found = []
    over_limit([folder], MAX_SIZE, interrupted, found.append)
    return found[0] if found else None


def over_limit(
    folders: Iterable[Path],
    limit: int,
    interrupted: Callable[[], bool],
    tell: Callable[[int], object] = lambda size: None,
) -> bool:
    """Whether the folders take more than this many bytes of disk together.

    The answer is also yes if a path in them is longer than PATH_MEASURED. What disappears or
    cannot be read meanwhile is not counted. Interrupted, the answer is no.

    tell is called with the bytes that were counted: all of them, or as many as went over the
    limit. It is not called after an interruption or for such a long path.
    """
    total = 0
    linked = set()  # files with several names, which take space only once
    # The open folder that the path starts from, if any, the path of the folder above, which
    # those in it share as very many can wait, the name, and the length of the whole path.
    waiting = [(None, "", str(folder), 0) for folder in folders]
    while waiting and not interrupted():
        try:
            base, above, name, length = waiting.pop()
            path = os.path.join(above, name)
            here = None if os.name == "nt" else OpenFolder(path, base)
            with os.scandir(here.descriptor if here else path) as entries:
                if here and len(os.fsencode(path)) > PATH_OPENED:
                    base, path = here, ""
                for entry in entries:
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if entry.is_dir(follow_symlinks=False) and not entry.is_junction():
                        longer = length + len(os.fsencode(entry.name)) + 1
                        if longer > PATH_MEASURED:
                            return True
                        waiting.append((base, path, entry.name, longer))
                    elif info.st_nlink > 1:
                        if (info.st_dev, info.st_ino) in linked:
                            continue
                        linked.add((info.st_dev, info.st_ino))
                    # Blocks, where there are any, as a file may have holes.
                    blocks = getattr(info, "st_blocks", None)
                    total += info.st_size if blocks is None else blocks * 512
                    if total > limit:
                        tell(total)
                        return True
        except OSError:
            continue
    if not waiting:
        tell(total)
    return False


def path_hider(data_dir: str, host_data_dir: str) -> Callable[[str, bool], str]:
    """A function that takes the server's paths out of a message for clients.

    With its second argument true, the message is Docker's own and may hold any path of the
    host, so only those that exist inside a build container are left.
    """
    spellings = set()
    for folder in (data_dir, os.path.realpath(data_dir), host_data_dir):
        folder = folder.rstrip("/\\")
        spellings |= {folder, folder.replace("\\", "/"), folder.replace("\\", "\\\\")}
    known = "|".join(map(re.escape, sorted(spellings - {""}, key=len, reverse=True)))
    # Not in the middle of a longer path or name.
    ours = re.compile(rf"(?<![\w.)-])(?:{known})(?![\w.-])[^\s'\":,;]*")
    any_path = re.compile(r"(?<![\w./)-])/(?!(?:work|cache|tmp)/)(?:[^\s/'\":,;]+/)+[^\s'\":,;]*")

    def hide(text: str, from_docker: bool) -> str:
        text = ours.sub("<server folder>", text)
        return any_path.sub("<server path>", text) if from_docker else text

    return hide

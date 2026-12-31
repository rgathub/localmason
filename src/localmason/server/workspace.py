"""The folders that builds use on the data disk: making, measuring, deleting and hiding them.

Builds write here as they like, so nothing in this file follows a link.
"""

import logging
import os
import re
import shutil
import stat
from collections.abc import Callable, Iterable
from pathlib import Path
from uuid import UUID

from localmason.server.runner import USER

logger = logging.getLogger(__name__)


class Folders:
    """Where the engine keeps things. All of it is inside the data folder."""

    def __init__(self, data: Path):
        self.workspaces = data / "workspaces"
        self.scratch = data / "scratch"  # fetches from GitHub
        self.uploads = data / "uploads"
        self.logs = data / "logs"
        self.caches = data / "cache"
        self.trash = data / "trash"  # caches on their way out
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
        """Delete what a build had besides its upload and log. False if some of it is left."""
        return all([delete(self.workspace(build_id)), delete(self.fetch(build_id))])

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


def _give(path: str | Path) -> None:
    if os.name != "nt":
        user, group = map(int, USER.split(":"))
        os.chown(path, user, group, follow_symlinks=False)


def give_to_build_user(folder: Path) -> None:
    """Make the build's user the owner of a folder and all that is in it."""
    _give(folder)
    for parent, folders, files in os.walk(folder):  # which does not enter links
        for name in (*folders, *files):
            _give(os.path.join(parent, name))


def delete(path: Path) -> bool:
    """Delete a file, a link or a whole folder. If something is left, log it and return False."""

    def writable_first(function, name, error):
        # Windows does not delete read-only files. chmod would follow a link.
        if os.name != "nt" or function is os.open or os.path.islink(name):
            raise error
        os.chmod(name, stat.S_IWRITE)
        function(name)

    try:
        if path.is_dir() and not path.is_symlink() and not path.is_junction():
            shutil.rmtree(path, onexc=writable_first)
        else:
            path.unlink(missing_ok=True)
    except FileNotFoundError:
        pass  # something else was deleting it, too
    except Exception as error:  # a build's folders can be odd enough for more than OSError
        logger.warning("could not delete %s, which is tried again later: %s", path, error)
        return False
    return True


def over_limit(folders: Iterable[Path], limit: int, interrupted: Callable[[], bool]) -> bool:
    """Whether the folders take more than this many bytes of disk together.

    What disappears or cannot be read meanwhile is not counted. Interrupted, the answer is no.
    """
    total = 0
    linked = set()  # files with several names, which take space only once
    waiting = [str(folder) for folder in folders]
    while waiting and not interrupted():
        try:
            with os.scandir(waiting.pop()) as entries:
                for entry in entries:
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if entry.is_dir(follow_symlinks=False) and not entry.is_junction():
                        waiting.append(entry.path)
                    elif info.st_nlink > 1:
                        if (info.st_dev, info.st_ino) in linked:
                            continue
                        linked.add((info.st_dev, info.st_ino))
                    # Blocks, where there are any, as a file may have holes.
                    blocks = getattr(info, "st_blocks", None)
                    total += info.st_size if blocks is None else blocks * 512
                    if total > limit:
                        return True
        except OSError:
            continue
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

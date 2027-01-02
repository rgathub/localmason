"""Putting the files of a build into place, without ever destroying somebody's work.

In a working folder, a path is replaced only if all that it holds was put there by an earlier get
and is unchanged since, or, if the person allows it, is ignored by Git. What Git tracks is never
touched, and no link is followed.

Nothing is deleted before everything is in place: what was there is renamed into a folder in .git,
and a plan beside it says what is going on. If that is broken off, even by a power cut, it is undone
from what the plan and the disk say: at once, or else by the next call.
"""

import errno
import hashlib
import json
import ntpath
import os
import re
import secrets
import shutil
import stat
import struct
import sys
import tempfile
import time
import unicodedata
import zipfile
import zlib
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from localmason.client.snapshot import git_at
from localmason.source import (
    MAX_DEPTH,
    MAX_ENTRIES,
    MAX_PATH,
    SourceError,
    check_listing,
)

BUILDS_KEPT = 500  # builds that are noted as sent from a working folder
# Whether two names that differ only in case, or in how an accent is written, are the same file.
FOLDS = os.name == "nt" or sys.platform == "darwin"
# Windows refuses to rename what another program has open, which a virus scanner has for a moment.
TRIES = 20 if os.name == "nt" else 1
PAUSE = 0.1  # seconds between tries
LOCK_TRIES = 600  # as another client may be unpacking much
CHUNK = 1024**2
WORK = ".localmason-"  # how the folder begins in which --to unpacks
_NAME_SURROGATE = 0x20000000  # in a Windows reparse tag: it stands for another place
# The states of a plan.
MOVING = "moving"  # some are in place: to be undone
PLACED = "placed"  # all are in place, and have to be noted
DONE = "done"  # only the folder itself is left to delete
# The plan has this name once the person was told what has to stay. It is renamed and not written
# anew, as that works on a full disk too.
KEPT = "kept.json"


class FilesError(Exception):
    """The files are not put into place. The message is for the person."""


def _key(name: str) -> str:
    """The same for all names that this system may take for one. It may also be the same for a few
    that differ, which is the safe side."""
    return unicodedata.normalize("NFC", name).upper().casefold() if FOLDS else name


def _long(path: str | Path) -> str:
    """A path that Windows takes also if it is longer than 260 characters."""
    if os.name != "nt":
        return str(path)
    full = os.path.abspath(path)
    if full.startswith("\\\\?\\"):
        return full
    return f"\\\\?\\UNC\\{full[2:]}" if full.startswith("\\\\") else f"\\\\?\\{full}"


def _shown(path: str) -> str:
    return path.replace("\\\\?\\UNC\\", "\\\\").replace("\\\\?\\", "")


def _below(folder: str, path: str) -> str:
    """The place of a path with "/" in a folder."""
    return os.path.join(folder, *path.split("/")) if path else folder


def _is_link(facts: os.stat_result) -> bool:
    """Also a junction, and whatever else leads elsewhere on Windows."""
    return stat.S_ISLNK(facts.st_mode) or bool(
        getattr(facts, "st_reparse_tag", 0) & _NAME_SURROGATE
    )


def _said(error: Exception) -> str:
    if isinstance(error, OSError) and error.strerror:
        place = f": {_shown(str(error.filename))}" if error.filename else ""
        return f"{error.strerror}{place}"
    return str(error) or type(error).__name__


@contextmanager
def _explaining() -> Iterator[None]:
    try:
        yield
    except (OSError, SourceError) as error:
        raise FilesError(_said(error)) from error


def _retrying(call: Callable[..., object], *args: str) -> None:
    for left in reversed(range(TRIES)):
        try:
            call(*args)
            return
        except PermissionError:
            if not left:
                raise
            time.sleep(PAUSE)


# Names


def _check_name(path: str) -> None:
    """Refuse a path that could lead out of its folder, or that is not the same on each system."""
    parts = path.split("/")
    try:
        size = len(path.encode())
    except UnicodeEncodeError:
        raise FilesError(f"the name {path!r} is not valid Unicode") from None
    if size > MAX_PATH or len(parts) > MAX_DEPTH:
        raise FilesError(f"the path {path[:100]!r}... is too long")
    if "\\" in path or any(part in ("", ".", "..") for part in parts):
        raise FilesError(f"the name {path!r} could lead to another folder")
    for part in parts:
        # Some systems leave out invisible characters, and git~1 is a short name of .git.
        plain = "".join(sign for sign in part if unicodedata.category(sign) != "Cf").casefold()
        if plain == ".git" or re.fullmatch(r"git~[0-9]+", plain):
            raise FilesError(f"the name {path!r} could change a Git repository")
        # A ":" by itself, as this function takes what comes before it for a drive.
        if ":" in part or ntpath.isreserved(part):
            raise FilesError(f"the name {path!r} has a part that Windows cannot have")


def _check_asked(paths: Sequence[str]) -> None:
    if not paths:
        raise FilesError("no files were asked for")
    for path in paths:
        _check_name(path)
    keys = [_key(path) for path in paths]
    for number, key in enumerate(keys):
        for other in keys[:number] + keys[number + 1 :]:
            if key == other or key.startswith(f"{other}/"):
                raise FilesError(f"the path {paths[number]!r} is asked for twice")


# The zip


@dataclass(frozen=True)
class _Member:
    path: str
    info: zipfile.ZipInfo


@contextmanager
def _reading() -> Iterator[None]:
    """Turn whatever zipfile raises over a bad file into FilesError."""
    try:
        yield
    except (
        zipfile.BadZipFile,
        zlib.error,
        struct.error,
        EOFError,
        OverflowError,
        NotImplementedError,
        RuntimeError,
        ValueError,
    ) as error:
        raise FilesError(f"the zip with the files is damaged or not supported: {error}") from error


@contextmanager
def _opened(path: Path, asked: Sequence[str]) -> Iterator[tuple[zipfile.ZipFile, list[_Member]]]:
    """The zip and its files, of which all names have been checked."""
    with open(path, "rb") as file:
        with _reading():
            check_listing(file)
            archive = zipfile.ZipFile(file)
            members = _members(archive, asked)
        yield archive, members


def _members(archive: zipfile.ZipFile, asked: Sequence[str]) -> list[_Member]:
    infos = archive.infolist()
    if len(infos) > MAX_ENTRIES:
        raise FilesError(f"the zip has more than {MAX_ENTRIES} files")
    if len({info.header_offset for info in infos}) < len(infos):
        raise FilesError("the zip is damaged: two files share their data")
    members = []
    spelled: dict[str, str] = {}  # from the key of each file and folder to its name
    files: set[str] = set()
    folders: set[str] = set()
    for info in infos:
        path = info.orig_filename  # filename was cut at a NUL and may have lost backslashes
        _check_name(path)
        if not any(path == one or path.startswith(f"{one}/") for one in asked):
            raise FilesError(f"the zip has {path!r}, which was not asked for")
        if stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFREG):
            raise FilesError(f"{path!r} in the zip is a link or a special file")
        if info.flag_bits & 0x1 or info.compress_type not in (
            zipfile.ZIP_STORED,
            zipfile.ZIP_DEFLATED,
        ):
            raise FilesError(f"{path!r} in the zip is encrypted or packed in an unknown way")
        end = len(path)
        while end > 0:
            part = path[:end]
            if spelled.setdefault(_key(part), part) != part:
                raise FilesError(
                    f"the zip has {part!r} and {spelled[_key(part)]!r}, which are the same here"
                )
            if end < len(path):
                if part in folders:
                    break  # and so are all above it
                folders.add(part)
            end = path.rfind("/", 0, end)
        if path in files:
            raise FilesError(f"the zip has {path!r} twice")
        files.add(path)
        members.append(_Member(path, info))
    if both := files & folders:
        raise FilesError(f"{min(both)!r} in the zip is both a file and a folder")
    return members


def _check_room(folder: str, members: Iterable[_Member]) -> None:
    size = sum(member.info.file_size for member in members)
    if size > shutil.disk_usage(folder).free:
        raise FilesError(f"there is no room for the files, which take {size / 1e6:.1f} MB")


def _unpack(archive: zipfile.ZipFile, member: _Member, out: str) -> str:
    """Write one file to a new place. Returns its SHA-256."""
    os.makedirs(os.path.dirname(out), exist_ok=True)
    digest = hashlib.sha256()
    left = member.info.file_size
    mode = 0o777 if (member.info.external_attr >> 16) & 0o100 else 0o666  # less the umask
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    with _reading():
        packed = archive.open(member.info)
    with packed, open(os.open(out, flags, mode), "wb") as file:
        while True:
            with _reading():
                data = packed.read(CHUNK)
            if not data:
                break
            left -= len(data)
            if left < 0:
                break
            digest.update(data)
            file.write(data)
        if left:
            raise FilesError(f"{member.path!r} in the zip does not have the size that it says")
        file.flush()
        os.fsync(file.fileno())  # before anything that it replaces is deleted
    return digest.hexdigest()


# What is on the disk


@dataclass(frozen=True)
class _Fact:
    kind: str  # "file", "folder", "link" or "other"
    size: int = 0
    changed: int = 0


def _fact(facts: os.stat_result) -> _Fact:
    if _is_link(facts):
        return _Fact("link")
    if stat.S_ISDIR(facts.st_mode):
        return _Fact("folder")  # whose time says nothing that its content does not
    kind = "file" if stat.S_ISREG(facts.st_mode) else "other"
    return _Fact(kind, facts.st_size, facts.st_mtime_ns)


def _walk(top: str) -> dict[str, _Fact]:
    """All that is at a place, by its path from there, which is "" for the place itself."""
    found = {"": _fact(os.lstat(top))}
    waiting = [""] if found[""].kind == "folder" else []
    while waiting:
        folder = waiting.pop()
        for name in os.listdir(_below(top, folder)):
            path = f"{folder}/{name}" if folder else name
            if name.casefold() == ".git":
                raise FilesError(
                    f"{_shown(_below(top, folder))} is a Git repository of its own, which is "
                    "never replaced"
                )
            found[path] = _fact(os.lstat(_below(top, path)))
            if found[path].kind == "folder":
                waiting.append(path)
    return found


def _hash(path: str) -> str:
    with open(path, "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _holds(place: str, path: str, files: dict[str, str]) -> bool:
    """Whether a place holds exactly these files of a path."""
    found = _walk(place)
    if any(fact.kind not in ("file", "folder") for fact in found.values()):
        return False
    there = {name for name, fact in found.items() if fact.kind == "file"}
    wanted = {name[len(path) + 1 :]: digest for name, digest in files.items()}
    return there == set(wanted) and all(
        _hash(_below(place, name)) == digest for name, digest in wanted.items()
    )


def _make_writable(top: str) -> None:
    """Windows does not delete a read-only file, nor Linux what is in a read-only folder."""
    waiting = [top]
    while waiting:
        path = waiting.pop()
        kind = _fact(os.lstat(path)).kind
        if kind in ("file", "folder"):  # a link would pass it on
            os.chmod(path, 0o700)
        if kind == "folder":
            waiting += [os.path.join(path, name) for name in os.listdir(path)]


def _delete(folder: str) -> None:
    """Delete a folder that is the client's own. No link is followed."""
    try:
        shutil.rmtree(folder)
    except PermissionError:
        _make_writable(folder)
        _retrying(shutil.rmtree, folder)


def _has_files(place: str) -> bool:
    """Whether anything but empty folders is there."""
    waiting = [place] if os.path.lexists(place) else []
    while waiting:
        path = waiting.pop()
        if _fact(os.lstat(path)).kind != "folder":
            return True
        waiting += [os.path.join(path, name) for name in os.listdir(path)]
    return False


def _delete_work(work: str) -> None:
    """The plan goes last, as without it nobody knows what the rest is."""
    for name in ("new", "old"):
        if os.path.lexists(os.path.join(work, name)):
            _delete(os.path.join(work, name))
    _delete(work)


# The notes in the .git folder


@dataclass(frozen=True)
class Repo:
    """A working folder, and where Git keeps what belongs to it alone."""

    top: Path
    git_dir: Path

    @property
    def notes(self) -> str:
        return os.path.join(_long(self.git_dir), "localmason")


def find_repo(folder: Path) -> Repo:
    """The working folder around a folder."""
    if not folder.is_dir():
        raise FilesError(f"{folder} is not a folder")
    with _explaining():
        found = git_at(folder).run(
            "rev-parse", "--show-toplevel", "--absolute-git-dir", check=False
        )
    lines = os.fsdecode(found.stdout).splitlines()
    if found.returncode or len(lines) != 2:
        said = found.stderr.decode(errors="replace").strip()
        raise FilesError(f"{folder} is not in the working folder of a Git repository: {said}")
    return Repo(Path(lines[0]), Path(lines[1]))


def _read_json(path: str) -> dict:
    """Empty if there is none or it is damaged, which only makes the client more careful."""
    try:
        with open(path, encoding="utf-8") as file:
            value = json.load(file)
    except (OSError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _write_json(path: str, value: dict) -> None:
    """Replace it as a whole, so that it is never half written."""
    part = f"{path}.part"
    with open(part, "w", encoding="utf-8") as file:
        json.dump(value, file)
        file.flush()
        os.fsync(file.fileno())
    _retrying(os.replace, part, path)


def _try_lock(file) -> bool:
    try:
        if os.name == "nt":
            import msvcrt

            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, PermissionError):
        return False
    return True


@contextmanager
def _locked(repo: Repo) -> Iterator[None]:
    """Keep out other clients in this working folder. The system drops the lock with the process,
    so whatever one left behind was broken off."""
    with suppress(FileExistsError):
        os.mkdir(repo.notes)
    if _fact(os.lstat(repo.notes)).kind != "folder":
        raise FilesError(f"{_shown(repo.notes)} is not a folder")
    with open(os.path.join(repo.notes, "lock"), "ab") as file:
        for left in reversed(range(LOCK_TRIES)):
            if _try_lock(file):
                break
            if not left:
                raise FilesError("another localmason is putting files into this working folder")
            time.sleep(PAUSE)
        yield


def _server(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}".lower() + parts.path.rstrip("/")


def _noted_builds(repo: Repo) -> list:
    builds = _read_json(os.path.join(repo.notes, "builds.json")).get("builds")
    return builds if isinstance(builds, list) else []


def _is_build(note: object, url: str, build_id: int) -> bool:
    return isinstance(note, dict) and (note.get("server"), note.get("id")) == (
        _server(url),
        build_id,
    )


def note_build(
    repo: Repo, url: str, build_id: int, *, project: str, tree: str, paths: Sequence[str]
) -> None:
    """Note that a build was sent from this working folder, and which files were asked for."""
    with _explaining(), _locked(repo):
        builds = [note for note in _noted_builds(repo) if not _is_build(note, url, build_id)]
        builds.append(
            {
                "server": _server(url),
                "id": build_id,
                "project": project,
                "tree": tree,
                "paths": list(paths),
            }
        )
        _write_json(os.path.join(repo.notes, "builds.json"), {"builds": builds[-BUILDS_KEPT:]})


def sent_paths(
    repo: Repo, url: str, build_id: int, *, project: str, tree: str | None
) -> list[str] | None:
    """The paths that were asked for with a build, or None if it was not sent from here.

    Project and tree have to be the same too, as a server with a new database counts from 1 again.
    """
    for note in _noted_builds(repo):
        if _is_build(note, url, build_id):
            paths = note.get("paths")
            same = (note.get("project"), note.get("tree")) == (project, tree)
            return paths if same and isinstance(paths, list) else None
    return None


# Places for the files


@dataclass(frozen=True)
class _Target:
    """A path that is to be replaced."""

    path: str
    place: str  # the same, with the names as they are on the disk
    found: dict[str, _Fact] | None  # None if nothing is there


class Place:
    """The same paths in the working folder that the build was sent from.

    With replace, files are replaced that Git ignores. notice is told what the person should know
    about an earlier call that was broken off.
    """

    def __init__(
        self, repo: Repo, *, replace: bool = False, notice: Callable[[str], None] = lambda _: None
    ):
        self._repo = repo
        self._top = _long(repo.top)
        self._replace = replace
        self._notice = notice

    def check(self, paths: Sequence[str]) -> None:
        """Raise FilesError if put() would refuse to replace one of them."""
        with _explaining(), _locked(self._repo):
            self._recover()
            self._look(paths)

    def put(self, zip_path: Path, paths: Sequence[str]) -> int:
        """Replace these paths by what the zip has of them: all, or none. Returns how many files.

        A path of which the zip has nothing was an empty folder, and becomes one.
        """
        with _explaining(), _opened(zip_path, paths) as (archive, members), _locked(self._repo):
            self._recover()
            targets = self._look(paths)
            work = os.path.join(self._repo.notes, f"get-{secrets.token_hex(8)}")
            os.mkdir(work)
            try:
                plan = self._prepare(work, archive, members, targets)
                self._move(work, targets)
                self._save(work, plan, PLACED)
            except BaseException as error:
                self._undo(work, error)
                raise
            self._finish(work, plan)
            return len(members)

    # Looking

    def _look(self, paths: Sequence[str]) -> list[_Target]:
        """What is at the paths now, if all of it may be replaced."""
        _check_asked(paths)
        listed = git_at(self._repo.top).output("ls-files", "-z").split(b"\0")[:-1]
        names = [name.decode(errors="surrogateescape") for name in listed]
        tracked = [(_key(name), name) for name in names]
        noted = {_key(name): digest for name, digest in self._noted_files().items()}
        return [self._look_at(path, tracked, noted) for path in paths]

    def _look_at(self, path: str, tracked: list[tuple[str, str]], noted: dict[str, str]) -> _Target:
        place, exists = self._locate(path)
        asked = f"{_key(place)}/"
        for key, name in tracked:
            # Also one above it, as a submodule is one name there, whatever it holds.
            if f"{key}/".startswith(asked) or asked.startswith(f"{key}/"):
                raise FilesError(
                    f"{path!r} is not replaced, as Git tracks {name!r}. To get the files "
                    "elsewhere, use --to"
                )
        if not exists:
            return _Target(path, place, None)
        full = _below(self._top, place)
        found = _walk(full)
        others = []
        for name, fact in sorted(found.items()):
            whole = f"{place}/{name}" if name else place
            if fact.kind == "folder":
                continue
            digest = noted.get(_key(whole)) if fact.kind == "file" else None
            if digest is None or digest != _hash(_below(full, name)):
                others.append(whole)
        if others:
            self._check_others(path, others)
        return _Target(path, place, found)

    def _check_others(self, path: str, others: list[str]) -> None:
        """Files that no get put there, or that were changed since."""
        ignored = self._ignored(others)
        for other in others:
            if os.fsencode(other) not in ignored:
                raise FilesError(
                    f"{path!r} is not replaced, as {other!r} is not from an earlier get, or was "
                    "changed since, and Git does not ignore it. To get the files elsewhere, use "
                    "--to"
                )
        if not self._replace:
            raise FilesError(
                f"{path!r} is not replaced, as {others[0]!r} is not from an earlier get, or was "
                "changed since. To get the files elsewhere, use --to. To replace all that is in "
                f"{path!r}, use --replace"
            )

    def _ignored(self, paths: list[str]) -> set[bytes]:
        """Those of them that Git says it ignores."""
        with tempfile.TemporaryFile() as names:
            names.write(b"".join(os.fsencode(path) + b"\0" for path in paths))
            names.seek(0)
            found = git_at(self._repo.top).run(
                "check-ignore", "-z", "--stdin", check=False, stdin=names
            )
        if found.returncode not in (0, 1):  # 1 if it ignores none
            said = found.stderr.decode(errors="replace").strip()
            raise FilesError(f"Git could not say what it ignores: {said}")
        return set(found.stdout.split(b"\0"))

    def _locate(self, path: str) -> tuple[str, bool]:
        """A path as it is spelled on the disk, and whether anything is there.

        Refuses one that leads through a link, into another repository or to another drive.
        """
        here, parts = self._top, path.split("/")
        drive = os.lstat(self._repo.notes).st_dev
        if os.stat(here).st_dev != drive:
            raise _another_drive(_shown(here))
        names: list[str] = []
        for number, part in enumerate(parts):
            if number and os.path.lexists(os.path.join(here, ".git")):
                raise FilesError(f"{'/'.join(names)!r} is a Git repository of its own")
            name = _spelled(here, part)
            if name is None:
                return "/".join([*names, *parts[number:]]), False
            names.append(name)
            here = os.path.join(here, name)
            facts = os.lstat(here)
            so_far = "/".join(names)
            if _is_link(facts):
                raise FilesError(f"{so_far!r} is a link, and files are not put through links")
            if number < len(parts) - 1 and not stat.S_ISDIR(facts.st_mode):
                raise FilesError(f"{path!r} cannot be put there, as {so_far!r} is not a folder")
            if facts.st_dev != drive:
                raise _another_drive(so_far)
        return "/".join(names), True

    # Replacing

    def _prepare(
        self,
        work: str,
        archive: zipfile.ZipFile,
        members: list[_Member],
        targets: list[_Target],
    ) -> dict:
        """Unpack everything, and write the plan."""
        _check_room(work, members)
        for name in ("new", "old"):
            os.mkdir(os.path.join(work, name))
        files = {}
        for number, target in enumerate(targets):
            new = os.path.join(work, "new", str(number))
            mine = [one for one in members if f"{one.path}/".startswith(f"{target.path}/")]
            if [one.path for one in mine] != [target.path]:
                os.mkdir(new)
            for member in mine:
                out = _below(new, member.path[len(target.path) + 1 :])
                files[member.path] = _unpack(archive, member, out)
        plan = {
            "paths": [target.path for target in targets],
            "places": [target.place for target in targets],
            "files": files,
        }
        self._save(work, plan, MOVING)
        return plan

    @staticmethod
    def _save(work: str, plan: dict, state: str) -> None:
        _write_json(os.path.join(work, "plan.json"), plan | {"state": state})

    def _move(self, work: str, targets: list[_Target]) -> None:
        for number, target in enumerate(targets):
            place, _ = self._locate(target.path)  # again, as others may work here
            full = _below(self._top, target.place)
            try:
                if target.found is not None and place == target.place:
                    old = os.path.join(work, "old", str(number))
                    _retrying(os.rename, full, old)
                    if _walk(old) != target.found:
                        raise FilesError(f"{target.path!r} was changed just now: try again")
                os.makedirs(os.path.dirname(full), exist_ok=True)
                if os.path.lexists(full):  # which Linux would replace
                    raise FilesError(f"{target.path!r} was changed just now: try again")
                _retrying(os.rename, os.path.join(work, "new", str(number)), full)
            except OSError as error:
                raise FilesError(
                    f"{target.path!r} cannot be replaced, perhaps because a program is using it: "
                    f"{error.strerror}"
                ) from error

    def _finish(self, work: str, plan: dict) -> None:
        """Once all is in place. Trouble with this takes nothing away."""
        try:
            self._note_files(plan)
            self._save(work, plan, DONE)
            _delete_work(work)
        except OSError as error:
            self._notice(
                f"the files are in place, but {_shown(work)} could not be cleaned up "
                f"({_said(error)}), which the next get tries again"
            )

    # Undoing

    def _undo(self, work: str, error: BaseException) -> None:
        """Put back what was there. If that is not possible, say where it is.

        Unless the plan says that all was in place already: then there is nothing to undo.
        """
        placed = False
        try:
            # Before it is settled, as the plan is deleted in the end.
            state = _read_json(os.path.join(work, "plan.json")).get("state")
            placed = state in (PLACED, DONE)
            left = self._settle(work)
        except BaseException as another:
            old = os.path.join(work, "old")
            left = [f"What was there before may be in {_shown(old)}: the next get puts it back"]
            with suppress(OSError):
                if placed:
                    left = [f"The new files are in place. The next get deletes {_shown(work)}"]
                elif not _has_files(old):
                    left = [
                        f"What was there before is in place. The next get deletes {_shown(work)}"
                    ]
            if not isinstance(another, Exception):  # Ctrl+C once more
                self._notice(left[0])
                raise
        if isinstance(error, OSError) and error.errno == errno.ENOSPC and not placed:
            left = [
                *(left or ["What was there before is in place"]),
                "Free some space and try again",
            ]
        if not left:
            return
        if isinstance(error, Exception):
            raise FilesError(". ".join([_said(error), *left])) from error
        for text in left:
            self._notice(text)

    def _recover(self) -> None:
        """Settle what a client left that was broken off. None is at work, as this has the lock.

        Raises FilesError if something has still to be undone. To go on would be wrong, as it would
        then undo what is put into place now.
        """
        for name in sorted(os.listdir(self._repo.notes)):
            work = os.path.join(self._repo.notes, name)
            if name.startswith("get-") and _fact(os.lstat(work)).kind == "folder":
                try:
                    left = self._settle(work)
                except (OSError, KeyError, TypeError, ValueError, AttributeError) as error:
                    left = [f"An earlier get left {_shown(work)} behind: {_said(error)}"]
                for text in left:
                    self._notice(text)

    def _settle(self, work: str) -> list[str]:
        """Undo or finish what was broken off, and say what has to stay where it is.

        What was said to stay is never acted on again: the person may have used it, and later
        files may be in its place.
        """
        old = os.path.join(work, "old")
        if kept := self._read_plan(os.path.join(work, KEPT)):
            left = self._still_there(work, kept)
            if not left:
                _delete_work(work)
            return left
        plan_path = os.path.join(work, "plan.json")
        plan = self._read_plan(plan_path)
        state = plan.get("state")
        left = []
        if state == MOVING:
            left = self._put_back(work, plan)
            try:
                # Before anything is deleted, or the next call would take what was put back for
                # new files if it is the same. Neither of the two needs room on the disk.
                if left:
                    _retrying(os.rename, plan_path, os.path.join(work, KEPT))
                else:
                    _retrying(os.unlink, plan_path)
            except OSError as error:
                raise FilesError(
                    f"an earlier get was broken off, and {_shown(work)} could not be settled: "
                    f"{_said(error)}"
                ) from error
            if left:
                with suppress(OSError):  # only to make room
                    _delete(os.path.join(work, "new"))
        elif state == PLACED:
            self._note_files(plan)
            self._save(work, plan, DONE)
        elif state != DONE and _has_files(old):  # the plan is damaged
            left = [f"An earlier get was broken off. What it was to replace is in {_shown(old)}"]
        if not left:
            _delete_work(work)
        return left

    @staticmethod
    def _still_there(work: str, plan: dict) -> list[str]:
        """What the person has not moved or deleted yet."""
        places = [os.path.join(work, "old", str(number)) for number in range(len(plan["paths"]))]
        return [
            _stays(path, place)
            for path, place in zip(plan["paths"], places, strict=True)
            if _has_files(place)
        ]

    @staticmethod
    def _read_plan(path: str) -> dict:
        """Empty if there is none or it is damaged, but not if it cannot be read just now."""
        try:
            with open(path, "rb"):
                pass
        except FileNotFoundError:
            return {}
        except OSError as error:
            raise FilesError(f"cannot read {_shown(path)}: {_said(error)}") from error
        return _read_json(path)

    def _put_back(self, work: str, plan: dict) -> list[str]:
        """Go by what is on the disk, as nobody knows how far it got."""
        left = []
        for number, (path, place) in enumerate(zip(plan["paths"], plan["places"], strict=True)):
            full = _below(self._top, place)
            new, old = (os.path.join(work, name, str(number)) for name in ("new", "old"))
            had_any = os.path.lexists(old)
            try:
                self._locate(place)
                if not os.path.lexists(new) and os.path.lexists(full):
                    files = {
                        name: digest
                        for name, digest in plan["files"].items()
                        if f"{name}/".startswith(f"{path}/")
                    }
                    if _holds(full, path, files):  # or somebody has worked with it since
                        _retrying(os.rename, full, new)
                if had_any and not os.path.lexists(full):
                    os.makedirs(os.path.dirname(full), exist_ok=True)
                    _retrying(os.rename, old, full)
                    had_any = False
            except (OSError, FilesError):
                if not had_any and not os.path.lexists(new):
                    left.append(f"{path!r} could not be put back as it was")
            if had_any:
                left.append(_stays(path, old))
        return left

    # Notes

    def _noted_files(self) -> dict[str, str]:
        files = _read_json(os.path.join(self._repo.notes, "files.json")).get("files")
        return files if isinstance(files, dict) else {}

    def _note_files(self, plan: dict) -> None:
        """Note what was put into place, instead of what was at the same paths before."""
        gone = [_key(path) for path in plan["paths"]]
        files = {
            name: digest
            for name, digest in self._noted_files().items()
            if not any(f"{_key(name)}/".startswith(f"{path}/") for path in gone)
        }
        _write_json(os.path.join(self._repo.notes, "files.json"), {"files": files | plan["files"]})


def _stays(path: str, old: str) -> str:
    return f"What was at {path!r} is now in {_shown(old)}. Move or delete it there"


def _another_drive(place: str) -> FilesError:
    return FilesError(
        f"{place!r} is not on the same drive as the .git folder, so files cannot be replaced "
        "there all at once: use --to"
    )


def _spelled(folder: str, name: str) -> str | None:
    """How a name is spelled in a folder, or None if it is not there."""
    names = os.listdir(folder)
    if name in names:
        return name
    if not os.path.lexists(os.path.join(folder, name)):
        return None
    same = [other for other in names if _key(other) == _key(name)]
    if len(same) != 1:  # as for the short names of Windows
        raise FilesError(f"{name!r} is another name for something in {_shown(folder)}")
    return same[0]


class NewFolder:
    """A folder that the person names, which has to be new or empty. It needs no repository."""

    def __init__(self, folder: Path):
        # Absolute on every system, so that there is always a folder above it that exists.
        self._folder = _long(os.path.abspath(folder))

    def check(self, paths: Sequence[str]) -> None:
        _check_asked(paths)
        with _explaining():
            self._check_empty()

    def _check_empty(self, own: Sequence[str] = ()) -> None:
        folder = self._folder
        while not os.path.lexists(folder) and os.path.dirname(folder) != folder:
            folder = os.path.dirname(folder)
        if not os.path.isdir(folder):
            raise FilesError(f"{_shown(folder)} is not a folder")
        if folder == self._folder and (names := set(os.listdir(folder)) - set(own)):
            problem = f"{_shown(folder)} is not empty: --to needs a new or empty folder"
            if rest := [name for name in sorted(names) if name.startswith(WORK)]:
                problem += (
                    f". {rest[0]!r} in it is from another get, which was broken off or still runs. "
                    "Delete it only if no other get is running into that folder"
                )
            raise FilesError(problem)

    def put(self, zip_path: Path, paths: Sequence[str]) -> int:
        """Put the files there, each at its path from the root of the repository."""
        self.check(paths)
        with _explaining(), _opened(zip_path, paths) as (archive, members):
            is_new = not os.path.lexists(self._folder)
            os.makedirs(self._folder, exist_ok=True)
            work = os.path.join(self._folder, f"{WORK}{secrets.token_hex(8)}")
            moved: list[str] = []
            try:
                os.mkdir(work)
                _check_room(work, members)
                for member in members:
                    _unpack(archive, member, _below(work, member.path))
                for path in paths:  # of which the zip has nothing: an empty folder
                    if not os.path.lexists(_below(work, path)):
                        os.makedirs(_below(work, path))
                self._check_empty([os.path.basename(work)])
                for name in os.listdir(work):
                    if os.path.lexists(os.path.join(self._folder, name)):
                        raise FilesError(f"{_shown(self._folder)} was changed just now")
                    moved.append(name)
                    _retrying(os.rename, *(os.path.join(at, name) for at in (work, self._folder)))
            except BaseException:
                self._clean_up(work, moved, is_new)
                raise
            with suppress(OSError):
                _delete(work)
            return len(members)

    def _clean_up(self, work: str, moved: list[str], is_new: bool) -> None:
        with suppress(OSError):
            for name in moved:
                inside, outside = (os.path.join(at, name) for at in (work, self._folder))
                if not os.path.lexists(inside) and os.path.lexists(outside):
                    _retrying(os.rename, outside, inside)
            _delete(work)
            if is_new:
                os.rmdir(self._folder)

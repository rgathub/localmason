"""Resolve and fetch commits on GitHub.

The token must not reach a build, a log, an error message or a process list. It goes to the
API in a header, and to Git in environment variables of the one command that fetches.
"""

import base64
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

import httpx

from localmason import source
from localmason.server.config import REPO_PATTERN
from localmason.source import Entry, SourceError

API_TIMEOUT = 30  # seconds
FETCH_TIMEOUT = 10 * 60
LOG_WINDOW = 64 * 1024  # how much of the end of Git's error log is read
LOG_SHOWN = 2000  # how much of that goes into a message
SUBMODULE = "160000"
COMMIT_ID = "[0-9a-fA-F]{40}"

NOT_FOUND = (
    "{what} was not found on GitHub: push it first, or use --files "
    "(GitHub says the same of a private repository the token cannot see)"
)
REFUSED = (
    "GitHub refused the token: check that the server's token is valid and may read the "
    "contents of {what}"
)
RATE_LIMITED = "the GitHub rate limit has been reached: try again later"
UNREACHABLE = "GitHub could not be reached"

logger = logging.getLogger(__name__)


class GitHub:
    def __init__(
        self,
        token: str | None,
        api: str = "https://api.github.com",
        web: str = "https://github.com",
        max_unpacked: int = 2 * 1024**3,
        max_file: int = source.MAX_FILE,
    ):
        token = (token or "").strip()
        # Anything else would end up in the error about a bad header, token and all.
        if not re.fullmatch(r"[!-~]*", token):
            raise ValueError("the GitHub token has characters that a token cannot have")
        self._token = token or None
        self._api = api.rstrip("/")
        self._web = web.rstrip("/")
        self._max_unpacked = max_unpacked
        self._max_file = max_file
        # Only tests change these.
        self._protocol = "https"
        self._fetch_timeout = FETCH_TIMEOUT
        self._transport: httpx.BaseTransport | None = None

    def resolve(self, repo: str, ref: str) -> str:
        """The full commit ID of a commit, branch or tag."""
        _check_repo(repo)
        _check_ref(ref)
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "localmason",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        url = f"{self._api}/repos/{repo}/commits/{quote(ref, safe='')}"
        # httpx follows no redirects unless told to, so the token stays with this host.
        failure = None
        try:
            with httpx.Client(timeout=API_TIMEOUT, transport=self._transport) as client:
                response = client.get(url, headers=headers)
        except httpx.HTTPError as error:
            failure = type(error).__name__  # only the kind: the text may quote what was sent
        if failure:  # raised out here, so that the error does not carry the one with the text
            raise SourceError(f"{UNREACHABLE} ({failure})")
        if response.status_code != 200:
            raise SourceError(_api_problem(response, f"{repo}@{ref}"))
        try:
            commit = response.json()["sha"]
        except (ValueError, KeyError, TypeError):
            commit = None
        if not isinstance(commit, str) or not re.fullmatch(COMMIT_ID, commit):
            raise SourceError(f"GitHub's reply for {repo}@{ref} holds no commit ID")
        return commit.lower()

    def entries(self, repo: str, commit: str, scratch: Path) -> Iterator[Entry]:
        """Yield the files of a commit, as Git stores them.

        The commit is fetched into a new folder inside scratch, which is removed when the
        iterator finishes, fails or is closed. A caller that may stop early must close it, with
        contextlib.closing, or the folder and Git stay until the iterator is collected.
        """
        _check_repo(repo)
        if not re.fullmatch(COMMIT_ID, commit):
            raise SourceError(f"{commit!r} is not a commit ID of 40 hexadecimal digits")
        try:
            scratch.mkdir(parents=True, exist_ok=True)
            work = Path(tempfile.mkdtemp(prefix="fetch-", dir=scratch))
        except OSError as error:
            raise SourceError(f"cannot fetch into {scratch}: {error}") from error
        try:
            git_dir = work / "repo"
            self._fetch(repo, commit, git_dir)
            files = self._list(commit, git_dir)
            yield from self._read(files, git_dir)
        finally:
            _remove(work)

    def _fetch(self, repo: str, commit: str, git_dir: Path) -> None:
        what = f"{repo}@{commit}"
        log = git_dir.parent / "git.log"
        with self._git(["init", "--quiet", "--bare", "--template=", str(git_dir)], log) as process:
            self._finish(process, log, what)
        args = [
            f"--git-dir={git_dir}",
            "fetch",
            "--quiet",
            "--depth=1",
            "--no-tags",
            f"{self._web}/{repo}.git",
            commit,
        ]
        with self._git(args, log, authorize=True) as process:
            self._finish(process, log, what, timeout=self._fetch_timeout)

    def _list(self, commit: str, git_dir: Path) -> list[tuple[str, str, str]]:
        """(path, mode, object ID) of every file, refusing submodules."""
        log = git_dir.parent / "git.log"
        args = [f"--git-dir={git_dir}", "ls-tree", "-rz", "--full-tree", commit]
        files = []
        with self._git(args, log, stdout=subprocess.PIPE) as process:
            # Counted as it arrives: a small repository can list an enormous number of files.
            rest = b""
            while chunk := process.stdout.read(65536):
                *records, rest = (rest + chunk).split(b"\0")
                for record in records:
                    about, name = record.split(b"\t", 1)
                    mode, _, object_id = about.decode().split()
                    try:
                        path = name.decode()
                    except UnicodeDecodeError:
                        raise SourceError(f"{name!r}: the name is not valid UTF-8") from None
                    if mode == SUBMODULE:
                        raise SourceError(f"{path!r} is a submodule, which is not supported")
                    files.append((path, mode, object_id))
                if len(files) > source.MAX_ENTRIES:
                    raise SourceError(f"there are more than {source.MAX_ENTRIES} files")
            self._finish(process, log, commit)
        return files

    def _read(self, files: list[tuple[str, str, str]], git_dir: Path) -> Iterator[Entry]:
        log = git_dir.parent / "git.log"
        # Git reads its requests from a file, so neither side can block the other by waiting.
        requests = git_dir.parent / "requests"
        requests.write_text("".join(f"{object_id}\n" for _, _, object_id in files), "ascii")
        args = [f"--git-dir={git_dir}", "cat-file", "--batch"]
        total = 0
        with (
            requests.open("rb") as stdin,
            self._git(args, log, stdin=stdin, stdout=subprocess.PIPE) as process,
        ):
            for path, mode, _ in files:
                header = process.stdout.readline().split()
                if len(header) != 3 or header[1] != b"blob":
                    raise SourceError(f"Git could not read {path!r}")
                size = int(header[2])
                if size > self._max_file:
                    raise SourceError(f"{path!r} is larger than {self._max_file} bytes")
                total += size
                if total > self._max_unpacked:
                    raise SourceError(f"the files unpack to more than {self._max_unpacked} bytes")
                data = process.stdout.read(size)
                if len(data) != size or process.stdout.read(1) != b"\n":
                    raise SourceError(f"Git could not read {path!r}")
                yield Entry(path, mode, data)
                del data  # not to hold one file while reading the next

    def _environment(self, authorize: bool) -> dict[str, str]:
        """For a Git that takes no settings from the caller, the user or the system."""
        env = {
            name: value
            for name, value in os.environ.items()
            if not name.upper().startswith("GIT_") and name.upper() != "SSH_ASKPASS"
        }
        settings = [
            ("credential.helper", ""),
            ("core.hooksPath", os.devnull),
            ("http.followRedirects", "false"),  # which could take the token to another host
            ("gc.auto", "0"),  # it would carry on in the background while the folder is removed
            ("maintenance.auto", "false"),
        ]
        if authorize and self._token:
            header = f"Authorization: Basic {_basic(self._token)}"
            settings.append((f"http.{self._web}/.extraHeader", header))
        for number, (key, value) in enumerate(settings):
            env[f"GIT_CONFIG_KEY_{number}"] = key
            env[f"GIT_CONFIG_VALUE_{number}"] = value
        env["GIT_CONFIG_COUNT"] = str(len(settings))
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GIT_ALLOW_PROTOCOL"] = self._protocol
        return env

    @contextmanager
    def _git(
        self,
        args: list[str],
        log: Path,
        *,
        authorize: bool = False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
    ) -> Iterator[subprocess.Popen]:
        """Run Git, and see that it has ended on leaving. Its errors go to the log file."""
        with log.open("wb") as stderr:
            try:
                process = subprocess.Popen(
                    ["git", *args],
                    env=self._environment(authorize),
                    stdin=stdin,
                    stdout=stdout,
                    stderr=stderr,
                    start_new_session=os.name != "nt",  # a group of its own, to kill as one
                )
            except OSError as error:
                raise SourceError(f"cannot run git: {error}") from error
        try:
            yield process
        finally:
            if process.poll() is None:
                _kill(process)
            process.wait()
            if process.stdout:
                process.stdout.close()

    def _finish(
        self, process: subprocess.Popen, log: Path, what: str, timeout: float | None = None
    ) -> None:
        """Wait for Git to succeed, or raise SourceError."""
        try:
            status = process.wait(timeout)
        except subprocess.TimeoutExpired:
            _kill(process)
            raise SourceError(
                f"fetching {what} did not finish within the time limit of {timeout:g} seconds"
            ) from None
        if status == 0:
            return
        said = self._said(log)
        raise SourceError(f"{_git_problem(said, what)}\n{said}")

    def _said(self, log: Path) -> str:
        """The end of what Git wrote, as one line without secrets or the server's paths."""
        with log.open("rb") as file:
            start = max(0, file.seek(0, os.SEEK_END) - LOG_WINDOW)
            file.seek(start)
            text = file.read().decode(errors="replace")
        # Control characters go first, as removing them could put a secret together.
        text = " ".join(text.splitlines()).replace("\t", " ")
        text = "".join(c for c in text if unicodedata.category(c)[0] != "C")
        hidden = dict.fromkeys(_spellings(log.parent), "<scratch>")
        if self._token:
            alone = base64.b64encode(self._token.encode()).decode()
            hidden |= dict.fromkeys((self._token, _basic(self._token), alone), "***")
        for old in sorted(hidden, key=len, reverse=True):
            text = text.replace(old, hidden[old])
        if start:  # reading may have begun inside one of them, which then matched nothing
            text = text[max(map(len, hidden)) :]
        # Cut only now: a cut through a secret would leave a part that nothing matches.
        return text[-LOG_SHOWN:].strip()


def _basic(token: str) -> str:
    return base64.b64encode(f"x-access-token:{token}".encode()).decode()


def _spellings(work: Path) -> set[str]:
    """The ways Git may write the work folder and the scratch folder around it."""
    found = {str(work), work.as_posix()}
    for folder in (work, work.parent):
        for full in (os.path.abspath(folder), os.path.realpath(folder)):
            if os.path.dirname(full) != full:  # a bare root is part of every path
                found |= {full, Path(full).as_posix()}
    return found


def _check_repo(repo: str) -> None:
    if not re.fullmatch(REPO_PATTERN, repo) or repo.split("/")[1] in (".", ".."):
        raise SourceError(f"{repo!r} is not a repository as owner/name")


def _check_ref(ref: str) -> None:
    if (
        not 0 < len(ref) <= 255
        or ref == "."  # it would drop out of the URL
        or ref.startswith("-")
        or ".." in ref
        or any(c.isspace() or c in "~^:\\" or unicodedata.category(c)[0] == "C" for c in ref)
    ):
        raise SourceError(f"{ref!r} is not a usable commit, branch or tag (ref)")


def _api_problem(response: httpx.Response, what: str) -> str:
    status = response.status_code
    if status == 429 or (
        status == 403
        and (
            response.headers.get("x-ratelimit-remaining") == "0"
            or "retry-after" in response.headers
            or "rate limit" in response.text.lower()
        )
    ):
        return RATE_LIMITED
    if status in (401, 403):
        return REFUSED.format(what=what)
    if status in (404, 409, 422):  # 409: the repository is empty. 422: no such commit.
        return NOT_FOUND.format(what=what)
    if status >= 500:
        return f"{UNREACHABLE} (HTTP {status})"
    return f"GitHub answered HTTP {status} for {what}. Has the repository been renamed?"


def _git_problem(said: str, what: str) -> str:
    """A plain message for what Git wrote when it failed."""
    text = said.lower()
    status = re.search(r"returned error: (\d{3})", text)
    status = int(status[1]) if status else None
    if status == 429 or "rate limit" in text:
        return RATE_LIMITED
    if status in (401, 403) or "authentication failed" in text or "could not read user" in text:
        return REFUSED.format(what=what)
    if status == 404 or re.search("repository .* not found|not our ref|remote ref", text):
        return NOT_FOUND.format(what=what)
    unreachable = re.search("unable to access|could not resolve host", text)
    if status >= 500 if status else unreachable:
        return UNREACHABLE
    return f"Git failed on {what}"


def _kill(process: subprocess.Popen) -> None:
    """End Git and the helpers it started, which would otherwise keep running."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _remove(folder: Path) -> None:
    """Remove a scratch folder. A failure is logged, so that it hides no other error."""

    def writable_first(function, path, error):
        if function is os.open:  # it takes more than a path: leave it to the next attempt
            raise error
        # Git makes its object files read-only, and Windows does not delete those.
        os.chmod(path, os.stat(path).st_mode | stat.S_IWRITE)
        function(path)

    for _ in range(20):
        try:
            shutil.rmtree(folder, onexc=writable_first)
            return
        except FileNotFoundError:
            return
        except OSError as error:
            failure = error
            time.sleep(0.1)  # Windows holds a killed process's files for a moment
    logger.warning("could not remove the scratch folder %s: %s", folder, failure)

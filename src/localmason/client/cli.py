"""The localmason command, which is also installed as lmason.

Loading httpx, pydantic and websockets takes about a second. The functions import what needs them,
so that --help does not wait for it and Ctrl+C in that second is handled like any other.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from localmason.client.api import Api, Timing
    from localmason.client.output import Display, Output
    from localmason.client.snapshot import Snapshot
    from localmason.protocol import BuildRequest, BuildView

SERVER_TROUBLE = 120
TIMED_OUT = 121
CANCELLED = 122
BAD_REQUEST = 123
NOT_FINISHED = 124
INTERRUPTED = 130
TERMINATED = 143
LISTED = 100  # untracked files that are named before an upload
SECOND_PRESS = 2  # seconds after Ctrl+C in which another one does not cut the cleaning up short
UPLOAD_PREFIX = "localmason-upload-"  # of the temporary folders
UPLOAD_KEPT = 24 * 3600  # seconds, after which one was left behind by a client that was killed
# As in protocol.State, which would have to be loaded.
STATES = ("queued", "preparing", "running", "passed", "failed", "timed_out", "cancelled", "error")

TIMING: Timing | None = None  # tests set it

RESULT_CODES = """\
exit codes:
  0        the build passed
  1-255    the build failed: the exit code of its command, or 1 if it has none
  120      the server cannot be reached or failed, or could not run the build
  121      the build timed out
  122      the build was cancelled
  123      wrong usage, settings, key or request
  124      the build is not finished yet (status only)
  130      stopped with Ctrl+C, which leaves the build as it is
  143      told to stop by the system (SIGTERM), which leaves the build as it is
A command can use the same codes, so the last line of the output names the state."""
REQUEST_CODES = """\
exit codes:
  0        the request worked: this says nothing about the result of a build
  120      the server cannot be reached or failed
  123      wrong usage, settings, key or request
  130      stopped with Ctrl+C
  143      told to stop by the system (SIGTERM)"""
CHECK_CODES = """\
exit codes:
  0        there is such a pass
  1        there is none
  120      the server cannot be reached or failed
  123      wrong usage, settings, key or request, or no such commit
  130      stopped with Ctrl+C
  143      told to stop by the system (SIGTERM)"""
SETTINGS = """\
settings, from the environment:
  LOCALMASON_URL   address of the server, such as http://server:8090
  LOCALMASON_KEY   your key for it"""
EXCLUDE_HELP = (
    "leave out untracked files that match, which may be given several times. A pattern without "
    '"/" matches a file or folder name anywhere, and one with "/" a path from the root of the '
    'repository. A folder that matches is left out with all that is in it. "*" does not match '
    '"/", a pattern that ends in "/" matches only folders, and "**" is refused. Changes to '
    "tracked files are always sent"
)


class _WrongUsage(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    """Explains wrong usage without ending the program."""

    def error(self, message: str) -> None:
        raise _WrongUsage(f"{message}. See: {self.prog} --help")


class _Version(argparse.Action):
    """Reads the version only when it is asked for."""

    def __call__(self, parser: argparse.ArgumentParser, *_: object) -> None:
        from importlib.metadata import version

        print(parser.prog, version("localmason"))
        parser.exit()


@dataclass
class Session:
    """One call of the client."""

    args: argparse.Namespace
    command: list[str]
    output: Output
    api: Api
    display: Display
    build: BuildView | None = None  # the last that is known of it
    asked: str | None = None  # what was sent to the server and is not confirmed

    def end(self, view: BuildView) -> int:
        """Print the build as the result of the call."""
        from localmason.client.output import show_build

        self.build = view
        if self.output.as_json:
            self.output.json(view.model_dump(mode="json"))
        else:
            show_build(self.output, view)
        return exit_code(view)


def exit_code(view: BuildView) -> int:
    from localmason.protocol import State

    match view.state:
        case State.PASSED:
            return 0
        case State.FAILED:
            return view.exit_code if 1 <= (view.exit_code or 0) <= 255 else 1
        case State.TIMED_OUT:
            return TIMED_OUT
        case State.CANCELLED:
            return CANCELLED
        case State.ERROR:
            return SERVER_TROUBLE
    return NOT_FINISHED


# The commands


def run(session: Session) -> int:
    from localmason.client.api import Refused

    args, api = session.args, session.api
    if args.github is not None:
        if args.tracked_only or args.exclude or args.allow_secret:
            raise Refused("--tracked-only, --exclude and --allow-secret are only for --files")
        repo, _, ref = args.github.partition("@")
        if not ref or repo.count("/") != 1 or repo.startswith("/") or repo.endswith("/"):
            raise Refused("--github needs owner/name@ref, where ref is a commit, branch or tag")
        request = _request(session, {"kind": "github", "repo": repo, "ref": ref})
        api.check()
        session.output.notice(f"asking the server to build {repo}@{ref}")
        _submit(session, request, None)
    else:
        # Before anything is sent, although the tree is not known yet.
        _request(session, {"kind": "files", "tree": "0" * 40, "head": None, "dirty": True})
        api.check()
        with _upload_folder() as folder:
            snapshot = _snapshot(session, folder / "source.zip")
            source = {
                "kind": "files",
                "tree": snapshot.tree,
                "head": snapshot.head,
                "dirty": snapshot.dirty,
            }
            _submit(session, _request(session, source), snapshot.zip_path)
    session.output.notice(f"the server has accepted build {session.build.id}")
    if args.detach:
        session.end(session.build)
        return 0
    return _follow(session)


@contextmanager
def _upload_folder() -> Iterator[Path]:
    import tempfile

    from localmason.client.api import Refused

    _remove_old_uploads()
    try:
        folder = tempfile.TemporaryDirectory(prefix=UPLOAD_PREFIX, ignore_cleanup_errors=True)
    except OSError as error:
        raise Refused(f"cannot use the temporary folder: {error}") from None
    with folder as name:
        yield Path(name)


def _remove_old_uploads() -> None:
    """Remove what this user's clients that were killed have left. Trouble with it is no matter."""
    import re
    import shutil
    import tempfile

    with suppress(OSError), os.scandir(tempfile.gettempdir()) as entries:
        for entry in entries:
            # As tempfile makes the names. A link could lead anywhere, and is none of ours.
            if (
                not re.fullmatch(re.escape(UPLOAD_PREFIX) + "[a-z0-9_]{8}", entry.name)
                or entry.is_junction()
                or not entry.is_dir(follow_symlinks=False)
            ):
                continue
            with suppress(OSError):
                facts = entry.stat(follow_symlinks=False)
                mine = os.name == "nt" or facts.st_uid == os.getuid()
                if mine and time.time() - facts.st_mtime > UPLOAD_KEPT:
                    shutil.rmtree(entry.path, ignore_errors=True)


def _request(session: Session, source: dict) -> BuildRequest:
    from uuid import uuid4

    from pydantic import ValidationError

    from localmason.client.api import Refused
    from localmason.protocol import COMMAND_ARGUMENTS, COMMAND_BYTES, BuildRequest

    if not session.command[0]:
        raise Refused("the command is empty")
    try:
        return BuildRequest(
            request_id=uuid4(),
            project=session.args.project,
            command=session.command,
            source=source,
        )
    except ValidationError as error:
        first = error.errors()[0]
        if first["loc"][0] == "command" and first["type"] in ("too_long", "value_error"):
            raise Refused(
                f"the command is too long: it may have {COMMAND_ARGUMENTS} arguments and "
                f"{COMMAND_BYTES} bytes in all"
            ) from None
        where = ".".join(map(str, first["loc"]))
        raise Refused(f"the request is not valid: {where}: {first['msg']}") from None


def _snapshot(session: Session, out: Path) -> Snapshot:
    from localmason.client.snapshot import take_snapshot
    from localmason.source import SourceError

    args, notice = session.args, session.output.notice
    folder = Path(args.files)
    notice(f"collecting the files of the Git repository at {folder.absolute()}")
    try:
        snapshot = take_snapshot(
            folder,
            out,
            tracked_only=args.tracked_only,
            exclude=args.exclude,
            allow_secret=args.allow_secret,
        )
    except SourceError:
        time.sleep(0.1)  # Ctrl+C ends Git as well, and that may be noticed first
        raise
    for path in snapshot.skipped:
        notice(f"not sent, as it is a Git repository of its own: {path}")
    for path in snapshot.untracked[:LISTED]:
        notice(f"untracked file that is sent: {path}")
    if (more := len(snapshot.untracked) - LISTED) > 0:
        notice(f"and {more} more untracked files")
    changes = "with uncommitted changes" if snapshot.dirty else "as committed"
    notice(
        f"sending {snapshot.files} files {changes}, {snapshot.size / 1e6:.1f} MB zipped, "
        f"tree {snapshot.tree}"
    )
    return snapshot


def _submit(session: Session, request: BuildRequest, source: Path | None) -> None:
    from localmason.client.api import ClientError

    session.asked = "the build"
    session.display.activity = "sending the build, and waiting for the server to accept it"
    try:
        session.build = session.api.submit(request, source)
    except ClientError as error:
        hint = (
            "It is not known whether the build was queued all the same: "
            f"see {session.output.program} list"
            if error.uncertain
            else "The build was not queued"
        )
        error.args = (f"{error}. {hint}",)
        raise
    session.asked = None


def _follow(session: Session) -> int:
    from localmason.client.api import ClientError
    from localmason.protocol import FINAL, BuildView

    api, build_id = session.api, session.build.id
    try:
        for item in api.follow(build_id):
            if isinstance(item, BuildView):
                session.build = item
            session.display.show(item)
    except ClientError as error:
        if session.build.state not in FINAL:
            raise
        session.output.notice(f"the log is not complete here: {error}")
    session.display.end()
    view = session.build
    try:
        view = api.get(build_id)
    except ClientError as error:  # the result is known all the same
        session.output.notice(f"could not get the last lines of the log: {error}")
    return session.end(view)


def status(session: Session) -> int:
    return session.end(session.api.get(session.args.id))


def watch(session: Session) -> int:
    session.build = session.api.get(session.args.id)
    return _follow(session)


def logs(session: Session) -> int:
    from localmason.protocol import FINAL

    output, api = session.output, session.api
    view = api.get(session.args.id)
    offset = 0
    while not output.failure:
        chunk = api.logs(view.id, offset)
        session.display.show(chunk)
        offset = chunk.next_offset
        if chunk.complete or not chunk.text:
            break
    session.display.end()
    if view.state not in FINAL:
        output.notice(f"build {view.id} was not finished: this is its log so far")
    return SERVER_TROUBLE if output.failure and not output.reader_left else 0


def cancel(session: Session) -> int:
    from localmason.client.api import Unavailable
    from localmason.protocol import FINAL

    session.asked = "the cancel"
    try:
        view = session.api.cancel(session.args.id)
    except Unavailable as error:
        if error.uncertain:
            error.args = (f"{error}. It is not known whether the build was told to stop",)
        raise
    session.asked = None
    session.end(view)
    if view.state not in FINAL:
        session.output.notice(f"build {view.id} was told to stop, which can take a moment")
    return 0


def list_builds(session: Session) -> int:
    from localmason.client.output import show_list

    args = session.args
    views = session.api.list(args.project, args.state, args.limit)
    if session.output.as_json:
        session.output.json({"builds": [view.model_dump(mode="json") for view in views]})
    elif views:
        show_list(session.output, views)
    else:
        session.output.line("There are no such builds.")
    return 0


def check(session: Session) -> int:
    from localmason.client.snapshot import tree_of

    args, output = session.args, session.output
    tree = tree_of(Path.cwd(), args.commit)
    session.api.check()
    view = session.api.find_pass(args.project, tree, session.command)
    if output.as_json:
        build = view and view.model_dump(mode="json")
        output.json({"passed": view is not None, "tree": tree, "build": build})
    elif view:
        output.line(f"Passed: build {view.id} ran this command on the files of {args.commit}")
    else:
        output.line(
            f"No pass: no build passed with this command on the files of {args.commit} "
            f"(tree {tree}) and the present settings of the project"
        )
    return 0 if view else 1


# The program


def _build_id(text: str) -> int:
    if not (text.isascii() and text.isdecimal()) or len(text) > 18:
        raise argparse.ArgumentTypeError(f"{text!r} is not the number of a build")
    return int(text)


def _limit(text: str) -> int:
    if not (text.isascii() and text.isdecimal()) or not 1 <= int(text[:9]) <= 200:
        raise argparse.ArgumentTypeError("must be from 1 to 200")
    return int(text[:9])


def _parse(program: str, options: list[str], command: list[str] | None) -> argparse.Namespace:
    """Raises _WrongUsage, and SystemExit after --help or --version."""
    try:
        "".join([*options, *(command or [])]).encode()
    except UnicodeEncodeError:  # as Linux passes on a byte that is not UTF-8
        raise _WrongUsage("an argument holds something that is not valid Unicode text") from None
    parser = _Parser(
        prog=program,
        description="Run commands on a LocalMason build server and see their results.",
        epilog=f"{SETTINGS}\n\nEach command explains its exit codes: {program} run --help",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument("--version", action=_Version, nargs=0, help="show the version and exit")
    commands = parser.add_subparsers(title="commands", metavar="command", required=True)

    def add(call, name: str, help: str, codes: str, usage: str = "", as_json: bool = True):
        sub = commands.add_parser(
            name,
            help=help,
            description=f"{help[0].upper()}{help[1:]}.",
            usage=f"{program} {name} {usage}" if usage else None,
            epilog=f"{codes}\n\n{SETTINGS}",
            formatter_class=argparse.RawDescriptionHelpFormatter,
            allow_abbrev=False,
        )
        sub.set_defaults(call=call, takes_command=bool(usage), prog=sub.prog)
        if as_json:
            sub.add_argument(
                "--json",
                action="store_true",
                help="print one JSON object to standard output and nothing else there",
            )
        return sub

    sub = add(
        run,
        "run",
        "run a command on the server, and follow it to its result",
        f"{RESULT_CODES}\nWith --detach, 0 means only that the build was queued.",
        "--project NAME (--files FOLDER | --github OWNER/NAME@REF) [options] -- COMMAND ...",
    )
    sub.add_argument("--project", required=True, metavar="NAME", help="as the server knows it")
    source = sub.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--files",
        metavar="FOLDER",
        help="send the Git repository around this folder with its uncommitted changes, and "
        "untracked files that are not ignored",
    )
    source.add_argument(
        "--github",
        metavar="OWNER/NAME@REF",
        help="have the server fetch a commit, branch or tag from GitHub",
    )
    sub.add_argument("--tracked-only", action="store_true", help="leave out all untracked files")
    sub.add_argument("--exclude", action="append", default=[], metavar="PATTERN", help=EXCLUDE_HELP)
    sub.add_argument(
        "--allow-secret",
        action="append",
        default=[],
        metavar="PATH",
        help="send this untracked file although its name looks like it holds a secret. The path "
        "is from the root of the repository, and may be given several times",
    )
    sub.add_argument(
        "--detach", action="store_true", help="return once the build is queued, without its result"
    )

    for call, name, help, codes, as_json in (
        (status, "status", "show the state of a build, or its result", RESULT_CODES, True),
        (
            watch,
            "watch",
            "follow a build from the start of its log to its result",
            RESULT_CODES,
            True,
        ),
        (logs, "logs", "print the log of a build as far as it goes", REQUEST_CODES, False),
        (cancel, "cancel", "cancel a queued or running build", REQUEST_CODES, True),
    ):
        sub = add(call, name, help, codes, as_json=as_json)
        sub.add_argument("id", type=_build_id, metavar="ID", help="the number of the build")

    sub = add(list_builds, "list", "list the latest builds, newest first", REQUEST_CODES)
    sub.add_argument("--project", metavar="NAME", help="only of this project")
    sub.add_argument("--state", choices=STATES, help="only in this state")
    sub.add_argument("--limit", type=_limit, default=20, metavar="N", help="at most so many: 20")

    sub = add(
        check,
        "check",
        "ask whether a command has passed on the files of a commit of the repository around the "
        "current folder",
        CHECK_CODES,
        "COMMIT --project NAME [--json] -- COMMAND ...",
    )
    sub.add_argument("commit", metavar="COMMIT", help="a commit, branch or tag")
    sub.add_argument("--project", required=True, metavar="NAME", help="as the server knows it")
    args = parser.parse_args(options)
    if args.takes_command and not command:
        raise _WrongUsage(
            f'the command to run is missing: put it after "--". See: {args.prog} --help'
        )
    if command is not None and not args.takes_command:
        raise _WrongUsage(f'nothing may follow "--" here. See: {args.prog} --help')
    return args


def _connect() -> Api:
    from localmason.client.api import Api, Refused

    values = {name: os.environ.get(name, "") for name in ("LOCALMASON_URL", "LOCALMASON_KEY")}
    if missing := [name for name, value in values.items() if not value]:
        raise Refused(f"{' and '.join(missing)} must be set in the environment")
    return Api(values["LOCALMASON_URL"], values["LOCALMASON_KEY"], timing=TIMING)


class _Stop:
    """Raises KeyboardInterrupt for Ctrl+C and for SIGTERM, so that both clean up.

    People press Ctrl+C more than once, and the second one must not stop the cleaning up.
    """

    def __init__(self) -> None:
        self.exit_code = INTERRUPTED
        self.call: _Call | None = None  # once there is one to explain it
        self._last = float("-inf")
        self._before: dict[int, object] = {}

    def _stop(self, number: int, frame: object) -> None:
        if time.monotonic() - self._last >= SECOND_PRESS:
            self._last = time.monotonic()
            self.exit_code = INTERRUPTED if number == signal.SIGINT else TERMINATED
            raise KeyboardInterrupt

    def __enter__(self) -> _Stop:
        if threading.current_thread() is threading.main_thread():
            for number in (signal.SIGINT, signal.SIGTERM):
                # Whoever ignores or handles one of them has a reason for it.
                before = signal.getsignal(number)
                if before in (signal.SIG_DFL, signal.default_int_handler):
                    self._before[number] = before
                    signal.signal(number, self._stop)
        return self

    def __exit__(self, *_: object) -> None:
        # Once stopped, the program is about to end, and nothing may change its exit code.
        stopped = self._last != float("-inf")
        for number, before in self._before.items():
            signal.signal(number, signal.SIG_IGN if stopped else before)


@dataclass
class _Call:
    """What is known when something goes wrong."""

    output: Output
    args: argparse.Namespace | None  # None if they are wrong
    session: Session | None = None

    def fail(self, message: str) -> None:
        """Explain why there is no result. What is known of a build is said as well."""
        from localmason.client.output import finished
        from localmason.protocol import FINAL

        output, build = self.output, self.session and self.session.build
        output.notice(message)
        if output.as_json:
            known = build.model_dump(mode="json") if build else {}
            output.json(known | {"error": message})
        elif build and self.args.call in (run, watch):
            output.line(
                finished(build)
                if build.state in FINAL
                else f"The result of build {build.id} is not known: it was {build.state} "
                "when last heard of"
            )

    def interrupted(self) -> str:
        from localmason.protocol import FINAL

        session, program = self.session, self.output.program
        if session and session.asked:
            return (
                f"stopped before the server confirmed {session.asked}, so it is not known "
                f"whether it took it: see {program} list"
            )
        if session and session.build and self.args.call in (run, watch):
            build = session.build
            if build.state in FINAL:
                return f"stopped. Build {build.id} has ended: see {program} status {build.id}"
            return (
                f"stopped following. Build {build.id} goes on. To follow it again: "
                f"{program} watch {build.id}. To cancel it: {program} cancel {build.id}"
            )
        if self.args and self.args.call is run:
            return "stopped before a build was sent to the server"
        return "stopped"


def _start(stop: _Stop, program: str, options: list[str], command: list[str] | None) -> int:
    args = wrong = None
    try:
        args = _parse(program, options, command)
    except _WrongUsage as error:
        wrong = str(error)
    from localmason.client.output import Output

    output = Output(program, sys.stdout, sys.stderr, as_json="--json" in options)
    output.secret = os.environ.get("LOCALMASON_KEY", "")
    call = stop.call = _Call(output, args)
    if wrong:
        call.fail(wrong)
        return BAD_REQUEST
    return _run(call, command or [])


def _run(call: _Call, command: list[str]) -> int:
    from localmason.client.api import Refused, Unavailable
    from localmason.client.output import Display
    from localmason.source import SourceError

    output = call.output
    try:
        with _connect() as api:
            display = Display(output)
            api.notice, api.idle = display.notice, display.tick
            call.session = Session(call.args, command, output, api, display)
            return call.args.call(call.session)
    except Unavailable as error:
        if call.session and (build := call.session.build):
            error = (
                f"{error}. Build {build.id} may still be running: "
                f"see {output.program} watch {build.id}"
            )
        call.fail(str(error))
        return SERVER_TROUBLE
    except (Refused, SourceError) as error:
        call.fail(str(error))
        return BAD_REQUEST
    except Exception as error:
        import traceback

        output.trace(traceback.format_exc())
        call.fail(f"unexpected error in the client: {type(error).__name__}: {error}")
        return SERVER_TROUBLE


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # Taken apart here, so that nothing after the first "--" is read as an option.
    split = argv.index("--") if "--" in argv else len(argv)
    options, command = argv[:split], argv[split + 1 :] if split < len(argv) else None
    program = "lmason" if Path(sys.argv[0]).stem.lower() == "lmason" else "localmason"
    with _Stop() as stop:
        try:
            try:
                return _start(stop, program, options, command)
            except SystemExit as end:  # after --help or --version
                _flush(program)
                return end.code or 0
        except KeyboardInterrupt:
            if stop.call:
                stop.call.fail(stop.call.interrupted())
            else:
                _say(program, options, "stopped")
            return stop.exit_code
        except Exception as error:  # _run explains all others
            broken = "cannot start, as its installation seems broken"
            what = broken if isinstance(error, ImportError) else "unexpected error in the client"
            _say(program, options, f"{what}: {type(error).__name__}: {error}")
            return SERVER_TROUBLE


def _flush(program: str) -> None:
    try:
        sys.stdout.flush()
    except (OSError, ValueError, AttributeError):  # its reader has left, or there is none
        from localmason.client.output import Output

        Output(program, sys.stdout, None, as_json=False).flush()


def _say(program: str, options: list[str], message: str) -> None:
    """Say it without Output, which is not loaded: that takes as long as the rest, or fails."""
    with suppress(OSError, ValueError, AttributeError):
        print(f"{program}: {' '.join(message.split())}", file=sys.stderr, flush=True)
    with suppress(OSError, ValueError, AttributeError):
        if "--json" in options:
            print(json.dumps({"error": message}), flush=True)


if __name__ == "__main__":
    sys.exit(main())

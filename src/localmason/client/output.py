"""What the client prints: the log and the result to standard output, notices to standard error."""

import errno
import json
import os
import re
import shlex
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any, TextIO

from localmason.client.api import duration
from localmason.protocol import FINAL, BuildDetail, BuildView, LogChunk, State

QUIET = 30  # seconds without output, after which a notice says that it goes on
PROGRESS_PAUSE = 5  # seconds between notices of progress
SEQUENCE_LIMIT = 4096  # characters: anything longer is not a control sequence
COMMAND_WIDTH = 200  # characters of a command that are shown
TAIL = 30  # lines of the log of a failed build, in which each step of a progress bar is one

# A sequence never holds a line break, so that one without an end cannot hide what follows it.
_CONTROL = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"  # colours and the cursor
    r"|\x1b[\]PX^_][^\x07\x1b\n]*(?:\x07|\x1b\\)"  # titles, links and other text for a terminal
    r"|\x1b[ -/]*[0-OQ-WYZ\\`-~]"
    r"|[\x00-\x08\x0b-\x1f\x7f-\x9f]"
)
# The end of a text that may be the beginning of one of these, or of a line break.
_UNFINISHED = re.compile(
    r"(?:(?:\x1b\[|\x9b)[0-?]*[ -/]*|\x1b[\]PX^_][^\x07\x1b\n]*\x1b?|\x1b[ -/]*|\r)\Z"
)


class Cleaner:
    """Removes the control codes from a text that comes in parts, however it is split."""

    def __init__(self) -> None:
        self._held = ""

    def feed(self, text: str) -> str:
        text = self._held + text
        end = _UNFINISHED.search(text, max(0, len(text) - SEQUENCE_LIMIT))
        self._held = end[0] if end else ""
        return self.clean(text[: end.start()] if end else text)

    def end(self) -> str:
        text, self._held = self._held, ""
        return self.clean(text)

    @staticmethod
    def clean(text: str) -> str:
        # A lone \r goes back to the start of a line, as progress bars do: here it ends the line.
        return _CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))


def one_line(text: str) -> str:
    """Text of the server that is part of a line."""
    return " ".join(_CONTROL.sub("", text).split())


def _enable_codes(stream: TextIO) -> bool:
    """An older Windows console shows control codes as text until it is asked not to."""
    import ctypes
    import msvcrt

    console = ctypes.windll.kernel32
    try:
        handle = ctypes.c_void_p(msvcrt.get_osfhandle(stream.fileno()))
    except (OSError, ValueError):
        return False
    mode = ctypes.c_ulong()
    known = console.GetConsoleMode(handle, ctypes.byref(mode))
    return bool(known and console.SetConsoleMode(handle, mode.value | 4))


class _Stream:
    """An output that never raises: a reader may close it, and a console may lack a character."""

    def __init__(self, stream: TextIO | None):
        self._stream = stream
        self.at_start = True  # of a line
        self.failure: OSError | ValueError | None = None
        with suppress(AttributeError, ValueError, OSError):
            stream.reconfigure(errors="replace")
            # Windows would give a pipe or file an old encoding, in which the marks of a test
            # that passed and one that failed both become "?".
            if not stream.isatty() and not os.environ.get("PYTHONIOENCODING"):
                stream.reconfigure(encoding="utf-8")

    @property
    def terminal(self) -> bool:
        """Whether this is a terminal that understands control codes."""
        if self._stream is None or self._stream.closed or not self._stream.isatty():
            return False
        return os.name != "nt" or _enable_codes(self._stream)

    def write(self, text: str) -> None:
        if text and self._stream is not None and not self.failure:
            self._try(lambda: self._stream.write(text))
            self.flush()
            self.at_start = text.endswith("\n")

    def flush(self) -> None:
        if self._stream is not None and not self.failure:
            self._try(self._stream.flush)

    def _try(self, action: Callable[[], object]) -> None:
        try:
            action()
        except (OSError, ValueError) as error:
            self.failure = error
            with suppress(OSError, ValueError):  # or Python fails on what is left when it ends
                nowhere = os.open(os.devnull, os.O_WRONLY)
                os.dup2(nowhere, self._stream.fileno())
                os.close(nowhere)

    @property
    def reader_left(self) -> bool:
        # Windows reports a closed pipe as an invalid argument.
        return isinstance(self.failure, OSError) and self.failure.errno in (
            errno.EPIPE,
            errno.EINVAL,
        )


class Output:
    def __init__(self, program: str, out: TextIO | None, err: TextIO | None, *, as_json: bool):
        self.program = program
        self.as_json = as_json
        self.secret = ""  # the key, which is taken out of all that is not a build's own output
        self._out = _Stream(out)
        self.terminal = self._out.terminal
        self._err = _Stream(err)
        self._said_failure = False
        self._said_json = False
        self._broke_line = False  # by the last notice, where the build's output stands in one

    def _without_key(self, text: str) -> str:
        # Anything shorter is no key, and may be part of any word.
        return text.replace(self.secret, "[key]") if len(self.secret) >= 8 else text

    def _write(self, text: str) -> None:
        self._out.write(text)
        self._broke_line = self._broke_line and not text
        if self._out.failure and not self._said_failure:
            self._said_failure = True
            why = "its reader has closed it" if self._out.reader_left else self._out.failure
            self.notice(f"cannot write to standard output any more: {why}")

    @property
    def failure(self) -> OSError | ValueError | None:
        """Why standard output takes nothing any more."""
        return self._out.failure

    @property
    def reader_left(self) -> bool:
        return self._out.reader_left

    def raw(self, text: str) -> None:
        """Output of a build."""
        self._write(text)

    def reset_colours(self) -> None:
        at_start = self._out.at_start
        self._write("\x1b[0m")
        self._out.at_start = at_start

    def line(self, text: str = "") -> None:
        if not self.as_json:
            start = "" if self._out.at_start else "\n"
            self._write(f"{start}{self._without_key(text)}\n")

    def json(self, value: dict[str, Any]) -> None:
        if self._said_json:  # as when Ctrl+C is pressed right after the result
            return
        self._said_json = True
        # In ASCII, so that it is whole in any encoding.
        self._write(self._without_key(json.dumps(value)) + "\n")

    def _write_error(self, text: str) -> None:
        # Both outputs may go to one place, as with 2>&1, and then this must not split a line.
        start = "" if self._out.at_start or self._broke_line else "\n"
        self._broke_line = True
        if self.terminal:  # elsewhere the line of standard output goes on, as it may stand alone
            self._out.at_start = True
        self._err.write(f"{start}{self._without_key(text)}")

    def notice(self, text: str) -> None:
        self._write_error(f"{self.program}: {one_line(text)}\n")

    def flush(self) -> None:
        self._out.flush()

    def trace(self, text: str) -> None:
        self._write_error(text)


class Display:
    """Shows a build while it is followed."""

    def __init__(self, output: Output, clock: Callable[[], float] = time.monotonic):
        self._output = output
        self._clock = clock
        self._cleaner = None if output.terminal else Cleaner()
        self._last = clock()  # when anything was shown
        self._last_progress = float("-inf")
        self._shown: tuple | None = None
        self._progress: tuple | None = None
        self._view: BuildView | None = None
        self.activity = "waiting for the server"

    def notice(self, text: str) -> None:
        self._output.notice(text)
        self._last = self._clock()

    def show(self, item: BuildView | LogChunk) -> None:
        if isinstance(item, BuildView):
            self._show_state(item)
        elif not self._output.as_json:
            self._output.raw(self._cleaner.feed(item.text) if self._cleaner else item.text)
            self._last = self._clock()

    def _show_state(self, view: BuildView) -> None:
        self._view = view
        shown = (view.state, view.position, view.waiting_reason, view.step, _collecting(view))
        if view.state not in FINAL and shown != self._shown:
            self.notice(unfinished(view))
            self._progress = (view.progress, view.progress_message)  # which it names
        self._shown = shown
        self._show_progress()

    def _show_progress(self) -> None:
        view = self._view
        # That files are collected was said with the state, and no progress comes after it.
        if view.progress is None or view.state in FINAL or _collecting(view):
            return
        progress = (view.progress, view.progress_message)
        now = self._clock()
        if progress != self._progress and now - self._last_progress >= PROGRESS_PAUSE:
            self._progress = progress
            self._last_progress = now
            self.notice(f"build {view.id}: {_progress(view)}, {_elapsed(view)}")

    def tick(self) -> None:
        """To be called often while there is nothing to show."""
        if self._view:
            self._show_progress()
        if self._clock() - self._last >= QUIET:
            goes_on = self._view and self._view.state not in FINAL
            self.notice(unfinished(self._view) if goes_on else f"still {self.activity}")

    def end(self) -> None:
        if self._cleaner:
            self._output.raw(self._cleaner.end())
        elif not self._output.as_json:
            self._output.reset_colours()  # or one of the build would go on


def _elapsed(view: BuildView) -> str:
    since = view.started_at or view.created_at
    passed = duration(((view.finished_at or datetime.now(UTC)) - since).total_seconds())
    return f"{passed} since it {'started' if view.started_at else 'was queued'}"


def _progress(view: BuildView) -> str:
    return f"{view.progress}% {one_line(view.progress_message or '')}".strip()


def _step(step: str) -> str:
    """'command', or 'setup 2'."""
    return "the command" if step == "command" else step.replace("setup", "setup command")


def _collecting(view: BuildView) -> bool:
    """Whether the command has passed, and the server is packing the files to keep."""
    return view.state is State.RUNNING and view.exit_code == 0 and bool(view.progress_message)


def unfinished(view: BuildView) -> str:
    """The state of a build that is not finished, in one line."""
    details = []
    if view.state is State.QUEUED:
        details.append(f"position {view.position}")
        if view.waiting_reason:
            details.append(one_line(view.waiting_reason))
    elif _collecting(view):
        details.append(one_line(view.progress_message))
    elif view.step:
        details.append(_step(view.step))
        if view.progress is not None:
            details.append(_progress(view))
    details.append(_elapsed(view))
    return f"build {view.id} is {view.state}: {', '.join(details)}"


def finished(view: BuildView) -> str:
    """The result of a build in one line, which always names the state."""
    reason = one_line(view.reason or "")
    if view.state is State.FAILED:
        code = None if view.exit_code is None else f"exit code {view.exit_code}"
        why = ", ".join(filter(None, (code, reason))) or "without an exit code"
        return f"Build {view.id} failed: {why}"
    if view.state is State.TIMED_OUT:
        return f"Build {view.id} timed out: it reached the time limit of its project"
    if view.state is State.CANCELLED:
        return f"Build {view.id} was cancelled{f': {reason}' if reason else ''}"
    if view.state is State.ERROR:
        return (
            f"Build {view.id} ended in error, so its command has no result: "
            f"{reason or 'the server gave no reason'}"
        )
    return f"Build {view.id} {view.state}"


def not_fetched(view: BuildView, reason: str) -> str:
    """The same for a build that passed, but whose files are not there."""
    return f"Build {view.id} passed, but its files were not fetched: {one_line(reason)}"


def _files(view: BuildView) -> str:
    if kept := view.artifacts:
        until = kept.expires_at.astimezone().strftime("%Y-%m-%d %H:%M")
        return f"{kept.files} kept on the server until {until}, {kept.size / 1e6:.1f} MB zipped"
    return f"none kept: {one_line(view.artifacts_reason or 'the server gave no reason')}"


def _source(view: BuildView) -> str:
    if view.source_kind == "github":
        text = f"{view.repo}, commit {view.commit}"
    else:
        text = f"uploaded files, {'with uncommitted changes' if view.dirty else 'as committed'}"
    return f"{text}, tree {view.tree}" if view.tree else text


def _command(view: BuildView) -> str:
    text = one_line(shlex.join(view.command))
    return text if len(text) <= COMMAND_WIDTH else f"{text[:COMMAND_WIDTH]}..."


def show_build(output: Output, view: BuildView, no_files: str | None = None) -> None:
    """A build and its state, which is the last line. no_files says why its files could not be
    fetched."""
    unsuccessful = view.state in (State.FAILED, State.TIMED_OUT, State.ERROR)
    tail = view.tail if isinstance(view, BuildDetail) else []
    if unsuccessful and tail:
        lines = [part for line in tail for part in Cleaner.clean(line.rstrip("\r")).split("\n")]
        lines = lines[-TAIL:]
        output.line()
        output.line(f"--- last {len(lines)} lines of the log ---")
        for line in lines:
            output.line(line)
        output.line("--- end of the log ---")
    output.line()
    output.line(f"Project:   {one_line(view.project)}")
    output.line(f"Command:   {_command(view)}")
    output.line(f"Source:    {one_line(_source(view))}")
    if view.state in FINAL:
        if view.started_at and view.finished_at:
            took = duration((view.finished_at - view.started_at).total_seconds())
            output.line(f"Duration:  {took}")
        if view.state is not State.PASSED:
            if view.step:
                output.line(f"Step:      {_step(view.step)}")
            if view.exit_code is not None:
                output.line(f"Exit code: {view.exit_code}")
        if view.log_cut:
            output.line("Log:       cut off at its size limit")
        if view.artifacts_requested and view.state is State.PASSED:
            output.line(f"Files:     {_files(view)}")
        output.line(f"Full log:  {output.program} logs {view.id}")
        output.line(finished(view) if no_files is None else not_fetched(view, no_files))
    else:
        text = unfinished(view)
        output.line(text[0].upper() + text[1:])


def show_list(output: Output, views: list[BuildView]) -> None:
    rows = [("BUILD", "STATE", "PROJECT", "CREATED", "SOURCE", "COMMAND")]
    for view in views:
        created = view.created_at.astimezone().strftime("%Y-%m-%d %H:%M")
        source = f"{view.source_kind} {(view.commit or view.tree or '')[:10]}".strip()
        rows.append(
            (str(view.id), view.state, one_line(view.project), created, source, _command(view)[:60])
        )
    widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
    for row in rows:
        cells = (cell.ljust(width) for cell, width in zip(row, widths, strict=True))
        output.line("  ".join(cells).rstrip())

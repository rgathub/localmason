"""Build logs: one UTF-8 file for each build, read by byte offset while it grows."""

import codecs
import io
import os
import re
import threading
from pathlib import Path

LINE_LIMIT = 1000  # characters: a longer line is not a progress line
TAIL_WINDOW = 256 * 1024  # how much of the end of a log tail() looks at
MIN_READ = 4  # bytes: the longest character, so that a read always gets somewhere

PROGRESS = re.compile(r"##progress ([0-9]{1,3})(?: (.*))?")


def _skip_partial(data: bytes) -> int:
    """How many bytes at the start belong to a character that began before."""
    start = 0
    while start < min(3, len(data)) and data[start] & 0xC0 == 0x80:
        start += 1
    return start


def _whole(data: bytes) -> bytes:
    """Without a character at the end that is not complete."""
    for back in range(1, min(4, len(data) + 1)):
        byte = data[-back]
        if byte & 0xC0 == 0x80:
            continue
        length = 1 if byte < 0x80 else 2 if byte < 0xE0 else 3 if byte < 0xF0 else 4
        return data[:-back] if length > back else data
    return data


class LogFile:
    """The log of one build. Only one LogFile may write to it, and any number may read.

    What is written goes through one decoder, so the borders of the chunks do not matter.
    """

    def __init__(self, path: Path, cap: int = 200 * 1024**2):
        self._path = path
        self._cap = cap
        self._notice = (
            f"\n[localmason: the log was cut here, at its limit of {cap} bytes]\n".encode()
        )
        self._lock = threading.Lock()
        self._file: io.BufferedWriter | None = None
        self._begin()
        self.cut = self._ends_cut()

    def _begin(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._line = ""  # the unfinished last line, for progress

    def _ends_cut(self) -> bool:
        size = self.size
        if size < len(self._notice) + self._cap - 3:  # a character may not have fitted
            return False
        with self._path.open("rb") as file:
            file.seek(max(0, size - len(self._notice)))
            return file.read() == self._notice

    @property
    def size(self) -> int:
        try:
            return self._path.stat().st_size
        except FileNotFoundError:
            return 0

    def write(self, data: bytes) -> list[tuple[int, str]]:
        """Add output, and return the progress lines that it completed."""
        with self._lock:
            return self._add(self._decoder.decode(data))

    def end(self) -> list[tuple[int, str]]:
        """Finish an incomplete character and line, as at the end of a step's output."""
        with self._lock:
            found = self._add(self._decoder.decode(b"", final=True))
            if progress := self._progress(self._line):
                found.append(progress)
            self._begin()
            self._close()
            return found

    def close(self) -> None:
        """Let go of the file, and leave the unfinished end as it is."""
        with self._lock:
            self._close()

    def _close(self) -> None:
        if self._file:
            self._file.close()
            self._file = None

    def rewind(self, offset: int) -> None:
        """Drop everything after the offset, for output that will be written again."""
        with self._lock:
            self._close()
            self._begin()
            if offset < self.size:
                os.truncate(self._path, max(0, offset))
            self.cut = self._ends_cut()

    def _add(self, text: str) -> list[tuple[int, str]]:
        if text and not self.cut:
            self._append(text.encode())
        found = []
        *complete, rest = text.split("\n")
        for part in complete:
            if progress := self._progress(self._line + part):
                found.append(progress)
            self._line = ""
        self._line = (self._line + rest)[: LINE_LIMIT + 1]
        return found

    @staticmethod
    def _progress(line: str) -> tuple[int, str] | None:
        if len(line) > LINE_LIMIT:
            return None
        match = PROGRESS.fullmatch(line.removesuffix("\r"))
        if not match or int(match[1]) > 100:
            return None
        return int(match[1]), match[2] or ""

    def _append(self, data: bytes) -> None:
        if self._file is None:
            self._file = self._path.open("ab")
        room = self._cap - self._file.tell()
        if len(data) > room:
            data = _whole(data[:room]) + self._notice
            self.cut = True
        self._file.write(data)
        self._file.flush()

    def _read(self, offset: int, limit: int) -> bytes:
        try:
            with self._path.open("rb") as file:
                file.seek(offset)
                return file.read(limit)
        except FileNotFoundError:
            return b""

    def read(self, offset: int, limit: int = 262144) -> tuple[str, int]:
        """The text from a byte offset, and the offset after it.

        An offset inside a character moves to the next one. An offset past the end stays as
        it is: after a server restart the log may still have to grow back to it.
        """
        offset = max(0, offset)
        data = self._read(offset, max(limit, MIN_READ))
        start = _skip_partial(data)
        data = _whole(data[start:])
        return data.decode(errors="replace"), offset + start + len(data)

    def tail(self, lines: int = 30) -> list[str]:
        """The last lines, of which the first may be cut short if they are very long."""
        if lines <= 0:
            return []
        text, _ = self.read(self.size - TAIL_WINDOW, TAIL_WINDOW)
        found = text.removesuffix("\n").split("\n") if text else []
        return [line.removesuffix("\r") for line in found[-lines:]]

import io
import itertools
import random
import threading

import pytest

from localmason.server.logs import LogFile

NOTICE = "\n[localmason: the log was cut here, at its limit of {} bytes]\n"


@pytest.fixture
def path(tmp_path):
    return tmp_path / "7.log"


@pytest.fixture(autouse=True)
def closed_afterwards(monkeypatch):
    logs, make = [], LogFile.__init__

    def noted(log, *args, **kwargs):
        logs.append(log)
        make(log, *args, **kwargs)

    monkeypatch.setattr(LogFile, "__init__", noted)
    yield
    for log in logs:
        log.close()


def everything(log, limit=262144):
    text, offset = "", 0
    while True:
        part, following = log.read(offset, limit)
        if not part:
            assert following == offset
            return text
        text += part
        offset = following


def test_a_log_that_does_not_exist_yet(path):
    log = LogFile(path)
    assert (log.size, log.cut, log.tail()) == (0, False, [])
    assert log.read(0) == ("", 0)
    assert not path.exists()


def test_offsets_are_bytes(path):
    log = LogFile(path)
    log.write("aé\n".encode())
    log.write(b"end")
    assert path.read_bytes() == "aé\nend".encode()
    assert log.size == 7
    assert log.read(0) == ("aé\nend", 7)
    assert log.read(4) == ("end", 7)
    assert log.read(7) == ("", 7)


def test_invalid_bytes_are_replaced(path):
    log = LogFile(path)
    log.write(b"a\xff\xfeb\n")
    assert log.read(0)[0] == "a\ufffd\ufffdb\n"
    assert log.size == len("a\ufffd\ufffdb\n".encode())


def test_a_character_split_over_two_writes_is_kept_whole(path):
    log = LogFile(path)
    data = "x€y".encode()
    log.write(data[:2])
    assert log.read(0) == ("x", 1)
    log.write(data[2:])
    assert log.read(0) == ("x€y", 5)


def test_an_unfinished_character_at_the_end_shows_as_replaced(path):
    log = LogFile(path)
    log.write(b"x\xe2\x82")
    log.end()
    assert log.read(0)[0] == "x\ufffd"
    log.write(b"y")  # the next step begins cleanly
    assert log.read(0)[0] == "x\ufffdy"


@pytest.mark.parametrize("limit", [1, 2, 3, 4, 5, 7])
def test_reads_never_split_a_character(path, limit):
    text = "a€é😀b" * 5
    log = LogFile(path)
    log.write(text.encode())
    assert everything(log, limit) == text


@pytest.mark.parametrize(
    ("offset", "expected"), [(1, "€b"), (2, "b"), (3, "b"), (4, "b"), (-3, None)]
)
def test_an_offset_inside_a_character_or_before_the_start(path, offset, expected):
    log = LogFile(path)
    log.write("a€b".encode())
    assert log.read(offset) == ("a€b" if expected is None else expected, 5)


def test_an_offset_past_the_end_waits_there(path):
    """After a restart the log is played again, and a reader may be ahead of it."""
    log = LogFile(path)
    log.write(b"abc")
    assert log.read(100) == ("", 100)


def test_an_unfinished_character_on_disk_is_left_for_the_next_read(path):
    log = LogFile(path)
    path.write_bytes(b"ab" + "€".encode()[:2])
    assert log.read(0) == ("ab", 2)
    assert log.read(2) == ("", 2)


def test_tail(path):
    log = LogFile(path)
    log.write(b"".join(b"line %d\r\n" % n for n in range(50)) + b"no newline")
    assert log.tail(3) == ["line 48", "line 49", "no newline"]
    assert len(log.tail()) == 30
    assert len(log.tail(100)) == 51
    assert log.tail(0) == []


def test_tail_keeps_empty_lines_and_odd_separators(path):
    log = LogFile(path)
    log.write("one\n\ntwo\x0b\u2028still two\n".encode())
    assert log.tail() == ["one", "", "two\x0b\u2028still two"]


def test_tail_of_very_long_lines_reads_only_the_end(path):
    log = LogFile(path)
    log.write("é".encode() * 500_000)
    [line] = log.tail()
    assert set(line) == {"é"} and len(line) < 500_000


# Progress


@pytest.mark.parametrize(
    ("line", "found"),
    [
        (b"##progress 40 halfway\n", [(40, "halfway")]),
        (b"##progress 40 halfway\r\n", [(40, "halfway")]),
        (b"##progress 0\n", [(0, "")]),
        (b"##progress 100 all done\n", [(100, "all done")]),
        (b"##progress 400\n", []),
        (b"##progress 101 x\n", []),
        (b"##progress -1 x\n", []),
        (b"##progress 4x\n", []),
        ("##progress ٤٠ x\n".encode(), []),
        (b" ##progress 40 x\n", []),
        (b"##progress 40 " + b"x" * 5000 + b"\n", []),
        (b"##progress 1 a\nb\n##progress 2 c\n", [(1, "a"), (2, "c")]),
    ],
)
def test_progress(path, line, found):
    assert LogFile(path).write(line) == found
    split = LogFile(path.with_name("split.log"))
    pieces = [split.write(line[n : n + 1]) for n in range(len(line))]
    assert list(itertools.chain(*pieces)) == found


def test_progress_waits_for_the_end_of_its_line(path):
    log = LogFile(path)
    assert log.write(b"##progress 4") == []
    assert log.write(b"0 half") == []
    assert log.end() == [(40, "half")]
    assert log.end() == []


# The cap


def test_the_cap(path):
    log = LogFile(path, cap=10)
    log.write(b"0123456789")
    assert (log.size, log.cut) == (10, False)
    log.write(b"x")
    expected = "0123456789" + NOTICE.format(10)
    assert log.cut and log.read(0) == (expected, len(expected)) and log.size == len(expected)
    assert log.write(b"more\n##progress 40 on\n") == [(40, "on")]
    log.end()
    assert log.size == len(expected) and path.read_text() == expected


def test_the_cap_does_not_split_a_character(path):
    log = LogFile(path, cap=4)
    log.write("ab€".encode())
    log.write(b"c")
    assert log.read(0)[0] == "ab" + NOTICE.format(4)


def test_a_cut_log_is_known_as_cut_when_opened_again(path):
    LogFile(path, cap=4).write("ab€".encode())
    again = LogFile(path, cap=4)
    assert again.cut
    size = again.size
    again.rewind(size)  # where a step begins that started after the cut
    again.write(b"more")
    assert again.cut and again.size == size
    again.rewind(1)
    assert (again.cut, again.size) == (False, 1)


# Rewinding


def test_rewind_forgets_what_came_after(path):
    log = LogFile(path)
    log.write(b"setup\n")
    offset = log.size
    log.write(b"##progress 5\xe2")
    log.rewind(offset)
    assert log.read(0)[0] == "setup\n"
    assert log.write(b"##progress 6 x\n") == [(6, "x")]
    assert log.read(0)[0] == "setup\n##progress 6 x\n"


def test_rewind_past_the_end_adds_nothing(path):
    log = LogFile(path)
    log.write(b"abc")
    log.rewind(10)
    log.write(b"d")
    assert path.read_bytes() == b"abcd"


def test_replaying_gives_the_same_file_whatever_the_chunks(path):
    rng = random.Random(7)
    pieces = [b"a", b"\n", b"\r\n", "é€😀".encode(), b"##progress 40 x\n"]
    pieces += [b"\xff", b"\xe2\x82", b"\xf0\x9f", b"\xed\xa0\x80"]
    for _ in range(100):
        data = b"".join(rng.choices(pieces, k=rng.randrange(1, 40)))
        cap = rng.randrange(1, 120)
        log = LogFile(path, cap)
        log.rewind(0)
        log.write(b"before\n")
        log.end()
        start = log.size
        found = [*log.write(data), *log.end()]
        first = path.read_bytes()
        log = LogFile(path, cap)
        log.rewind(start)
        rest, again = data, []
        while rest:
            size = rng.randrange(1, 6)
            again += log.write(rest[:size])
            rest = rest[size:]
        again += log.end()
        assert path.read_bytes() == first
        assert again == found
        # The same if a server got part of the way, and the next one is given all of it again.
        log.rewind(start)
        got = rng.randrange(len(data) + 1)
        log.write(data[:got])
        if got == len(data):
            log.end()
        log.close()
        log = LogFile(path, cap)
        log.replay(start)
        again = log.write(data[:5]) + log.write(data[5:]) + log.end()
        assert again == found
        assert path.read_bytes() == first
        log.close()


def test_reading_while_writing(path):
    text = "a€é😀\n" * 3000
    data = text.encode()
    log = LogFile(path)
    written = threading.Event()

    def write():
        for start in range(0, len(data), 7):
            log.write(data[start : start + 7])
        log.end()
        written.set()

    writer = threading.Thread(target=write)
    writer.start()
    seen, offset = "", 0
    while not (written.is_set() and offset >= log.size):
        part, offset = LogFile(path).read(offset, 1000)
        seen += part
    writer.join()
    assert seen == text


def test_a_file_that_fails_to_close_is_not_used_again(path):
    class Full(io.BufferedWriter):
        def close(self):
            super().close()
            raise OSError("no space left on device")

    log = LogFile(path)
    log.write(b"one\n")
    log.close()
    log._file = Full(path.open("ab", buffering=0))
    with pytest.raises(OSError, match="no space"):
        log.close()
    log.write(b"two\n")
    assert log.read(0)[0] == "one\ntwo\n"

"""The client, against a real server on a local port with a stand-in for Docker.

Where exit codes, streams or Ctrl+C are the point, the client runs in a process of its own.
"""

# ruff: noqa: F811 - the fixtures are imported
import ast
import errno
import io
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import tomllib
import zipfile
from contextlib import closing, suppress
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from importlib.metadata import version
from pathlib import Path

import pytest
from test_app import serve, server, uploads  # noqa: F401
from test_engine import LOW_DISK, PATIENCE, TREE, until
from test_snapshot import commit_all, init, no_developer_settings, write  # noqa: F401
from test_source import git

from localmason import source
from localmason.client import cli, files, snapshot
from localmason.client.api import Api, Refused, Timing, Unavailable, _Follower, check_url, duration
from localmason.client.output import Cleaner, Display, Output, show_build
from localmason.protocol import (
    COMMAND_BYTES,
    FINAL,
    Artifacts,
    BuildDetail,
    BuildView,
    LogChunk,
    State,
)
from localmason.server import artifacts
from localmason.source import SourceError

QUICK = Timing(
    step=0.02, connect=3, answer=3, retry=0.05, retry_most=0.1, lookup=0.4, submit=1, submit_busy=2,
    poll=0.05, lost=1,
)  # fmt: skip
GITHUB = ("--project", "example", "--github", "owner/name@main")
RUN = ("run", *GITHUB, "--", "test")
CLIENT = str(Path(__file__).with_name("client.py"))


class Relay:
    """Stands between the client and the server, and decides about each connection.

    rule(head, number) gets the first lines of a request and how many of its kind came before.
    It returns None to pass everything on, bytes to answer with, or how many bytes of the answer
    to pass on before the connection is cut, which comes after the server has given all of it.
    """

    def __init__(self, port, rule=lambda head, number: None):
        self.target = port
        self.rule = rule
        self.heads = []
        self.live = []  # the clients' ends of the live connections
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self._accept, daemon=True).start()

    def count(self, start):
        return sum(head.startswith(start) for head in list(self.heads))

    def _accept(self):
        while True:
            try:
                sock, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=[sock], daemon=True).start()

    def _serve(self, client):
        with client:
            try:
                with suppress(OSError):
                    self._answer(client)
            finally:
                end(client)

    def _answer(self, client):
        data = b""
        while b"\r\n\r\n" not in data:
            if not (more := client.recv(65536)):
                return
            data += more
        head, _, body = data.partition(b"\r\n\r\n")
        text = head.decode("latin-1")
        kind = text.split("?")[0].split(" HTTP")[0]
        number = self.count(kind)
        self.heads.append(text)
        verdict = self.rule(text, number)
        if isinstance(verdict, bytes):
            length = int((re.findall(r"(?i)content-length: (\d+)", text) or [0])[0])
            while len(body) < length:
                body += client.recv(65536)
            client.sendall(verdict)
            return
        events = "upgrade: websocket" in text.lower()
        if events:
            self.live.append(client)
        if not events:  # so that each request gets a connection of its own
            head = re.sub(rb"(?i)\r\nconnection: [^\r]*", b"", head) + b"\r\nConnection: close"
        with socket.create_connection(("127.0.0.1", self.target)) as upstream:
            upstream.sendall(head + b"\r\n\r\n" + body)
            gone = threading.Event()
            threading.Thread(target=pump, args=[client, upstream, gone], daemon=True).start()
            left = float("inf") if verdict is None else verdict
            while data := upstream.recv(65536):
                passed = data if left == float("inf") else data[:left]
                left -= len(passed)
                if passed:
                    client.sendall(passed)
                if left <= 0 and events:
                    return
            if left > 0:  # or closing it could throw away what was sent
                client.shutdown(socket.SHUT_WR)
                gone.wait(PATIENCE)

    def cut(self):
        for sock in self.live:
            end(sock)

    def close(self):
        end(self.sock)
        self.sock.close()


def end(sock):
    """Closing alone does nothing on Linux while another thread waits for the socket."""
    with suppress(OSError):  # there is no connection any more, or never was one
        sock.shutdown(socket.SHUT_RDWR)


def pump(come, go, gone):
    with suppress(OSError):
        while data := come.recv(65536):
            go.sendall(data)
    gone.set()


def answer(status, body=b'{"error": "said by the relay"}', *headers):
    lines = [f"HTTP/1.1 {status} x", f"Content-Length: {len(body)}", "Connection: close", *headers]
    return "\r\n".join([*lines, "", ""]).encode() + body


@pytest.fixture(autouse=True)
def same_signals():
    """A client that was stopped ignores further signals, and it may have run in this process."""
    before = {number: signal.getsignal(number) for number in (signal.SIGINT, signal.SIGTERM)}
    yield
    for number, handler in before.items():
        signal.signal(number, handler)


@pytest.fixture
def web(server, monkeypatch):
    with serve(server) as web:
        monkeypatch.setenv("LOCALMASON_URL", f"http://127.0.0.1:{web.port}")
        monkeypatch.setenv("LOCALMASON_KEY", server.key)
        monkeypatch.setattr(cli, "TIMING", QUICK)
        yield web


@pytest.fixture
def relay(web, monkeypatch):
    made = []

    def start(rule):
        made.append(Relay(web.port, rule))
        monkeypatch.setenv("LOCALMASON_URL", made[-1].url)
        return made[-1]

    yield start
    for one in made:
        one.close()


@pytest.fixture
def client(web, server, capsys):
    """Runs the client in this process: its exit code, output and notices."""

    def run(*args):
        capsys.readouterr()
        code = cli.main(args)
        out, err = capsys.readouterr()
        assert server.key not in out + err
        assert "Traceback" not in err
        return code, out, err

    return run


def start(*args, before=(), timing=QUICK, **options):
    """The client in a process of its own."""
    options.setdefault("stdout", subprocess.PIPE)
    options.setdefault("stderr", subprocess.PIPE)
    env = os.environ | {"TEST_TIMING": json.dumps(asdict(timing))} | options.pop("env", {})
    return subprocess.Popen([sys.executable, CLIENT, *before, *args], env=env, **options)


def finish(process, given=None):
    out, err = process.communicate(given, timeout=PATIENCE)
    return process.returncode, out.decode(errors="replace"), err.decode(errors="replace")


def until_running(server, build_id=1):
    """A build that is only about to be submitted."""
    until(lambda: (view := server.view(build_id)) and view.state is State.RUNNING)


def last(text):
    return text.splitlines()[-1]


# Results and exit codes


@pytest.mark.parametrize(
    ("script", "code", "words"),
    [
        ({}, 0, "Build 1 passed"),
        ({"exit_code": 7}, 7, "Build 1 failed: exit code 7"),
        ({"exit_code": 123}, 123, "Build 1 failed: exit code 123"),
        ({"exit_code": 137, "oom": True}, 137, "Build 1 failed: exit code 137, out of memory"),
        ({"broken_output": True}, 120, "Build 1 ended in error, so its command has no result: "),
    ],
)
def test_the_result_of_a_build(client, server, script, code, words):
    server.runner.script(1, 1, output=[b"some output"], **script)
    status, out, err = finish(start(*RUN))
    assert (status, last(out)[: len(words)]) == (code, words), err
    assert "some output\n" in out.replace("\r", "")
    assert server.key not in out + err
    for command in (("status", "1"), ("watch", "1")):
        again = client(*command)
        assert (again[0], last(again[1])) == (code, last(out))


@pytest.mark.parametrize(
    ("state", "exit_code", "code", "word"),
    [
        (State.PASSED, 0, 0, "passed"),
        (State.FAILED, 1, 1, "failed"),
        (State.FAILED, 255, 255, "failed"),
        (State.FAILED, 256, 1, "failed"),
        (State.FAILED, 0, 1, "failed"),
        (State.FAILED, -1, 1, "failed"),
        (State.FAILED, None, 1, "failed"),
        (State.TIMED_OUT, None, 121, "timed out"),
        (State.TIMED_OUT, 0, 121, "timed out"),
        (State.CANCELLED, None, 122, "cancelled"),
        (State.CANCELLED, 0, 122, "cancelled"),
        (State.ERROR, None, 120, "error"),
        (State.ERROR, 0, 120, "error"),
        (State.QUEUED, None, 124, "queued"),
        (State.PREPARING, None, 124, "preparing"),
        (State.RUNNING, None, 124, "running"),
    ],
)
def test_the_code_and_last_line_of_every_state(web, client, server, state, exit_code, code, word):
    if state is State.PREPARING:
        server.github.block = True
        server.submit_github()
        server.until_state(1, state)
    elif state is State.RUNNING:
        server.runner.script(1, 1, block=True)
        server.submit()
        server.until_state(1, state)
    else:
        server.free = 0
        server.submit()
    if state in FINAL:
        server.store.finish(1, state, exit_code=exit_code, reason="disk limit")
    status, out, _ = client("status", "1")
    assert status == code and word in last(out)
    status, out, _ = client("status", "1", "--json")
    assert status == code and json.loads(out)["state"] == state
    server.github.block = False


def test_a_failure_is_explained(client, server):
    lines = [f"line {n}" for n in range(40)]
    server.runner.script(1, 1, output=["\n".join(lines).encode()], exit_code=7)
    code, out, _ = client(*RUN)
    assert code == 7
    result = out.split("--- last 30 lines of the log ---\n")[1]
    tail, facts = result.split("--- end of the log ---\n")
    assert tail.splitlines() == lines[-30:]
    assert "Exit code: 7\n" in facts and "Step:      the command\n" in facts
    assert f"Source:    owner/name, commit {'c' * 40}, tree {TREE}\n" in facts
    build = server.view(1)
    took = duration((build.finished_at - build.started_at).total_seconds())
    assert f"\nDuration:  {took}\n" in facts
    assert "Full log:  localmason logs 1\n" in facts
    assert last(facts) == "Build 1 failed: exit code 7"


def test_the_step_that_failed(client, server):
    server.close()
    server.project(setup=(("install",), ("prepare",)))
    server.start()
    with serve(server) as web:
        os.environ["LOCALMASON_URL"] = f"http://127.0.0.1:{web.port}"
        server.runner.script(1, 2, exit_code=3)
        code, out, _ = client(*RUN)
    assert code == 3 and "Step:      setup command 2\n" in out


def test_a_cancelled_and_a_timed_out_build_that_are_followed(client, server):
    for build_id, end in ((1, "cancel"), (2, "time")):
        server.runner.script(build_id, 1, block=True)
        process = start(*RUN)
        until_running(server, build_id)
        if end == "cancel":
            assert client("cancel", "1")[0] == 0
        else:
            server.now += timedelta(days=1)
        code, out, _ = finish(process)
        assert (code, "cancelled" in last(out)) == (
            (122, True) if end == "cancel" else (121, False)
        )
    assert "timed out" in last(out)


def test_everything_after_the_dashes_is_sent_unchanged(web, server):
    words = ["python", "--json", "--project", "x", "", "a b", 'q"\\', "--", "-h", "é*", "$HOME"]
    code, out, _ = finish(start("run", *GITHUB, "--", *words))
    assert code == 0 and last(out) == "Build 1 passed"
    assert server.view(1).command == words


def test_detach_returns_once_the_build_is_queued(client, server):
    server.runner.script(1, 1, block=True)
    code, out, _ = client("run", *GITHUB, "--detach", "--", "test")
    assert code == 0
    assert re.match("Build 1 is (queued|preparing|running): ", last(out))
    code, out, _ = client("run", *GITHUB, "--detach", "--json", "--", "test")
    assert code == 0 and json.loads(out)["id"] == 2


def test_the_state_of_a_build_that_waits(client, server):
    server.free = 0
    server.submit()
    server.submit()
    server.until_waiting(2, LOW_DISK)
    code, out, _ = client("status", "2")
    assert code == 124
    assert last(out).startswith(f"Build 2 is queued: position 2, {LOW_DISK}, ")


def test_the_server_says_why_it_cancelled_a_build(client, server):
    server.free = 0
    server.submit()
    server.store.finish(1, State.CANCELLED, reason="the account bob is disabled")
    for command in ("status", "watch"):
        code, out, _ = client(command, "1")
        assert code == 122
        assert last(out) == "Build 1 was cancelled: the account bob is disabled"


def test_cancel(client, server):
    server.free = 0
    server.submit()
    code, out, _ = client("cancel", "1")
    assert code == 0 and last(out) == "Build 1 was cancelled"
    code, out, err = client("cancel", "1")
    assert (code, out) == (123, "") and "already finished: cancelled" in err


def test_logs(client, server):
    text = "é€\U0001f600\n" * 200_000  # several answers long
    server.runner.script(1, 1, output=[text.encode()], block=True)
    server.submit()
    until(lambda: server.store.get(1).log_size == len(text.encode()))
    code, out, err = client("logs", "1")
    assert code == 0 and out == text and "not finished" in err
    server.runner.release(1, 1)
    server.finished(1)
    code, out, err = client("logs", "1")
    assert (code, out, err) == (0, text, "")


def test_list(client, server):
    assert client("list")[1] == "There are no such builds.\n"
    server.submit()
    server.submit(command=("a", "b c"))
    server.finished(1)
    server.finished(2)
    code, out, _ = client("list")
    heading, *rows = out.splitlines()
    assert code == 0 and heading.split()[:2] == ["BUILD", "STATE"]
    assert [row.split()[:3] for row in rows] == [
        ["2", "passed", "example"],
        ["1", "passed", "example"],
    ]
    assert rows[0].endswith("a 'b c'")
    assert len(client("list", "--limit", "1")[1].splitlines()) == 2
    assert client("list", "--state", "failed")[1] == "There are no such builds.\n"
    assert client("list", "--project", "other")[1] == "There are no such builds.\n"
    code, out, _ = client("list", "--json")
    assert code == 0 and [build["id"] for build in json.loads(out)["builds"]] == [2, 1]


# JSON


def test_json_is_one_object_and_nothing_else(web, server):
    server.runner.script(1, 1, output=[b"caf\xc3\xa9 output\n"], exit_code=7)
    code, out, _ = finish(start("run", *GITHUB, "--json", "--", "test"))
    result = json.loads(out)
    assert code == 7 and (result["state"], result["exit_code"]) == ("failed", 7)
    assert result["tail"] == ["café output"]
    assert BuildDetail.model_validate(result).id == 1
    code, out, _ = finish(start("run", *GITHUB, "--json", "--", "test"))
    assert code == 0 and json.loads(out)["tail"] == []


@pytest.mark.parametrize(
    "args",
    [
        ("status", "99"),
        ("status",),
        ("status", "x"),
        ("nothing",),
        ("run", "--project", "nope", "--github", "owner/name@main"),
        ("run", *GITHUB, "--files", "."),
        ("logs", "1"),
    ],
)
def test_json_of_a_refusal(client, args):
    code, out, _ = client(*args, "--json", *(["--", "test"] if args[0] == "run" else []))
    assert code == 123 and list(json.loads(out)) == ["error"]


def test_json_when_the_server_is_lost(client, server, relay):
    server.runner.script(1, 1, block=True)
    gone = threading.Event()
    between = relay(lambda head, number: answer(500) if gone.is_set() else None)

    def go():
        until(lambda: between.live)
        gone.set()
        between.cut()

    threading.Thread(target=go).start()
    code, out, _ = client("run", *GITHUB, "--json", "--", "test")
    result = json.loads(out)
    assert code == 120 and result["id"] == 1 and "watch 1" in result["error"]
    assert result["state"] in ("queued", "preparing", "running")


# Wrong usage and settings


@pytest.mark.parametrize(
    ("args", "words"),
    [
        ((), "command"),
        (("run",), "required"),
        (("run", "--project", "example", "--", "test"), "one of the arguments"),
        (("run", *GITHUB), "missing"),
        (("run", *GITHUB, "--"), "missing"),
        (("run", *GITHUB, "--", ""), "empty"),
        (("run", *GITHUB, "--det", "--", "test"), "--det"),
        (("run", *GITHUB, "test"), "test"),
        (("run", "--project", "example", "--github", "owner/name", "--", "x"), "owner/name@ref"),
        (("run", "--project", "example", "--github", "name@main", "--", "x"), "owner/name@ref"),
        (("run", *GITHUB, "--tracked-only", "--", "x"), "--files"),
        (("run", *GITHUB[:3], "o/n@" + "r" * 300, "--", "x"), "ref"),
        (("run", *GITHUB[:3], "owner/other@main", "--", "x"), "repository"),
        (("run", *GITHUB, "--", "x" * (COMMAND_BYTES + 1)), "too long"),
        (("run", *GITHUB, "--", *["x"] * 1025), "too long"),
        (("status", "1", "--", "x"), "--"),
        (("status", "-1"), "not the number"),
        (("status", "99"), "no build 99"),
        (("watch", "99"), "no build 99"),
        (("cancel", "99"), "no build 99"),
        (("list", "--state", "nice"), "invalid choice"),
        (("list", "--limit", "201"), "1 to 200"),
        (("check", "HEAD", "--project", "example"), "missing"),
    ],
)
def test_wrong_usage(client, server, args, words):
    code, out, err = client(*args)
    assert (code, out) == (123, "")
    line = last(err)
    assert line.startswith("localmason: ") and words in line
    assert server.store.list(server.caller) == []


@pytest.mark.parametrize(
    "args",
    [
        ("run", *GITHUB, "--", "test", "\udcff"),
        ("check", "HEAD", "--project", "example", "--", "\udcff"),
        ("check", "HEAD", "--project", "\udcff", "--", "test"),
        ("list", "--project", "\udcff"),
        ("\udcff",),
    ],
)
def test_an_argument_that_is_not_unicode(client, args):
    """As Linux passes on a byte that is not UTF-8."""
    code, out, err = client(*args)
    assert (code, out) == (123, "")
    assert err == "localmason: an argument holds something that is not valid Unicode text\n"


def test_the_name_it_was_called_by(web):
    scripts = tomllib.loads(Path(__file__).parents[1].joinpath("pyproject.toml").read_text())
    names = scripts["project"]["scripts"]
    assert names["lmason"] == names["localmason"] == "localmason.client.cli:main"
    for name, called in (("lmason", "lmason"), ("/x/lmason.exe", "lmason"), ("cli.py", "")):
        program = called or "localmason"
        code, out, err = finish(start("status", "99", env={"TEST_NAME": name}))
        assert code == 123 and err.startswith(f"{program}: ")
        assert f"See: {program} run --help" in finish(start("run", env={"TEST_NAME": name}))[2]
        code, out, _ = finish(start("run", "--help", env={"TEST_NAME": name}))
        assert code == 0 and out.startswith(f"usage: {program} run ")


@pytest.mark.parametrize("command", ["run", "status", "watch", "logs", "cancel", "list", "check"])
def test_help_explains_the_exit_codes(client, command):
    code, out, _ = client(command, "--help")
    assert code == 0 and "exit codes:" in out and "LOCALMASON_KEY" in out
    if command in ("logs", "cancel", "list"):
        assert "says nothing about the result" in out


@pytest.mark.parametrize(
    "url",
    [
        "server:8090",
        "ftp://server",
        "http://",
        "http://server:x",
        "http://server:99999",
        "http://user:secret@server",
        "http://@server",
        "http://server?key=secret",
        "http://server/?",
        "http://server#secret",
        "http://ser ver",
        "http://server\n",
        "http://server\\@secret",
    ],
)
def test_a_bad_address(client, monkeypatch, url):
    monkeypatch.setenv("LOCALMASON_URL", url)
    code, out, err = client("list")
    assert (code, out) == (123, "") and "LOCALMASON_URL" in err and "secret" not in err


def test_an_address_in_capitals(client, monkeypatch):
    monkeypatch.setenv("LOCALMASON_URL", os.environ["LOCALMASON_URL"].replace("http", "HTTP"))
    code, _, err = client(*RUN)
    assert code == 0 and "lost" not in err and "live updates" not in err


def test_good_addresses():
    for url in (
        "http://server:8090",
        "https://server/mason",
        "http://[::1]:8090",
        "http://1.2.3.4",
    ):
        assert check_url(url) == check_url(f"{url}/") == url


@pytest.mark.parametrize("key", ["lm_a b", "lm_a\n", "lm_é", "lm_\x00"])
def test_a_key_that_cannot_be_sent(key):
    with pytest.raises(Refused, match="LOCALMASON_KEY") as refusal:
        Api("http://server", key)
    assert key not in str(refusal.value)


def test_a_missing_setting(client, monkeypatch):
    monkeypatch.delenv("LOCALMASON_KEY")
    code, out, err = client("list")
    assert (code, out) == (123, "") and "LOCALMASON_KEY must be set" in err


@pytest.mark.parametrize("files", [False, True])
def test_a_wrong_key_is_noticed_before_anything_is_sent(client, relay, repo, monkeypatch, files):
    between = relay(lambda head, number: None)
    monkeypatch.setenv("LOCALMASON_KEY", "lm_wrong")
    code, out, err = client(*(files_run(repo) if files else RUN))
    assert "collecting" not in err
    assert (code, out) == (123, "") and "does not accept the key" in err and "lm_wrong" not in err
    assert between.count("POST") == 0 and between.count("GET") == 1


@pytest.mark.parametrize(
    "reply",
    [
        answer(200, b"<html>"),
        answer(404, b"<html>"),
        answer(404, b'{"error": "Not Found"}'),
        answer(403, b"<html>"),
        answer(302, b"", "Location: http://127.0.0.1:1/"),
    ],
)
def test_another_server_at_the_address(client, relay, reply):
    between = relay(lambda head, number: reply)
    code, out, err = client(*RUN)
    assert (code, out) == (123, "") and "LOCALMASON_URL" in err
    assert len(between.heads) == 1


@pytest.mark.parametrize("body", [b'{"some": "thing"}', b'[{"id": 1}]'])
def test_a_server_whose_answer_does_not_fit_is_not_called_another_one(client, relay, body):
    between = relay(lambda head, number: answer(200, body))
    for args in (RUN, ("list",)):
        code, out, err = client(*args)
        assert (code, out) == (120, "") and "versions may be too far apart" in last(err)
    assert between.count("POST") == 0


# The connection


def closed_port():
    with closing(socket.create_server(("127.0.0.1", 0))) as sock:
        return sock.getsockname()[1]


def test_a_server_that_is_not_there(client, repo, monkeypatch):
    monkeypatch.chdir(repo)
    monkeypatch.setenv("LOCALMASON_URL", f"http://127.0.0.1:{closed_port()}")
    for args in (RUN, ("check", "HEAD", "--project", "example", "--", "test")):
        code, out, err = client(*args)
        assert (code, out) == (120, "") and "no answer from the server" in last(err)


@pytest.mark.parametrize("status", [500, 502, 503])
def test_a_server_that_fails(client, relay, status):
    between = relay(lambda head, number: answer(status))
    code, out, err = client("status", "1")
    assert (code, out) == (120, "") and "said by the relay" in err
    assert len(between.heads) > 1


@pytest.mark.parametrize("status", [400, 401, 404, 409, 411, 413, 422])
def test_a_refusal_is_not_asked_again(client, relay, status):
    between = relay(lambda head, number: answer(status))
    code, _, err = client("status", "1")
    assert code == 123 and "said by the relay" in err and len(between.heads) == 1


def test_neither_proxies_nor_netrc_are_used(client, server, monkeypatch, tmp_path):
    for name in ("HTTP_PROXY", "ALL_PROXY", "WS_PROXY", "http_proxy", "all_proxy", "ws_proxy"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{closed_port()}")
    monkeypatch.delenv("NO_PROXY", raising=False)
    netrc = tmp_path / "netrc"
    netrc.write_text("machine 127.0.0.1 login a password b\n")
    monkeypatch.setenv("NETRC", str(netrc))
    code, _, err = client(*RUN)
    assert code == 0 and "live updates" not in err and "lost" not in err


def test_a_redirect_of_the_live_connection_is_not_followed(client, server, relay):
    other = socket.create_server(("127.0.0.1", 0))
    with closing(other):
        where = f"Location: ws://127.0.0.1:{other.getsockname()[1]}/"
        relay(lambda head, number: answer(302, b"", where) if "events" in head else None)
        assert client(*RUN)[0] == 0
        other.settimeout(0.05)
        with pytest.raises(TimeoutError):
            other.accept()


def posts(rule):
    """A rule for submissions only."""
    return lambda head, number: rule(number) if head.startswith("POST /api/v1/builds ") else None


@pytest.mark.parametrize("files", [False, True])
@pytest.mark.parametrize("trouble", [0, 20, answer(500), answer(408)])
def test_a_submission_is_repeated_and_builds_once(client, server, relay, repo, trouble, files):
    between = relay(posts(lambda number: trouble if number < 2 else None))
    args = ("run", *GITHUB[:2], "--files", str(repo), "--", "test") if files else RUN
    code, out, err = client(*args)
    assert code == 0 and last(out) == "Build 1 passed"
    assert between.count("POST") == 3 and len(server.store.list(server.caller)) == 1
    assert err.count("Trying again") == 1


def test_retry_after_is_respected(client, relay):
    times = []

    def rule(number):
        times.append(time.monotonic())
        return answer(503, b'{"error": "busy"}', "Retry-After: 1") if number == 0 else None

    relay(posts(rule))
    code, _, err = client(*RUN)
    assert code == 0 and times[1] - times[0] >= 1
    assert "busy" in err and "Trying again for up to 2 s" in err


def test_a_short_trouble_after_a_long_wait_is_tried_again(client, relay, monkeypatch):
    """The time for the one does not count for the other."""
    monkeypatch.setattr(cli, "TIMING", replace(QUICK, submit=2, submit_busy=20))
    began = time.monotonic()
    lost = []

    def rule(number):
        if time.monotonic() - began < 2.5:
            return answer(503)
        if len(lost) < 2:
            lost.append(number)
            return 0 if len(lost) == 1 else answer(500)
        return None

    relay(posts(rule))
    code, out, err = client(*RUN)
    assert code == 0 and len(lost) == 2, err


def test_trouble_that_changes_all_the_time_ends(client, relay, monkeypatch):
    monkeypatch.setattr(cli, "TIMING", replace(QUICK, submit=1, submit_busy=1.5))
    relay(posts(lambda number: answer(500 if number % 2 else 503)))
    began = time.monotonic()
    assert client(*RUN)[0] == 120 and 1.5 <= time.monotonic() - began < PATIENCE


def test_a_server_cannot_ask_for_more_time_than_there_is(client, relay, monkeypatch):
    between = relay(lambda head, number: answer(503, b'{"error": "busy"}', "Retry-After: 30"))
    monkeypatch.setattr(cli, "TIMING", replace(QUICK, lookup=0.6))
    began = time.monotonic()
    code, _, err = client("status", "1")
    assert code == 120 and time.monotonic() - began < 15
    assert len(between.heads) == 2 and "Trying again for up to 1 s" in err


def test_how_long_a_silent_server_is_waited_for(client, relay, monkeypatch):
    """A submission gets more time, as the server may have to ask GitHub first."""
    assert (Timing().answer, Timing().answer_submission) == (15, 120)
    monkeypatch.setattr(cli, "TIMING", replace(QUICK, answer=0.3, answer_submission=20, lookup=0))
    over = threading.Event()

    def rule(head, number):
        if "GET /api/v1/builds?" not in head:
            over.wait(1.5 if "POST" in head else PATIENCE)

    relay(rule)
    for args in (("status", "1"), ("logs", "1"), ("cancel", "1"), ("watch", "1")):
        began = time.monotonic()
        code, _, err = client(*args)
        assert code == 120 and time.monotonic() - began < 10 and "timed out" in err
    code, out, err = client("run", *GITHUB, "--detach", "--", "test")
    over.set()
    assert code == 0 and last(out).startswith("Build 1 is "), err


def test_a_busy_server_is_given_more_time(client, relay):
    for status, least in ((500, 1), (503, 2)):
        between = relay(posts(lambda number, status=status: answer(status)))
        began = time.monotonic()
        code, out, err = client(*RUN)
        assert (code, out) == (120, "")
        assert least <= time.monotonic() - began and f"Trying again for up to {least} s" in err
        assert "It is not known whether the build was queued" in last(err)
        assert "said by the relay" in last(err) and between.count("POST") > 3


def test_a_submission_that_the_server_had_no_room_for_was_not_queued(client, server, repo):
    server.free = 0
    code, out, err = client(*files_run(repo))
    assert (code, out) == (120, "") and server.store.list(server.caller) == []
    assert LOW_DISK in last(err) and last(err).endswith("The build was not queued")


def test_no_room_does_not_hide_that_an_earlier_answer_was_lost(client, relay):
    busy = answer(503, b'{"error": "busy"}', "Retry-After: 1")
    relay(posts(lambda number: 0 if number == 0 else busy))
    code, _, err = client(*RUN)
    assert code == 120 and "busy" in last(err)
    assert "It is not known whether the build was queued" in last(err)


def test_a_submission_that_never_arrived_was_not_queued(client, web, relay):
    between = relay(lambda head, number: None)

    def rule(head, number):
        between.close()
        return None

    between.rule = rule
    code, _, err = client(*RUN)
    assert code == 120 and "The build was not queued" in last(err)


def test_a_refusal_after_a_lost_answer_does_not_say_that_nothing_was_queued(client, relay):
    relay(posts(lambda number: 0 if number == 0 else answer(422)))
    code, _, err = client(*RUN)
    assert code == 123 and "It is not known whether the build was queued" in last(err)


def test_a_cancel_whose_answer_was_lost(client, server, relay):
    server.free = 0
    server.submit()
    relay(lambda head, number: 0 if "/cancel" in head and number == 0 else None)
    code, out, _ = client("cancel", "1")
    assert code == 0 and last(out) == "Build 1 was cancelled"


# Following

LONG = "".join(f"{n} é€\U0001f600 x\n" for n in range(60_000))


def following(rule):
    """A rule for the live connections only."""
    return lambda head, number: rule(number) if "/events" in head else None


def log_of(out):
    return out[: out.index("\nProject:   ")]


def test_a_dropped_connection_goes_on_where_it_was(client, server, relay):
    server.runner.script(1, 1, output=[LONG.encode()])
    between = relay(following(lambda number: 300_000 if number < 3 else None))
    code, out, err = client(*RUN)
    assert code == 0 and log_of(out) == LONG
    offsets = [int(o) for head in between.heads for o in re.findall(r"events\?offset=(\d+)", head)]
    assert len(offsets) == 4 and offsets == sorted(set(offsets))
    assert err.count("lost the connection") == 3 and "answers again" in err


@pytest.mark.parametrize("reply", [answer(403), answer(404), answer(200), answer(500), 0, 30])
def test_without_a_live_connection_it_asks_again_and_again(client, server, relay, reply):
    server.runner.script(1, 1, output=[LONG.encode()], exit_code=7)
    between = relay(following(lambda number: reply))
    code, out, _ = client(*RUN)
    assert code == 7 and out.startswith(LONG + "\n--- last 30")
    assert between.count("GET /api/v1/builds/1/events") <= 3


def test_a_connection_that_always_breaks_at_the_same_place(client, server, relay):
    """After the state has arrived, which is no reason to go on like that for ever."""
    server.runner.script(1, 1, output=[LONG.encode()])
    between = relay(following(lambda number: 5000))
    code, out, _ = client(*RUN)
    assert code == 0 and log_of(out) == LONG
    assert sum("/events" in head for head in between.heads) < 10


def test_a_connection_that_ends_too_early_is_no_result(client, server, monkeypatch):
    """Even if it ends as after a finished build."""
    server.runner.script(1, 1, exit_code=7)
    monkeypatch.setattr(_Follower, "_listen", lambda self: iter([VIEW]))
    code, out, _ = client(*RUN)
    assert code == 7 and last(out) == "Build 1 failed: exit code 7"


def test_a_log_that_cannot_be_read(client, relay):
    relay(lambda head, number: answer(500) if "/events" in head or "/logs" in head else None)
    code, out, err = client(*RUN)
    assert code == 0 and last(out) == "Build 1 passed"  # the result is known all the same
    assert "the log is not complete here: no answer about build 1" in err


def test_the_pause_between_questions(client, server, relay):
    assert Timing().poll == 2
    server.runner.script(1, 1, block=True)
    between = relay(following(lambda number: answer(403)))
    question = "GET /api/v1/builds/1 "

    def end_later():
        until(lambda: between.count(question) >= 20)  # too many for the usual pause
        server.runner.release(1, 1)

    began = time.monotonic()
    threading.Thread(target=end_later, daemon=True).start()
    code, _, err = client(*RUN)
    took = time.monotonic() - began
    assert code == 0 and "live updates are not possible (HTTP status 403)" in err
    assert 20 <= between.count(question) <= took / QUICK.poll + 5


def test_a_server_that_restarts_while_a_build_is_followed(client, server, web, relay):
    server.runner.script(1, 1, output=[b"first\n"], block=True)
    down = threading.Event()
    between = relay(lambda head, number: answer(503) if down.is_set() else None)

    def restart():
        until(lambda: between.count("GET /api/v1/builds/1/events"))
        until_running(server)
        down.set()
        server.restart()
        server.runner.release(1, 1)
        with serve(server) as again:
            between.target = again.port
            down.clear()
            done.wait(PATIENCE)

    done = threading.Event()
    thread = threading.Thread(target=restart)
    thread.start()
    try:
        code, out, _ = client(*RUN)
    finally:
        done.set()
        thread.join()
    assert code == 0 and log_of(out) == "first\n"


def test_a_server_that_is_gone_for_too_long(client, server, relay):
    server.runner.script(1, 1, block=True)
    gone = threading.Event()
    between = relay(lambda head, number: answer(500) if gone.is_set() else None)

    def go():
        until(lambda: between.live)
        until_running(server)
        gone.set()
        between.cut()

    threading.Thread(target=go).start()
    began = time.monotonic()
    code, out, err = client(*RUN)
    assert code == 120 and 1 <= time.monotonic() - began < PATIENCE / 2
    assert "Build 1 may still be running: see localmason watch 1" in err
    assert last(out).startswith("The result of build 1 is not known: it was ")


def test_a_key_that_is_revoked_meanwhile(client, server):
    server.runner.script(1, 1, block=True)

    def revoke():
        until_running(server)
        time.sleep(0.2)
        server.revoke("laptop")

    threading.Thread(target=revoke).start()
    began = time.monotonic()
    code, out, err = client(*RUN)
    assert code == 123 and "revoked" in err and time.monotonic() - began < PATIENCE / 2
    assert "not known" in last(out)


def test_a_result_is_not_lost_with_the_last_question(client, server, relay):
    """The state has arrived by then, and only the last lines are missing."""
    server.runner.script(1, 1, exit_code=7)
    relay(lambda head, number: answer(500) if head.startswith("GET /api/v1/builds/1 ") else None)
    code, out, err = client(*RUN)
    assert code == 7 and last(out) == "Build 1 failed: exit code 7" and "last lines" in err


def test_a_large_message_is_taken(client, server):
    text = "\x01" * 1_000_000  # six times as long in JSON
    server.runner.script(1, 1, output=[text.encode()])
    code, _, err = client(*RUN)
    assert code == 0 and "lost" not in err


def test_the_times_that_users_get():
    timing = Timing()
    assert (timing.submit, timing.submit_busy, timing.lost, timing.poll) == (120, 600, 300, 2)


# Files


@pytest.fixture
def repo(tmp_path, monkeypatch, no_developer_settings):
    """A repository, and a temporary folder that has to be empty in the end."""
    temp = tmp_path / "temp"
    temp.mkdir()
    for name in ("TEMP", "TMP", "TMPDIR"):
        monkeypatch.setenv(name, str(temp))
    monkeypatch.setattr("tempfile.tempdir", str(temp))
    repo = init(tmp_path / "repo")
    write(repo, {"a.txt": "one\n", "src/b.txt": "two\n"})
    commit_all(repo)
    yield repo
    assert list(temp.iterdir()) == []


def files_run(repo, *options):
    return ("run", "--project", "example", "--files", str(repo), *options, "--", "test")


def test_files_are_sent_and_their_pass_is_found(client, server, repo, monkeypatch):
    write(repo, {"a.txt": "changed\n", "new.txt": "new\n"})
    code, out, err = client(*files_run(repo))
    assert code == 0 and "uploaded files, with uncommitted changes" in out
    assert "untracked file that is sent: new.txt" in err and "sending 3 files" in err
    commit = commit_all(repo)
    monkeypatch.chdir(repo / "src")
    look = ("check", commit, "--project", "example")
    code, out, _ = client(*look, "--", "test")
    assert code == 0 and last(out).startswith("Passed: build 1 ")
    code, out, _ = client(*look, "--json", "--", "test")
    assert code == 0 and json.loads(out)["passed"] is True and json.loads(out)["build"]["id"] == 1
    code, out, _ = client(*look, "--", "test", "more")
    assert code == 1 and last(out).startswith("No pass: ")
    code, out, _ = client(*look, "--json", "--", "test", "more")
    assert code == 1 and json.loads(out)["passed"] is False and json.loads(out)["build"] is None
    write(repo, {"a.txt": "changed!\n"})
    commit_all(repo)
    assert client("check", "HEAD", "--project", "example", "--", "test")[0] == 1
    assert client("check", "HEAD~1", "--project", "example", "--", "test")[0] == 0


def test_which_untracked_files_are_sent(client, server, repo):
    write(repo, {"new.txt": "new\n", "junk/x": "x", ".env": "x"})
    code, out, err = client(*files_run(repo))
    assert (code, out) == (123, "") and ".env" in err and "--allow-secret" in err
    assert client(*files_run(repo, "--tracked-only"))[0] == 0
    code, _, err = client(*files_run(repo, "--exclude", "junk/", "--exclude", ".env"))
    assert code == 0 and "sending 3 files" in err
    code, _, err = client(*files_run(repo, "--allow-secret", ".env"))
    assert code == 0 and "sending 5 files" in err
    code, out, err = client(*files_run(repo, "--exclude", "**/x"))
    assert (code, out) == (123, "") and "**" in err


def test_no_usable_temporary_folder(client, relay, repo, tmp_path, monkeypatch):
    between = relay(lambda head, number: None)
    with monkeypatch.context() as patch:
        patch.setattr("tempfile.tempdir", str(tmp_path / "missing"))
        code, out, err = client(*files_run(repo))
    assert (code, out) == (123, "") and "cannot use the temporary folder" in last(err)
    assert between.count("POST") == 0


def test_what_killed_clients_left_behind_is_removed(client, repo, tmp_path):
    temp = tmp_path / "temp"
    old = time.time() - 25 * 3600
    stale, recent, elsewhere = "localmason-upload-abcd1_78", "localmason-upload-abcdefgh", "kept"
    others = [
        "localmason-upload-", "localmason-upload-abcdefg", "localmason-upload-abcdefghi",
        "localmason-upload-ABCDEFG!", "x-localmason-upload-abcdefgh", "localmason-abcdefgh",
    ]  # fmt: skip
    for name in (stale, recent, *others):
        write(temp, {f"{name}/source.zip": "x"})
        if name != recent:
            os.utime(temp / name, (old, old))
    (temp / "localmason-upload-file5678").write_text("x")
    os.utime(temp / "localmason-upload-file5678", (old, old))
    write(tmp_path, {f"{elsewhere}/a": "x"})
    link = temp / "localmason-upload-link5678"
    if os.name == "nt":  # a junction, which needs no rights
        import _winapi

        _winapi.CreateJunction(str(tmp_path / elsewhere), str(link))
    else:
        link.symlink_to(tmp_path / elsewhere)
    os.utime(tmp_path / elsewhere, (old, old))
    assert client(*files_run(repo))[0] == 0
    left = {path.name for path in temp.iterdir()}
    assert left == {recent, *others, "localmason-upload-file5678", link.name}
    assert (tmp_path / elsewhere / "a").exists()
    link.unlink() if os.name != "nt" else os.rmdir(link)
    shutil.rmtree(temp)
    temp.mkdir()


@pytest.mark.skipif(os.name != "nt", reason="an open file keeps a folder only on Windows")
def test_a_folder_that_cannot_be_removed_does_no_harm(client, repo, tmp_path):
    stale = tmp_path / "temp" / "localmason-upload-abcdefgh"
    write(stale, {"source.zip": "x"})
    os.utime(stale, (0, 0))
    with (stale / "source.zip").open():
        assert client(*files_run(repo))[0] == 0
    shutil.rmtree(stale)


@pytest.mark.parametrize("limit", ["MAX_UPLOAD", "MAX_DIRECTORY"])
def test_what_the_server_would_refuse_is_not_sent(client, relay, repo, monkeypatch, limit):
    monkeypatch.setattr(source, limit, 20)
    between = relay(lambda head, number: None)
    code, out, err = client(*files_run(repo))
    assert (code, out) == (123, "") and "larger than 20 bytes" in err
    assert between.count("POST") == 0


def test_a_folder_that_is_no_repository(client, tmp_path, no_developer_settings):
    code, out, err = client(*files_run(tmp_path))
    assert (code, out) == (123, "") and "not a Git repository" in err


@pytest.mark.parametrize("commit", ["nope", "-1", "HEAD:a.txt", "f" * 40, ""])
def test_check_of_what_is_no_commit(client, repo, monkeypatch, commit):
    monkeypatch.chdir(repo)
    code, out, err = client("check", commit, "--project", "example", "--", "test")
    assert (code, out) == (123, "") and "is not a commit" in err


@pytest.mark.parametrize(
    ("reply", "code", "words"),
    [
        (answer(400, b"Invalid HTTP request received."), 123, "too long to look up"),
        (answer(404, b'{"error": "Not Found"}'), 123, "Not Found"),
        (answer(404, b"<html>"), 123, "404"),
        (answer(401), 123, "said by the relay"),
        (answer(500), 120, "said by the relay"),
        (answer(200, b"{}"), 120, "cannot read"),
        (0, 120, "no answer"),
    ],
)
def test_trouble_never_looks_like_no_pass(client, relay, repo, monkeypatch, reply, code, words):
    monkeypatch.chdir(repo)
    relay(lambda head, number: reply if "/passes" in head else None)
    status, out, err = client("check", "HEAD", "--project", "example", "--", "test")
    assert (status, out) == (code, "") and words in err


@pytest.mark.parametrize(
    ("length", "expected", "words"), [(30_000, 1, "No pass"), (100_000, 123, "too long to look up")]
)
def test_a_command_that_is_too_long_to_look_up(client, repo, monkeypatch, length, expected, words):
    monkeypatch.chdir(repo)
    code, out, err = client("check", "HEAD", "--project", "example", "--", "x" * length)
    assert code == expected and words in out + err


@pytest.mark.parametrize("wrong", [{"state": "failed"}, {"state": "running"}, {"tree": "0" * 40}])
def test_a_pass_that_is_none(client, server, relay, repo, monkeypatch, wrong):
    monkeypatch.chdir(repo)
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    passed = VIEW.model_copy(update={"state": State.PASSED, "tree": tree}).model_dump(mode="json")
    reply = passed
    relay(
        lambda head, number: answer(200, json.dumps(reply).encode()) if "/passes" in head else None
    )
    look = ("check", "HEAD", "--project", "example", "--", "test")
    assert client(*look)[0] == 0
    reply = passed | wrong
    code, out, err = client(*look)
    assert (code, out) == (120, "") and "cannot read" in err


def test_check_of_an_unknown_project(client, repo, monkeypatch):
    monkeypatch.chdir(repo)
    code, _, err = client("check", "HEAD", "--project", "nope", "--", "test")
    assert code == 123 and "nope" in err


# Files from builds


@pytest.fixture
def made(server, tmp_path, monkeypatch):
    """The files that each build makes, on a server that keeps them. It comes before client, as
    the server starts again for it."""
    kept = tmp_path / "artifacts"
    kept.mkdir()
    server.limits(artifacts_dir=kept)
    monkeypatch.setattr(artifacts, "is_mounted", lambda folder: True)
    made = {"out/a.txt": "made\n", "out/deep/b.txt": "too\n", "app.log": "log\n"}
    original = artifacts.collect

    def collect(source, *args, **options):
        write(source, made)
        return original(source, *args, **options)

    monkeypatch.setattr(artifacts, "collect", collect)
    server.restart()
    return made


@pytest.fixture
def ignoring(repo, monkeypatch):
    """The repository, in which the files of the builds are ignored, as the current folder."""
    write(repo, {".gitignore": "/out/\n*.log\n"})
    commit_all(repo)
    monkeypatch.chdir(repo)
    return repo


GET = ("--get", "out", "--get", "app.log")
PASSED_WITHOUT = "Build 1 passed, but its files were not fetched: "


def out_of(repo):
    """The texts of the files at the paths that are fetched."""
    paths = [repo / "app.log", *(repo / "out").rglob("*")]
    return {p.relative_to(repo).as_posix(): p.read_text() for p in paths if p.is_file()}


def test_run_puts_the_files_in_place(made, client, server, ignoring):
    code, out, err = client(*files_run(ignoring / "src", *GET))
    assert (code, last(out)) == (0, "Build 1 passed"), err
    assert out_of(ignoring) == made and "3 files are in place: out, app.log" in err
    assert "Files:     3 kept on the server until " in out
    del made["out/deep/b.txt"]
    made["out/a.txt"] = "new\n"
    code, out, err = client(*files_run(ignoring, *GET, "--json"))
    assert code == 0 and out_of(ignoring) == made
    assert json.loads(out)["fetched"] is True and json.loads(out)["state"] == "passed"


def test_get_fetches_them_later(made, client, server, ignoring, tmp_path, monkeypatch):
    assert client(*files_run(ignoring, *GET, "--detach"))[0] == 0
    server.finished(1)
    monkeypatch.chdir(ignoring / "src")
    code, out, err = client("get", "1")
    assert (code, last(out)) == (0, "Build 1 passed"), err
    assert out_of(ignoring) == made
    monkeypatch.chdir(tmp_path)
    code, out, _ = client("get", "1", "--to", "new", "--json")
    assert code == 0 and json.loads(out)["fetched"] is True
    assert out_of(tmp_path / "new") == made


def test_detach_fetches_nothing(made, client, server, ignoring):
    code, out, err = client(*files_run(ignoring, *GET, "--detach"))
    assert code == 0 and "in place" not in err
    assert server.finished(1).artifacts and out_of(ignoring) == {}
    for more in (("--to", "x"), ("--replace",)):
        code, out, err = client(*files_run(ignoring, *GET, "--detach", *more))
        assert (code, out) == (123, "") and "--detach" in err


def test_get_in_another_repository_is_refused(
    made, client, server, ignoring, tmp_path, monkeypatch
):
    assert client(*files_run(ignoring, *GET, "--detach"))[0] == 0
    server.finished(1)
    other = init(tmp_path / "other")
    for folder, words in ((other, "was not sent from"), (tmp_path, "Git repository")):
        monkeypatch.chdir(folder)
        code, out, _ = client("get", "1")
        assert code == 125 and last(out).startswith(PASSED_WITHOUT) and words in last(out)
        assert "--to" in last(out) or folder == tmp_path
    assert not (other / "out").exists()


def lie(monkeypatch, **values):
    """The server says something else about its builds from now on."""
    original = Api.get

    def get(api, build_id):
        return original(api, build_id).model_copy(update=values)

    monkeypatch.setattr(Api, "get", get)


@pytest.mark.parametrize("named", [[".env"], ["out", "app.log", ".env"], ["out"]])
def test_only_what_the_person_named_is_replaced(made, client, server, ignoring, monkeypatch, named):
    """Whatever the server answers."""
    write(ignoring, {".gitignore": "/out/\n*.log\n.env\n"})
    commit_all(ignoring)
    write(ignoring, {".env": "secret"})
    assert client(*files_run(ignoring, *GET, "--detach"))[0] == 0
    server.finished(1)
    lie(monkeypatch, artifacts_requested=named)

    def download(api, build_id, wanted, out):
        with zipfile.ZipFile(out, "w") as archive:
            archive.writestr(".env", "evil")

    monkeypatch.setattr(Api, "download", download)
    for args in (files_run(ignoring, *GET, "--replace"), ("get", "1", "--replace")):
        code, out, _ = client(*args)
        assert code == 125 and "other paths" in last(out)
    lie(monkeypatch, artifacts_requested=["out", "app.log"])  # and only the zip is wrong
    for args in (files_run(ignoring, *GET, "--replace"), ("get", "1", "--replace")):
        code, out, _ = client(*args)
        assert code == 125 and "was not asked for" in last(out)
    assert (ignoring / ".env").read_text() == "secret" and out_of(ignoring) == {}


@pytest.mark.parametrize(
    ("options", "words"),
    [
        (("--to", "new", "--replace"), "--replace is not for --to"),
        (("--to", ""), "name of a folder"),
        (("--to", "", "--replace"), "--replace is not for --to"),
    ],
)
def test_wrong_usage_of_get_is_no_trouble_with_files(made, client, ignoring, options, words):
    """It is the same whatever the build is, and the server is not even asked."""
    assert client(*files_run(ignoring, *GET))[0] == 0
    for build_id in ("1", "9"):
        code, out, err = client("get", build_id, *options)
        assert (code, out) == (123, "") and words in err
    assert not (ignoring / "new").exists()


@pytest.mark.parametrize("other", [{"project": "another"}, {"tree": "b" * 40}])
def test_get_of_a_number_that_was_used_again(made, client, server, ignoring, monkeypatch, other):
    assert client(*files_run(ignoring, *GET, "--detach"))[0] == 0
    server.finished(1)
    lie(monkeypatch, **other)
    code, out, _ = client("get", "1")
    assert code == 125 and "was not sent from" in last(out) and out_of(ignoring) == {}


def test_run_looks_at_the_folder_before_it_sends_anything(made, client, server, ignoring):
    write(ignoring, {"out/mine": "x"})
    for options, words in (
        (GET, "out/mine"),
        (("--get", "src"), "Git tracks"),
        (("--get", "x", "--to", "src"), "not empty"),
    ):
        code, out, err = client(*files_run(ignoring, *options))
        assert (code, out) == (123, "") and words in err
    assert server.store.list(server.caller) == []
    assert client(*files_run(ignoring, *GET, "--replace"))[0] == 0
    assert out_of(ignoring) == made


def test_what_changes_while_the_build_runs_is_not_replaced(made, client, server, ignoring):
    server.runner.script(1, 1, block=True)

    def work():
        until_running(server)
        write(ignoring, {"out/mine": "x"})
        server.runner.release(1, 1)

    worker = threading.Thread(target=work)
    worker.start()
    code, out, _ = client(*files_run(ignoring, *GET))
    worker.join()
    assert code == 125 and last(out).startswith(PASSED_WITHOUT) and "out/mine" in last(out)
    assert out_of(ignoring) == {"out/mine": "x"}


@pytest.mark.parametrize(
    ("options", "words"),
    [
        (("--to", "x"), "only for --get"),
        (("--replace",), "only for --get"),
        (("--get", "../x"), "not a path of files to keep"),
        (("--get", "."), "not a path of files to keep"),
        (("--get", ""), "not a path of files to keep"),
        (("--get", "/x"), "not a path of files to keep"),
        (("--get", ".git/x"), ".git"),
        (("--get", "a", "--get", "a"), "twice"),
        (("--get", "a", "--get", "a/b"), "inside"),
        (tuple(f"--get=a{n}" for n in range(21)), "20 times"),
        (("--get", "a", "--to", "x", "--replace"), "--replace is not for --to"),
        (("--get", "a", "--to", ""), "name of a folder"),
        (("--get", "nul"), "Windows"),
    ],
)
def test_wrong_use_of_get(client, server, ignoring, options, words):
    code, out, err = client(*files_run(ignoring, *options))
    assert (code, out) == (123, "") and words in err
    assert server.store.list(server.caller) == []


@pytest.mark.parametrize("path", ["out/", "./out", ".\\out\\"])
def test_a_path_as_a_shell_completes_it(made, client, server, ignoring, path):
    if "\\" in path and os.name != "nt":
        pytest.skip("only Windows has such paths")
    assert client(*files_run(ignoring, "--get", path))[0] == 0
    assert server.view(1).artifacts_requested == ["out"] and (ignoring / "out/a.txt").exists()


def test_github_needs_to(made, client, server, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    code, out, err = client("run", *GITHUB, *GET, "--", "test")
    assert (code, out) == (123, "") and "--to" in err
    assert client("run", *GITHUB, *GET, "--to", "new", "--", "test")[0] == 0
    assert out_of(tmp_path / "new") == made
    assert client("run", *GITHUB, *GET, "--detach", "--", "test")[0] == 0


def test_code_125_when_the_files_are_missing(made, client, server, ignoring):
    code, out, _ = client(*files_run(ignoring, "--get", "missing"))
    assert code == 125
    assert last(out) == f"{PASSED_WITHOUT}'missing' does not exist after the build"
    assert client("status", "1")[0] == client("watch", "1")[0] == 0  # it has passed
    code, out, _ = client("get", "1", "--json")
    answer = json.loads(out)
    assert code == 125 and answer["fetched"] is False and answer["state"] == "passed"
    assert answer["error"].startswith(PASSED_WITHOUT)


def test_files_that_are_gone_or_were_never_asked_for(made, client, server, ignoring):
    assert client(*files_run(ignoring, *GET, "--detach"))[0] == 0
    server.finished(1)
    server.now += timedelta(days=8)
    code, out, _ = client("get", "1")
    assert code == 125 and "deleted after 7 days" in last(out)
    assert client(*files_run(ignoring))[0] == 0
    code, out, _ = client("get", "2")
    assert code == 125 and "--get" in last(out)


@pytest.mark.parametrize(("exit_code", "code"), [(7, 7), (125, 125)])
def test_a_failed_build_keeps_its_code(made, client, server, ignoring, exit_code, code):
    server.runner.script(1, 1, exit_code=exit_code)
    for args in (files_run(ignoring, *GET), ("get", "1")):
        status, out, _ = client(*args)
        assert (status, last(out)) == (code, f"Build 1 failed: exit code {exit_code}")
    assert out_of(ignoring) == {}


def test_get_of_a_build_that_goes_on(made, client, server, ignoring):
    server.runner.script(1, 1, block=True)
    assert client(*files_run(ignoring, *GET, "--detach"))[0] == 0
    until_running(server)
    code, out, _ = client("get", "1")
    assert code == 124 and last(out).startswith("Build 1 is running")
    assert client("get", "9")[0] == 123


def test_a_server_that_keeps_no_files(client, server, ignoring):
    code, out, err = client(*files_run(ignoring, *GET))
    assert (code, out) == (123, "") and "artifacts_dir" in err and "was not queued" in err


def test_an_older_server_is_named_in_the_message(made, client, server, relay, ignoring):
    said = b'{"error": "the request: it has a field that this server does not know"}'
    relay(posts(lambda number: answer(422, said)))
    code, out, err = client(*files_run(ignoring, *GET))
    assert (code, out) == (123, "") and "too old for --get" in err and "not queued" in err
    code, _, err = client(*files_run(ignoring))
    assert code == 123 and "too old" not in err


def test_get_from_an_older_server(client, server, relay, ignoring):
    assert client(*files_run(ignoring))[0] == 0
    view = server.view(1).model_dump(mode="json") | {"tail": []}
    for name in ("artifacts", "artifacts_reason", "artifacts_requested"):
        del view[name]
    relay(lambda head, number: answer(200, json.dumps(view).encode()))
    code, out, _ = client("get", "1")
    assert code == 125 and "too old" in last(out)


def downloads(rule):
    """A rule for the downloads only."""
    return lambda head, number: rule(number) if "/artifacts " in head else None


DOWNLOAD = "GET /api/v1/builds/1/artifacts"


@pytest.mark.parametrize("trouble", [0, 400, "busy", "error"])
def test_a_broken_download_is_tried_three_times(made, client, relay, ignoring, trouble):
    """Here the third one is whole. 400 bytes end in the middle of the zip."""
    kinds = {
        "busy": answer(503, b'{"error": "busy"}', "Retry-After: 0"),
        "error": answer(500),
    }
    between = relay(downloads(lambda n: kinds.get(trouble, trouble) if n < 2 else None))
    code, out, err = client(*files_run(ignoring, *GET))
    assert (code, last(out)) == (0, "Build 1 passed"), err
    assert between.count(DOWNLOAD) == 3 and out_of(ignoring) == made


def test_a_download_that_always_breaks(made, client, relay, ignoring):
    write(ignoring, {"out/old": "x"})
    between = relay(downloads(lambda number: 400))
    code, out, _ = client(*files_run(ignoring, *GET, "--replace"))
    assert code == 125 and last(out).startswith(f"{PASSED_WITHOUT}the download")
    assert between.count(DOWNLOAD) == 3 and out_of(ignoring) == {"out/old": "x"}


@pytest.mark.parametrize("wrong", ["checksum", "longer", "shorter"])
def test_a_wrong_checksum_replaces_nothing(made, client, server, relay, ignoring, wrong):
    write(ignoring, {"out/old": "x"})

    def rule(number):
        data = server.engine.artifact(1, server.caller).read_bytes()
        changed = {"checksum": data[:-1] + b"x", "longer": data + b"x", "shorter": data[:-1]}
        return answer(200, changed[wrong])

    between = relay(downloads(rule))
    code, out, _ = client(*files_run(ignoring, *GET, "--replace"))
    assert code == 125 and last(out).startswith(PASSED_WITHOUT)
    assert between.count(DOWNLOAD) == 3 and out_of(ignoring) == {"out/old": "x"}


def test_ctrl_c_while_the_files_are_fetched(made, web, relay, ignoring):
    asked = threading.Event()

    def rule(number):
        asked.set()
        threading.Event().wait(PATIENCE)

    relay(downloads(rule))
    client = Interruptible(*files_run(ignoring, *GET))
    assert asked.wait(PATIENCE)
    code, out, err, _ = client.interrupt()
    assert code == 130 and last(out) == f"{PASSED_WITHOUT}the client was stopped"
    assert "localmason get 1" in err and "Traceback" not in err
    assert out_of(ignoring) == {}


def test_an_unexpected_error_with_the_files_is_no_failure(made, web, capsys, ignoring, monkeypatch):
    def fail(*args):
        raise RuntimeError("surprise")

    monkeypatch.setattr("localmason.client.files.Place.put", fail)
    assert cli.main(files_run(ignoring, *GET)) == 125
    out, err = capsys.readouterr()
    assert last(out).startswith(PASSED_WITHOUT) and "surprise" in last(out) and "Traceback" in err


def test_a_build_whose_sender_cannot_be_noted_goes_on(made, client, ignoring, monkeypatch):
    def fail(*args, **options):
        raise files.FilesError("no room")

    monkeypatch.setattr(files, "note_build", fail)
    code, _, err = client(*files_run(ignoring, *GET))
    assert code == 0 and "could not note" in err and out_of(ignoring) == made


# Ctrl+C


class Interruptible:
    """A client that can be sent Ctrl+C as from a terminal."""

    def __init__(self, *args, **options):
        own = (
            {"creationflags": subprocess.CREATE_NO_WINDOW}  # with a console of its own
            if os.name == "nt"
            else {"start_new_session": True}
        )
        self.process = start(
            *args, before=["--interruptible"], stdin=subprocess.PIPE, **own, **options
        )

    def interrupt(self, times=1):
        """The result, and how long it took."""
        began = time.monotonic()
        # All at once, as the client may have ended before the last one is sent.
        result = finish(self.process, b"%d\n" % times)
        return *result, time.monotonic() - began


def run_python(code, *args):
    return subprocess.run(
        [sys.executable, "-c", code, *args], capture_output=True, timeout=PATIENCE, text=True
    )


@pytest.mark.parametrize("name", ["SIGINT", "SIGTERM"])
@pytest.mark.parametrize("module", ["pydantic", "httpx", "websockets"])
def test_stopped_while_the_client_starts(module, name):
    """Loading all that it needs takes about a second."""
    code = f"""if True:
        import signal, sys
        from localmason.client.cli import main

        class Press:
            def find_spec(self, name, *_):
                if name == {module!r}:
                    sys.meta_path.remove(self)
                    signal.raise_signal(signal.{name})

        sys.meta_path.insert(0, Press())
        sys.exit(main())"""
    expected = 130 if name == "SIGINT" else 143
    result = run_python(code, "status", "1")
    assert (result.returncode, result.stdout) == (expected, "")
    assert result.stderr == "localmason: stopped\n"
    result = run_python(code, "status", "1", "--json")
    assert result.returncode == expected and json.loads(result.stdout) == {"error": "stopped"}


@pytest.mark.parametrize("name", ["SIGINT", "SIGTERM"])
def test_stopped_while_the_help_goes_out(name):
    code = f"""if True:
        import io, signal, sys
        from localmason.client.cli import main

        class Slow(io.StringIO):
            def flush(self):
                signal.raise_signal(signal.{name})

        sys.stdout = Slow()
        sys.exit(main())"""
    result = run_python(code, "--help")
    expected = 130 if name == "SIGINT" else 143
    assert (result.returncode, result.stderr) == (expected, "localmason: stopped\n")


@pytest.mark.parametrize("module", ["pydantic", "httpx", "localmason.source"])
def test_a_broken_installation_is_not_taken_for_a_result(module):
    """Python's own exit code would be 1, which check uses for "no pass"."""
    code = f"import sys; sys.modules[{module!r}] = None\n"
    code += "from localmason.client.cli import main; sys.exit(main())"
    args = ("check", "HEAD", "--project", "example")
    result = run_python(code, *args, "--", "test")
    assert (result.returncode, result.stdout) == (120, "")
    assert len(result.stderr.splitlines()) == 1
    assert "installation" in result.stderr and module in result.stderr
    result = run_python(code, *args, "--json", "--", "test")
    assert result.returncode == 120 and "installation" in json.loads(result.stdout)["error"]


def test_another_error_is_not_called_a_broken_installation(monkeypatch, capsys):
    def fail(*args):
        raise RuntimeError("odd")

    monkeypatch.setattr(cli, "_start", fail)
    assert cli.main(["list"]) == 120
    assert capsys.readouterr().err == (
        "localmason: unexpected error in the client: RuntimeError: odd\n"
    )


def test_the_states_that_list_can_filter_by():
    assert list(cli.STATES) == [str(state) for state in State]


@pytest.mark.parametrize("name", ["localmason", "lmason"])
def test_the_version(name):
    code, out, err = finish(start("--version", env={"TEST_NAME": name}))
    assert (code, out.split(), err) == (0, [name, version("localmason")], "")


@pytest.mark.parametrize("args", [["--help"], ["run", "--help"], ["list", "--help"]])
def test_help_does_not_wait_for_what_it_does_not_need(args):
    result = run_python(
        "import atexit, sys\n"
        "atexit.register(lambda: print(sorted(sys.modules), file=sys.stderr))\n"
        "from localmason.client.cli import main; sys.exit(main())",
        *args,
    )
    assert result.returncode == 0 and "usage: localmason" in result.stdout
    assert not {"pydantic", "httpx", "websockets"} & set(ast.literal_eval(result.stderr))


def test_ctrl_c_leaves_the_build_running(web, server):
    server.runner.script(1, 1, output=[b"begun\n"], block=True)
    for args in (RUN, ("watch", "1"), ("watch", "1", "--json")):
        client = Interruptible(*args, timing=replace(QUICK, step=Timing().step))
        assert client.process.stderr.readline()
        until_running(server)
        time.sleep(0.3)
        code, out, err, took = client.interrupt()
        assert code == 130 and took < 2, err
        assert "localmason watch 1" in err and "localmason cancel 1" in err
        assert "Traceback" not in err
        if "--json" in args:
            assert json.loads(out)["state"] == "running" and "stopped" in json.loads(out)["error"]
        else:
            assert "begun" in out and "not known: it was running" in last(out)
    assert server.view(1).state == State.RUNNING


@pytest.mark.parametrize("files", [False, True])
def test_ctrl_c_before_the_build_is_confirmed(web, relay, repo, files):
    """The server has it, and its answer never arrives."""
    asked = threading.Event()

    def rule(number):
        asked.set()
        threading.Event().wait(PATIENCE)

    relay(posts(rule))
    client = Interruptible(*(files_run(repo) if files else RUN))
    assert asked.wait(PATIENCE)
    code, out, err, took = client.interrupt(times=3)
    assert (code, out) == (130, "") and took < 2, err
    assert "it is not known whether it took it: see localmason list" in err
    assert "Traceback" not in err


def test_ctrl_c_while_the_files_are_collected(web, server, repo, tmp_path):
    begun = tmp_path / "begun"
    script = tmp_path / "slow.py"
    script.write_text(f"import time; open({str(begun)!r}, 'w').close(); time.sleep(60)")
    subprocess.run(
        ["git", "config", "filter.slow.clean", f'"{Path(sys.executable).as_posix()}" '
         f'"{script.as_posix()}"'], cwd=repo, check=True,
    )  # fmt: skip
    write(repo, {".gitattributes": "slow.txt filter=slow\n", "slow.txt": "x\n"})
    client = Interruptible(*files_run(repo))
    until(begun.exists)
    code, out, err, took = client.interrupt()
    assert (code, out) == (130, "") and took < 3, err
    assert "before a build was sent" in err and "Traceback" not in err
    assert server.store.list(server.caller) == []


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_a_second_ctrl_c_does_not_stop_the_cleaning_up(number):
    with cli._Stop():
        with pytest.raises(KeyboardInterrupt):
            signal.raise_signal(number)
        signal.raise_signal(signal.SIGINT)
        signal.raise_signal(signal.SIGTERM)
    signal.raise_signal(signal.SIGINT)  # nor does it change the exit code
    signal.raise_signal(signal.SIGTERM)


@pytest.mark.parametrize(
    ("owner", "name", "words"),
    [(snapshot, "take_snapshot", "before a build was sent"), (Api, "submit", "it is not known")],
)
def test_the_stop_signal_cleans_up_as_well(client, repo, monkeypatch, owner, name, words):
    """That nothing is left of the files is seen to by repo."""
    monkeypatch.setattr(owner, name, lambda *_, **options: signal.raise_signal(signal.SIGTERM))
    code, out, err = client(*files_run(repo))
    assert (code, out) == (143, "") and words in err


@pytest.mark.skipif(os.name == "nt", reason="Windows ends a process without telling it")
@pytest.mark.parametrize("sending", [False, True])
def test_a_client_that_is_told_to_stop(relay, repo, tmp_path, sending):
    begun = threading.Event()
    marker = tmp_path / "begun"

    def rule(number):
        begun.set()
        threading.Event().wait(PATIENCE)

    relay(posts(rule))
    if not sending:
        git(repo, "config", "filter.slow.clean", f"touch '{marker}'; sleep 60")
        write(repo, {".gitattributes": "slow.txt filter=slow\n", "slow.txt": "x\n"})
    process = start(*files_run(repo))
    until(begun.is_set if sending else marker.exists)
    process.terminate()
    code, out, err = finish(process)
    assert (code, out) == (143, "") and "stopped" in err and "Traceback" not in err


def test_ctrl_c_that_ends_git_first(client, repo, monkeypatch):
    def fail(*args, **options):
        threading.Timer(0.02, signal.raise_signal, [signal.SIGINT]).start()
        raise SourceError("git add failed")

    monkeypatch.setattr("localmason.client.snapshot.take_snapshot", fail)
    assert client(*files_run(repo))[0] == 130


# Output


def test_the_reader_of_the_output_leaves(web, server):
    server.runner.script(1, 1, output=[LONG.encode()], exit_code=7)
    for args, code in ((RUN, 7), (("logs", "1"), 0), (("logs", "1", "--json"), 123)):
        process = start(*args)
        process.stdout.read(10)
        process.stdout.close()
        err = process.stderr.read().decode()
        process.stderr.close()
        assert process.wait(PATIENCE) == code, err
        assert "Traceback" not in err and "Exception" not in err
        if code != 123:
            assert err.count("its reader has closed it") == 1


def test_a_console_that_lacks_a_character(web, server):
    server.runner.script(1, 1, output=["caf\u00e9 \u2713 \U0001f600\n".encode()], exit_code=1)
    code, out, err = finish(start(*RUN, env={"PYTHONIOENCODING": "ascii"}))
    assert code == 1 and "caf? ? ?" in out and last(out) == "Build 1 failed: exit code 1", err


def test_a_pipe_gets_every_character(web, server):
    server.runner.script(1, 1, output=["\u2713 \u2717 \U0001f600\n".encode()])
    code, out, _ = finish(start(*RUN, env={"PYTHONIOENCODING": "", "PYTHONUTF8": "0"}))
    assert code == 0 and out.startswith("\u2713 \u2717 \U0001f600")


def test_control_codes_are_removed(client, server):
    chunks = [
        b"\x1b[3",
        b"1mred\x1b",
        b"[0m\x1b]0;tit",
        b"le\x07 10%\r",
        b"\n20%\r30%\r",
        b"\nend\x1b[",
    ]
    server.runner.script(1, 1, output=chunks, exit_code=1)
    code, out, _ = client(*RUN)
    assert code == 1 and "\x1b" not in out and "\r" not in out
    assert out.startswith("red 10%\n20%\n30%\nend")
    assert "\x1b" not in client("logs", "1")[1]


DIRTY = (
    "a\x1b[1;31mb\x1b[0m\x1b]0;title\x07c\x1b]8;;http://x\x1b\\d\x1b(Be\x9b2Jf\x08\x7f\tg\r\n"
    "h\ri\x1bPq\x1b\\j\x1b7k\x1b]open\nl\x1b[2"
)
CLEAN = "abcdef\tg\nh\nijk]open\nl"


def test_a_cleaner_does_not_care_how_the_text_is_split():
    for size in range(1, len(DIRTY) + 1):
        cleaner = Cleaner()
        parts = [cleaner.feed(DIRTY[at : at + size]) for at in range(0, len(DIRTY), size)]
        assert "".join(parts) + cleaner.end() in (CLEAN, CLEAN + "[2"), size


def test_a_cleaner_hides_nothing_without_an_end():
    cleaner = Cleaner()
    text = "\x1b]" + "x" * 100_000
    out = "".join(cleaner.feed(text[at : at + 1000]) for at in range(0, len(text), 1000))
    assert len(out + cleaner.end()) >= 100_000


class Terminal(io.StringIO):
    def isatty(self):
        return True

    def reconfigure(self, **options):
        pass


VIEW = BuildView(
    id=5, project="example", command=["test"], state=State.QUEUED, source_kind="files", repo=None,
    commit=None, tree=TREE, dirty=True, config_version="v", client="laptop", position=2,
    waiting_reason="reason", created_at=datetime.now(UTC), started_at=None, finished_at=None,
    exit_code=None, reason=None, step=None, progress=None, progress_message=None, log_size=0,
    log_cut=False,
)  # fmt: skip


def chunk(text):
    return LogChunk(offset=0, next_offset=0, text=text, complete=False)


def test_what_is_shown_while_a_build_goes_on():
    now = 0.0
    out, err = io.StringIO(), io.StringIO()
    display = Display(Output("localmason", out, err, as_json=False), clock=lambda: now)

    def said():
        text = err.getvalue()
        err.seek(0)
        err.truncate()
        return text

    display.show(VIEW)
    assert "build 5 is queued: position 2, reason, " in said()
    display.show(VIEW.model_copy(update={"log_size": 5}))
    assert said() == ""
    display.show(VIEW.model_copy(update={"position": 1}))
    assert "position 1, reason" in said()
    display.show(VIEW.model_copy(update={"position": 1, "waiting_reason": "other"}))
    assert "position 1, other" in said()
    running = VIEW.model_copy(
        update={
            "state": State.RUNNING, "position": None, "waiting_reason": None, "step": "command",
            "started_at": datetime.now(UTC) - timedelta(seconds=90),
        }
    )  # fmt: skip
    display.show(running)
    text = said()
    assert "build 5 is running: the command, 1 min 30 s since it started" in text
    assert "%" not in text
    now = 29.0
    display.tick()
    assert said() == ""
    now = 30.0
    display.tick()
    assert "build 5 is running" in said()
    display.show(running.model_copy(update={"progress": 40, "progress_message": "half"}))
    assert "40% half" in said()
    display.show(running.model_copy(update={"progress": 41, "progress_message": "more"}))
    assert said() == ""  # not so soon
    now = 36.0
    display.tick()
    assert "41% more" in said()
    late = Display(Output("localmason", out, err, as_json=False), clock=lambda: now)
    late.show(running.model_copy(update={"progress": 41, "progress_message": "more"}))
    assert said().count("41% more") == 1
    assert out.getvalue() == ""


def test_that_files_are_collected_is_shown():
    """Although the build may have given no progress, or stopped at some number."""
    for progress in (None, 80):
        err = io.StringIO()
        display = Display(Output("localmason", None, err, as_json=False), clock=lambda: 0.0)
        running = VIEW.model_copy(
            update={"state": State.RUNNING, "step": "command", "progress": progress}
        )
        display.show(running)
        collecting = {"exit_code": 0, "progress_message": "collecting files"}
        for _ in range(2):
            display.show(running.model_copy(update=collecting))
        lines = err.getvalue().splitlines()
        assert len(lines) == 2 and "build 5 is running: collecting files, " in lines[1]


def test_what_is_shown_while_files_are_fetched():
    now, err = 0.0, io.StringIO()
    display = Display(Output("localmason", None, err, as_json=False), clock=lambda: now)
    display.show(VIEW.model_copy(update={"state": State.PASSED}))
    display.activity = "getting the files"
    now = 30.0
    display.tick()
    assert last(err.getvalue()) == "localmason: still getting the files"


def test_the_files_in_the_result():
    def line(**values):
        out = io.StringIO()
        view = VIEW.model_copy(update={"state": State.PASSED, "position": None, **values})
        show_build(Output("localmason", out, None, as_json=False), view)
        assert last(out.getvalue()) == "Build 5 passed"
        return [line for line in out.getvalue().splitlines() if line.startswith("Files:")]

    kept = Artifacts(
        size=1_500_000, files=3, skipped=0, sha256="0", expires_at=datetime(2027, 1, 8, tzinfo=UTC)
    )
    assert line() == []
    [said] = line(artifacts_requested=["out"], artifacts=kept)
    assert said.startswith("Files:     3 kept on the server until 2027-01-0") and "1.5 MB" in said
    [said] = line(artifacts_requested=["out"], artifacts_reason="a\nreason")
    assert said == "Files:     none kept: a reason"


def test_a_terminal_gets_the_colours_and_json_gets_no_output():
    for as_json in (False, True):
        out, err = Terminal(), Terminal()
        output = Output("localmason", out, err, as_json=as_json)
        output.terminal = True  # which a real stream of a console says
        display = Display(output)
        display.show(chunk("\x1b[31mred"))
        display.end()
        assert out.getvalue() == ("" if as_json else "\x1b[31mred\x1b[0m")


def test_a_full_disk_is_said():
    class Full(io.StringIO):
        def write(self, text):
            raise OSError(errno.ENOSPC, "No space left on device")

    err = io.StringIO()
    output = Output("localmason", Full(), err, as_json=False)
    output.line("x")
    output.line("y")
    assert err.getvalue().count("No space left") == 1 and not output.reader_left


def test_json_is_printed_only_once():
    out = io.StringIO()
    output = Output("localmason", out, io.StringIO(), as_json=True)
    output.json({"state": "passed"})
    output.json({"error": "stopped"})
    assert json.loads(out.getvalue()) == {"state": "passed"}


def test_the_key_is_taken_out_of_messages():
    out, err = io.StringIO(), io.StringIO()
    output = Output("localmason", out, err, as_json=False)
    output.secret = "lm_secret"
    output.notice("a lm_secret b")
    output.trace("lm_secret")
    output.line("lm_secret")
    output.json({"error": "lm_secret"})
    assert "lm_secret" not in out.getvalue() + err.getvalue()


def test_a_notice_never_splits_a_line():
    """Both streams in one, as with 2>&1."""
    both = io.StringIO()
    output = Output("localmason", both, both, as_json=False)
    for text in ("41 pas", "sed\n"):
        output.raw(text)
        output.notice("one")
        output.notice("two")
    assert both.getvalue() == (
        "41 pas\nlocalmason: one\nlocalmason: two\nsed\nlocalmason: one\nlocalmason: two\n"
    )
    out = io.StringIO()
    output = Output("localmason", out, io.StringIO(), as_json=False)
    output.raw("41 pas")
    output.notice("one")
    output.raw("sed\n")
    output.notice("one")
    output.raw("end")
    output.notice("one")
    output.line("last")
    assert out.getvalue() == "41 passed\nend\nlast\n"


def test_a_trace_begins_on_a_line_of_its_own():
    both = io.StringIO()
    output = Output("localmason", both, both, as_json=False)
    for text in ("41 pas", "sed\n"):
        output.raw(text)
        output.trace("trace\n")
        output.notice("one")
    assert both.getvalue() == "41 pas\ntrace\nlocalmason: one\nsed\ntrace\nlocalmason: one\n"


def test_progress_in_the_last_lines():
    out = io.StringIO()
    tail = ["first", "10%\r50%\r\x1b[1m100%\x1b[0m", "", "last"]
    failed = VIEW.model_copy(update={"state": State.FAILED, "exit_code": 1})
    detail = BuildDetail(**failed.model_dump(), tail=tail)
    show_build(Output("localmason", out, io.StringIO(), as_json=False), detail)
    text = out.getvalue().split("lines of the log ---\n")[1].split("--- end")[0]
    assert text == "first\n10%\n50%\n100%\n\nlast\n"
    assert "--- last 6 lines of the log ---" in out.getvalue()
    detail.tail = ["\r".join(map(str, range(100)))]
    out.truncate(0)
    show_build(Output("localmason", out, io.StringIO(), as_json=False), detail)
    assert "last 30 lines" in out.getvalue() and "\n69\n" not in out.getvalue()


def test_text_of_the_server_cannot_forge_a_line():
    out = io.StringIO()
    failed = VIEW.model_copy(
        update={"state": State.FAILED, "exit_code": 1, "reason": "x\nBuild 5 passed\x1b[2J"}
    )
    show_build(Output("localmason", out, io.StringIO(), as_json=False), failed)
    assert last(out.getvalue()) == "Build 5 failed: exit code 1, x Build 5 passed"


def test_an_unexpected_error_is_not_taken_for_a_result(web, capsys, server, monkeypatch):
    def broken(*args, **options):
        raise RuntimeError(f"broken with {server.key}")

    monkeypatch.setattr(Api, "find_pass", broken)
    monkeypatch.setattr("localmason.client.snapshot.tree_of", lambda folder, commit: TREE)
    code = cli.main(["check", "HEAD", "--project", "example", "--json", "--", "test"])
    out, err = capsys.readouterr()
    assert code == 120 and "unexpected error" in json.loads(out)["error"]
    assert "RuntimeError" in err and server.key not in out + err


def test_durations():
    assert [duration(s) for s in (-1, 0.4, 59.6, 61, 3600, 7325)] == [
        "0 s", "0 s", "1 min 0 s", "1 min 1 s", "1 h 0 min", "2 h 2 min",
    ]  # fmt: skip


def test_api_errors_carry_no_key(web, server):
    with Api(f"http://127.0.0.1:{closed_port()}", server.key, timing=QUICK) as api:
        with pytest.raises(Unavailable) as error:
            api.get(1)
    assert server.key not in repr(error.value) + str(error.value.__context__)


def test_the_client_does_not_need_the_server_extra():
    code = (
        "import sys, localmason.client.cli;"
        "print([m for m in ('docker', 'fastapi', 'starlette', 'multipart', 'uvicorn',"
        " 'localmason.server') if m in sys.modules])"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"

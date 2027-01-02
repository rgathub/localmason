"""The API. Streaming, disconnects and WebSockets are tested over real local connections."""

import asyncio
import http.client
import json
import logging
import os
import select
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import uvicorn
from starlette.websockets import WebSocketState
from test_engine import FAST, FILES, PATIENCE, TREE, Server, files_request, github_request, until
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect

from localmason import source
from localmason.protocol import (
    CLOSE_BAD_KEY,
    CLOSE_FAILED,
    CLOSE_FINISHED,
    CLOSE_NO_BUILD,
    CLOSE_STOPPING,
    BuildDetail,
    BuildView,
    LogChunk,
    State,
)
from localmason.server import app as app_module
from localmason.server import passwords, workspace
from localmason.server import uploads as uploads_module
from localmason.server.accounts import Role
from localmason.server.app import (
    REFS_AT_ONCE,
    REFS_PER_USER,
    WebServer,
    create_app,
    listen,
    web_config,
)
from localmason.server.config import GIB, MIB, ConfigError
from localmason.server.github import GitHub
from localmason.server.http import Limits
from localmason.server.logs import LogFile
from localmason.server.store import Store

LIMITS = Limits(poll=0.02, key_check=0.05, health_reuse=0, linger=1, write=1000)
UPLOAD_LIMIT = 200_000
HEALTH = "/api/v1/health"
BUILDS = "/api/v1/builds"
WRONG = "lm_" + "x" * 43
SIGN_IN = "lms_" + "x" * 43


@pytest.fixture
def server(tmp_path, monkeypatch):
    """A running engine."""
    if os.name != "nt" and os.geteuid() != 0:  # only root may give files away
        monkeypatch.setattr(workspace, "_give", lambda path, owner=None: None)
    data = tmp_path / "data"
    data.mkdir()
    server = Server(data)
    server.limits(upload_limit=UPLOAD_LIMIT)
    server.start()
    yield server
    server.close()
    for build_id in server.runner.labelled():  # ends the threads that were given up
        server.runner.remove(build_id)


def bearer(key):
    return {"Authorization": f"Bearer {key}"}


def make_app(server, **limits):
    return create_app(
        server.config,
        server.store,
        server.engine,
        server.github,
        limits=replace(LIMITS, **limits),
    )


def ask(server, method, path, app=None, **options):
    """One request to the app in this process, with the key."""
    options.setdefault("headers", bearer(server.key))

    async def send():
        transport = httpx.ASGITransport(app or make_app(server))
        async with httpx.AsyncClient(transport=transport, base_url="http://server") as client:
            return await client.request(method, path, **options)

    return asyncio.run(send())


class Web:
    """The app on a local port."""

    def __init__(self, server, web):
        self.server = server
        self.web = web
        self.sock = listen("127.0.0.1", 0)
        self.port = self.sock.getsockname()[1]
        self.http = httpx.Client(
            base_url=f"http://127.0.0.1:{self.port}",
            headers=bearer(server.key),
            timeout=PATIENCE,
            trust_env=False,
        )
        self.thread = threading.Thread(target=web.run, args=([self.sock],))

    def raw(self, method, path, headers=None, body=None):
        """A request whose path is sent as it is."""
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, PATIENCE)) as connection:
            connection.request(method, path, body, headers or {})
            response = connection.getresponse()
            return response.status, response.read(), response.headers

    def open(self, head, body=b""):
        """A connection on which a request is begun."""
        sock = socket.create_connection(("127.0.0.1", self.port), PATIENCE)
        sock.sendall("\r\n".join([*head, "Host: server", "", ""]).encode() + body)
        return sock

    def upload(self, length=100_000, body=b""):
        """An upload that is begun and not finished."""
        return self.open(
            [
                f"POST {BUILDS} HTTP/1.1",
                f"Authorization: Bearer {self.server.key}",
                "Content-Type: multipart/form-data; boundary=x",
                f"Content-Length: {length}",
            ],
            body,
        )

    def follow(self, build_id, query="", key=None, **options):
        return connect(
            f"ws://127.0.0.1:{self.port}{BUILDS}/{build_id}/events{query}",
            additional_headers=bearer(key or self.server.key),
            proxy=None,
            **options,
        )

    def follow_unread(self, build_id, buffer):
        """A connection that follows a build, of which nothing is read, not even the handshake."""
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, buffer)
        sock.settimeout(PATIENCE)
        sock.connect(("127.0.0.1", self.port))
        lines = [
            f"GET {BUILDS}/{build_id}/events HTTP/1.1",
            "Host: server",
            f"Authorization: Bearer {self.server.key}",
            "Connection: Upgrade",
            "Upgrade: websocket",
            "Sec-WebSocket-Version: 13",
            "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==",
        ]
        sock.sendall("\r\n".join([*lines, "", ""]).encode())
        return sock


@contextmanager
def running(server, web):
    web = Web(server, web)
    web.thread.start()
    try:
        until(lambda: web.web.started or not web.thread.is_alive())
        yield web
    finally:
        web.http.close()
        web.web.should_exit = True
        web.thread.join(PATIENCE)
        assert not web.thread.is_alive()


@contextmanager
def serve(server, web_options=None, **limits):
    config = web_config(make_app(server, **limits), **(web_options or {}))
    with running(server, uvicorn.Server(config)) as web:
        yield web


@pytest.fixture
def web(server):
    with serve(server) as web:
        yield web


def reply(sock):
    """What a connection from open() gets: the status, and the JSON."""
    with closing(sock), sock.makefile("rb") as file:
        status = int(file.readline().split()[1])
        length = 0
        while (line := file.readline().strip().lower()) != b"":
            if line.startswith(b"content-length:"):
                length = int(line.split(b":")[1])
        return status, json.loads(file.read(length))


def zipped(tmp_path, files=FILES):
    path = tmp_path / f"{uuid4()}.zip"
    source.write_zip(files, path)
    return path.read_bytes()


def form(request, data):
    return {"data": {"request": request.model_dump_json()}, "files": {"source": ("s.zip", data)}}


def part(name, data, more=""):
    head = f'--x\r\nContent-Disposition: form-data; name="{name}"{more}\r\n\r\n'
    return head.encode() + data + b"\r\n"


def uploads(server):
    return [path.name for path in (server.data / "uploads").iterdir()]


def error_of(response, status):
    assert response.status_code == status, response.text
    assert list(response.json()) == ["error"]
    return response.json()["error"]


def finished_build(server, text=None):
    build_id = server.submit()
    assert server.finished(build_id).state == State.PASSED
    if text is not None:
        (server.data / "logs" / f"{build_id}.log").write_bytes(text)
    return build_id


# The key


ROUTES = [
    ("POST", BUILDS),
    ("GET", BUILDS),
    ("GET", f"{BUILDS}/1"),
    ("GET", f"{BUILDS}/1/logs?offset=0"),
    ("POST", f"{BUILDS}/1/cancel"),
    ("GET", f"{BUILDS}/1/events"),
    ("GET", f"/api/v1/passes?project=example&tree={TREE}&command=test"),
    ("HEAD", "/"),
    ("GET", "/docs"),
    ("GET", "/openapi.json"),
    ("GET", "/nothing"),
    ("DELETE", BUILDS),
    ("HEAD", HEALTH),
    ("POST", HEALTH),
    ("OPTIONS", HEALTH),
    ("OPTIONS", "*"),
    ("GET", f"{HEALTH}/"),
    ("GET", f"/{HEALTH}"),
    ("GET", "/api//v1/health"),
    ("GET", "/api/v1/%68ealth"),
    ("GET", "/api/v1/x/../health"),
    ("GET", f"{HEALTH}/../builds"),
    ("GET", f"{HEALTH}%2F..%2Fbuilds"),
    ("GET", f"{HEALTH}%3F"),
    ("GET", f"http://server{HEALTH}"),
]


def test_nothing_but_health_answers_without_a_key(server, web):
    server.submit()
    revoked = server.store.accounts.create_key("old")
    server.revoke("old")
    refused = [
        {},
        {"Authorization": ""},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer "},
        {"Authorization": server.key},
        {"Authorization": f"Basic {server.key}"},
        {"Authorization": f"Bearer {server.key} x"},
        {"Authorization": f"Bearer {server.key}, Bearer {server.key}"},
        {"Authorization": "Bearer \xff"},
        {"X-Api-Key": server.key},
        {"Cookie": f"key={server.key}"},
        bearer("laptop"),
        bearer(WRONG),
        bearer(revoked),
    ]
    for method, path in ROUTES:
        for headers in refused:
            status, body, got = web.raw(method, path, headers)
            assert status == 401, (method, path, headers)
            assert method == "HEAD" or list(json.loads(body)) == ["error"]
            assert got["WWW-Authenticate"] == "Bearer"
            assert got["Cache-Control"] == "no-store"
    assert web.raw("GET", HEALTH)[0] == 200


def test_two_keys_are_refused(server, web):
    sock = web.open(
        [
            f"GET {BUILDS} HTTP/1.1",
            f"Authorization: Bearer {server.key}",
            f"Authorization: Bearer {WRONG}",
        ]
    )
    assert reply(sock)[0] == 401


@pytest.mark.parametrize("name", ["key", "token", "access_token", "authorization"])
def test_a_key_in_the_address_is_refused(server, web, name):
    for value in (server.key, f"Bearer%20{server.key}"):
        assert web.raw("GET", f"{BUILDS}?{name}={value}")[0] == 401
        with pytest.raises(InvalidStatus) as refusal:
            web.follow(1, f"?{name}={value}", key=WRONG)
        assert refusal.value.response.status_code == 401


def test_a_revoked_key_stops_working(server, web):
    assert web.http.get(BUILDS).status_code == 200
    server.revoke("laptop")
    assert web.http.get(BUILDS).status_code == 401


@pytest.mark.parametrize("path", [f"{BUILDS}/1/events", f"{BUILDS}/9/events", HEALTH, "/nothing"])
def test_a_websocket_without_a_key_is_never_accepted(server, web, path):
    server.submit()
    for headers in ({}, bearer(WRONG)):
        with pytest.raises(InvalidStatus) as refusal:
            connect(f"ws://127.0.0.1:{web.port}{path}", additional_headers=headers, proxy=None)
        response = refusal.value.response
        assert response.status_code == 401
        assert list(json.loads(response.body)) == ["error"]


def test_an_upload_is_refused_before_it_is_read(server, web):
    """Nothing of the body is ever sent, so an answer means that nothing was waited for."""
    head = [
        f"POST {BUILDS} HTTP/1.1",
        "Content-Type: multipart/form-data; boundary=x",
        "Expect: 100-continue",
    ]
    key = f"Authorization: Bearer {server.key}"
    assert reply(web.open([*head, "Content-Length: 1000"]))[0] == 401
    assert reply(web.open([*head, key, "Content-Length: 999999999999"]))[0] == 413
    assert reply(web.open([*head, key, "Transfer-Encoding: chunked"]))[0] == 411
    assert reply(web.open([*head, key]))[0] == 411
    assert uploads(server) == []


def test_revoking_a_key_ends_its_websockets_only(server, web):
    server.runner.script(1, 1, block=True)
    server.submit()
    other = server.store.accounts.create_key("desktop")
    with web.follow(1) as mine, web.follow(1, key=other) as theirs:
        mine.recv(PATIENCE)
        server.revoke("laptop")
        with pytest.raises(ConnectionClosed) as end:
            while True:
                mine.recv(PATIENCE)
        assert end.value.rcvd.code == CLOSE_BAD_KEY
        server.runner.release(1, 1)
        assert messages(theirs)[-1]["build"]["state"] == "passed"


# Submitting


def test_files_are_submitted_and_built(server, web, tmp_path):
    request = files_request(command=("test", "a b", ""))
    response = web.http.post(BUILDS, **form(request, zipped(tmp_path)))
    assert response.status_code == 201
    view = BuildView.model_validate(response.json())
    assert (view.id, view.command, view.client) == (1, ["test", "a b", ""], "laptop")
    assert server.finished(1).state == State.PASSED
    assert uploads(server) == []


def test_a_full_queue_is_trouble_that_passes(server, tmp_path):
    server.engine.pause("anna", lambda: None)
    server.limits(max_queued=1)
    server.restart()
    server.submit()
    for options in (
        {"json": github_request().model_dump(mode="json")},
        form(files_request(), zipped(tmp_path)),
    ):
        response = ask(server, "POST", BUILDS, **options)
        assert error_of(response, 503) == "the queue is full: 1 build is waiting"
        assert response.headers["Retry-After"] == "30"
    assert len(uploads(server)) == 1 and len(server.store.list(server.caller)) == 1


def test_a_github_commit_is_submitted(server):
    response = ask(
        server,
        "POST",
        BUILDS,
        content=github_request().model_dump_json(),
        headers=bearer(server.key) | {"Content-Type": "application/json; charset=utf-8"},
    )
    assert response.status_code == 201
    assert response.json()["commit"] == "c" * 40


def test_the_same_request_twice_is_one_build(server, tmp_path):
    for request in (files_request(), github_request()):
        options = (
            {"json": request.model_dump(mode="json")}
            if request.source.kind == "github"
            else form(request, zipped(tmp_path))
        )
        first, second = (ask(server, "POST", BUILDS, **options) for _ in range(2))
        assert (first.status_code, second.status_code) == (201, 200)
        assert first.json()["id"] == second.json()["id"]
        changed = request.model_copy(update={"command": ["other"]})
        if request.source.kind == "github":
            options = {"json": changed.model_dump(mode="json")}
        else:
            options = form(changed, zipped(tmp_path))
        error_of(ask(server, "POST", BUILDS, **options), 409)
    assert len(server.store.list(server.caller)) == 2
    server.finished(1)
    server.finished(2)
    assert uploads(server) == []


@pytest.mark.parametrize(
    ("request_", "message"),
    [
        (files_request(project="nope"), "nope"),
        (files_request(command=()), "command"),
        (github_request(), "takes no zip"),
    ],
)
def test_a_form_that_the_engine_refuses(server, tmp_path, request_, message):
    response = ask(server, "POST", BUILDS, **form(request_, zipped(tmp_path)))
    assert message in error_of(response, 422)
    assert uploads(server) == [] and server.store.list(server.caller) == []


GITHUB = github_request().model_dump(mode="json")
FILES_SOURCE = files_request().model_dump(mode="json")["source"]


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (GITHUB | {"project": "nope"}, "nope"),
        (GITHUB | {"command": []}, "command"),
        (GITHUB | {"command": [""]}, "command"),
        (GITHUB | {"source": GITHUB["source"] | {"repo": "owner/other"}}, "repository"),
        (GITHUB | {"request_id": "secret-text"}, "request_id"),
        (GITHUB | {"command": "secret-text"}, "command"),
        (GITHUB | {"command": [1] * 1000}, "command"),
        (GITHUB | {"source": {"kind": "x" * 5000}}, "source"),
        (GITHUB | {"source": GITHUB["source"] | {"repo": "x" * 1000}}, "repo"),
        (GITHUB | {"source": GITHUB["source"] | {"ref": "x" * 1000}}, "ref"),
        (GITHUB | {"source": FILES_SOURCE | {"tree": "x" * 1000}}, "tree"),
        (GITHUB | {"source": FILES_SOURCE | {"head": "x" * 1000}}, "head"),
        (GITHUB | {"secret-text": 1}, "the request: it has a field that this server does not know"),
        (
            GITHUB | {"source": GITHUB["source"] | {"secret-text": 1}},
            "source.github: it has a field that this server does not know",
        ),
        (
            GITHUB | {"source": {"kind": "secret-text"}},
            "source: its 'kind' must be one of 'github', 'files'",
        ),
        ({}, "request_id"),
        ([], "object"),
    ],
)
def test_a_bad_request_is_refused(server, body, message):
    error = error_of(ask(server, "POST", BUILDS, json=body), 422)
    assert message in error and "secret-text" not in error and len(error) < 1100
    assert server.store.list(server.caller) == []


@pytest.mark.parametrize(
    "body",
    [b"", b"{", b"\xff", b"[" * 100_000, json.dumps(GITHUB).replace("test", "\\ud800").encode()],
)
def test_json_that_cannot_be_read(server, body):
    headers = bearer(server.key) | {"Content-Type": "application/json"}
    error_of(ask(server, "POST", BUILDS, content=body, headers=headers), 422)


@pytest.mark.parametrize("kind", [None, "text/plain", "application/x-www-form-urlencoded"])
def test_a_body_of_another_kind_is_refused(server, kind):
    headers = bearer(server.key) | ({"Content-Type": kind} if kind else {})
    error = error_of(ask(server, "POST", BUILDS, content=json.dumps(GITHUB), headers=headers), 422)
    assert "application/json" in error


REQUEST = part("request", files_request().model_dump_json().encode())
SOURCE = part("source", b"zip", '; filename="s.zip"')


@pytest.mark.parametrize(
    ("boundary", "body"),
    [
        ("x", REQUEST + b"--x--\r\n"),
        ("x", SOURCE + b"--x--\r\n"),
        ("x", REQUEST + SOURCE),  # which has no end
        ("x", REQUEST + SOURCE + SOURCE + b"--x--\r\n"),
        ("x", REQUEST + REQUEST + SOURCE + b"--x--\r\n"),
        ("x", REQUEST + SOURCE + part("other", b"") + b"--x--\r\n"),
        ("x", part("request", b"{") + SOURCE + b"--x--\r\n"),
        ("x", b"--x\r\nX-Other: 1\r\n\r\n\r\n--x--\r\n"),
        ("x", b"--x--\r\n"),
        ("x", b"nothing of the kind"),
        ("x", b""),
        ("y", REQUEST + SOURCE + b"--x--\r\n"),
        ("y" * 1000, REQUEST + SOURCE + b"--x--\r\n"),
        (None, REQUEST + SOURCE + b"--x--\r\n"),
    ],
)
def test_a_form_that_is_not_right(server, boundary, body):
    kind = "multipart/form-data" + (f"; boundary={boundary}" if boundary else "")
    headers = bearer(server.key) | {"Content-Type": kind}
    error_of(ask(server, "POST", BUILDS, content=body, headers=headers), 422)
    assert uploads(server) == [] and server.store.list(server.caller) == []


@pytest.fixture
def broken_store(server, monkeypatch):
    def fail(*args):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(server.store, "earlier", fail)


def test_an_upload_is_deleted_if_the_store_fails(server, tmp_path, broken_store):
    error_of(ask(server, "POST", BUILDS, **form(files_request(), zipped(tmp_path))), 500)
    assert uploads(server) == []


def test_an_upload_is_deleted_if_no_thread_can_take_it_over(server, tmp_path, monkeypatch):
    read_request = uploads_module._read_request

    def refuse(thread):
        raise RuntimeError("can't start new thread")

    with monkeypatch.context() as patch:

        def read_and_refuse(data):  # the last step before the hand-over
            assert len(uploads(server)) == 1
            patch.setattr(threading.Thread, "start", refuse)
            return read_request(data)

        patch.setattr(uploads_module, "_read_request", read_and_refuse)
        answer = ask(server, "POST", BUILDS, **form(files_request(), zipped(tmp_path)))
    error_of(answer, 500)
    assert uploads(server) == []


def upload_form(tmp_path):
    made = uploads_module.UploadForm(
        "multipart/form-data; boundary=x", tmp_path / "incoming", 1000, 1000
    )
    made.feed(REQUEST + SOURCE + b"--x--\r\n")
    made.finish()
    return made


def test_an_upload_has_one_owner(tmp_path):
    """Of the engine's thread and a request that is given up, only the first gets the file."""
    path = tmp_path / "incoming"
    made = upload_form(tmp_path)
    assert made.hand_over() == path
    made.discard()
    assert path.exists()
    path.unlink()
    made = upload_form(tmp_path)
    made.discard()
    assert not path.exists()
    with pytest.raises(uploads_module.GivenUp):
        made.hand_over()


def test_a_write_that_comes_too_late_makes_no_new_file(tmp_path):
    made = uploads_module.UploadForm(
        "multipart/form-data; boundary=x", tmp_path / "incoming", 1000, 1000
    )
    made.discard()
    with pytest.raises(uploads_module.GivenUp):
        made.feed(REQUEST + SOURCE)
    assert not (tmp_path / "incoming").exists()


def test_a_repeat_is_no_new_build_while_the_first_waits_for_github(server, web, monkeypatch):
    both, resolve = threading.Barrier(2), server.github.resolve

    def together(*args):
        both.wait(PATIENCE)
        return resolve(*args)

    monkeypatch.setattr(server.github, "resolve", together)
    answers = []
    sending = [
        threading.Thread(target=lambda: answers.append(web.http.post(BUILDS, json=GITHUB)))
        for _ in range(2)
    ]
    for thread in sending:
        thread.start()
    for thread in sending:
        thread.join()
    assert sorted(answer.status_code for answer in answers) == [200, 201]
    assert len({answer.json()["id"] for answer in answers}) == 1


# Limits


@pytest.mark.parametrize(
    ("command", "status"),
    [
        (["x"] * 1024, 201),
        (["x"] * 1025, 422),
        (["x", "€" * 43690 + "xx"], 422),
        (["€" * 43690 + "xx"], 201),  # 131,072 bytes
        ([1] * 500_000, 422),
    ],
)
def test_the_size_of_a_command(server, command, status):
    response = ask(server, "POST", BUILDS, json=GITHUB | {"command": command})
    assert response.status_code == status
    if status == 422:
        error = error_of(response, 422)
        assert error.startswith("command") and len(error) < 200


def test_a_question_for_a_pass_that_is_too_long(web):
    """Past 64 KB of address and headers it never gets to the API: uvicorn refuses it itself."""
    path = f"/api/v1/passes?project=example&tree={TREE}&command="
    assert web.raw("GET", path + "x" * 60_000, bearer(web.server.key))[0] == 404
    status, body, _ = web.raw("GET", path + "&command=".join("x" * 1025), bearer(web.server.key))
    assert status == 422 and b"command" in body
    with socket.create_connection(("127.0.0.1", web.port), PATIENCE) as sock:
        sock.sendall(f"GET {path}".encode().ljust(app_module.HEADER_LIMIT + 1, b"x"))
        answer = b"".join(iter(lambda: sock.recv(65536), b""))
    assert answer.startswith(b"HTTP/1.1 400 ")
    assert answer.endswith(b"\r\n\r\nInvalid HTTP request received.")


def test_a_zip_of_the_largest_size_is_taken_and_no_larger(server, web):
    for size, status in ((UPLOAD_LIMIT, 201), (UPLOAD_LIMIT + 1, 413)):
        response = web.http.post(BUILDS, **form(files_request(), os.urandom(size)))
        assert response.status_code == status, response.text
    assert "zip" in error_of(response, 413)
    assert len(server.store.list(server.caller)) == 1


def test_a_client_that_sends_everything_first_gets_to_see_the_answer(server, web):
    response = web.http.post(BUILDS, **form(files_request(), bytes(20 * MIB)))
    error_of(response, 413)


def test_the_request_in_a_form_is_limited(server):
    response = ask(
        server,
        "POST",
        BUILDS,
        app=make_app(server, body=1000),
        **form(files_request(command=("x" * 1000,)), b"zip"),
    )
    assert "request" in error_of(response, 413)
    assert uploads(server) == []


@pytest.mark.parametrize("path", [BUILDS, f"{BUILDS}/1/cancel"])
def test_other_bodies_are_limited(server, web, path):
    with serve(server, body=1000) as web:
        headers = {"Content-Type": "application/json"}
        response = web.http.post(path, content=b"x" * 1001, headers=headers)
        error_of(response, 413)
        assert web.http.post(path, content=b"x" * 1000, headers=headers).status_code != 413


def test_a_body_is_limited_while_it_is_read(server):
    """Also if there is more of it than its length says."""
    app, sent = make_app(server, body=1000), []
    scope = {
        "type": "http",
        "method": "POST",
        "path": BUILDS,
        "raw_path": BUILDS.encode(),
        "query_string": b"",
        "headers": [
            (b"authorization", f"Bearer {server.key}".encode()),
            (b"content-type", b"application/json"),
            (b"content-length", b"10"),
        ],
    }
    reads = []

    async def receive():
        reads.append(1)
        return {"type": "http.request", "body": b"x" * 400, "more_body": len(reads) < 1000}

    async def send(message):
        sent.append(message)

    async def call():
        async with asyncio.timeout(PATIENCE):
            await app(scope, receive, send)

    asyncio.run(call())
    assert sent[0]["status"] == 413


@pytest.mark.parametrize("length", ["-1", "x", "1_0", "9" * 5000])
def test_a_length_that_is_none(server, length):
    headers = bearer(server.key) | {"Content-Length": length}
    response = ask(server, "POST", BUILDS, content=b"x", headers=headers)
    assert response.status_code in (400, 413) and list(response.json()) == ["error"]


def is_closed(sock):
    try:
        return sock.recv(1) == b""
    except ConnectionError:
        return True


def test_a_connection_that_sends_no_request_is_closed(server, monkeypatch):
    monkeypatch.setattr(app_module, "IDLE_PATIENCE", 0.1)
    server.runner.script(1, 1, block=True)
    server.submit()
    with serve(server) as web, web.follow(1) as events:
        silent = socket.create_connection(("127.0.0.1", web.port), PATIENCE)
        begun = web.open([f"GET {HEALTH} HTTP/1.1"])
        until(lambda: b"ok" in begun.recv(1000))
        slow = web.upload(length=1000)
        for sock in (silent, begun):
            sock.sendall(b"GET /")  # and nothing more
            assert is_closed(sock)
            sock.close()
        slow.sendall(b"x" * 1000)  # a request that is under way is not idle
        assert reply(slow)[0] == 422
        server.runner.release(1, 1)
        assert messages(events)[-1]["build"]["state"] == "passed"


def test_too_many_connections(server, monkeypatch):
    monkeypatch.setattr(app_module, "CONNECTIONS", 3)
    with serve(server) as web:
        kept = [socket.create_connection(("127.0.0.1", web.port)) for _ in range(3)]
        until(lambda: len(web.web.server_state.connections) == 3)
        with socket.create_connection(("127.0.0.1", web.port), PATIENCE) as sock:
            assert is_closed(sock)
        for sock in kept:
            sock.close()
        until(lambda: not web.web.server_state.connections)
        assert web.raw("GET", HEALTH)[0] == 200


def test_two_uploads_at_once(server, web, tmp_path):
    begun = [web.upload(body=SOURCE[:-2] + b"y" * 50_000) for _ in range(2)]
    until(lambda: len(uploads(server)) == 2)
    assert not any(name.startswith("build-") for name in uploads(server))
    response = web.http.post(BUILDS, **form(files_request(), zipped(tmp_path)))
    error_of(response, 503)
    assert int(response.headers["Retry-After"]) > 0
    assert web.http.post(BUILDS, json=GITHUB | {"request_id": str(uuid4())}).status_code == 201
    begun[0].close()  # an upload cut short leaves nothing, and makes room
    until(lambda: len(uploads(server)) == 1)
    until(lambda: web.http.post(BUILDS, **form(files_request(), b"zip")).status_code == 201)
    begun[1].close()
    until(lambda: uploads(server) == [])
    assert len(server.store.list(server.caller)) == 2


def test_an_upload_that_stops_is_given_up(server):
    with serve(server, body_patience=0.1) as web:
        status, body = reply(web.upload(body=SOURCE))
    assert status == 408 and "error" in body
    assert uploads(server) == [] and server.store.list(server.caller) == []


def test_a_body_without_a_key_has_to_arrive_in_time(server):
    """Or anybody could hold all connections by sending a byte now and then."""
    with serve(server, body_time_without_key=0.5) as web:
        head = ["POST /api/v1/session HTTP/1.1", "Content-Length: 1000"]
        with closing(web.open([*head, "Content-Type: application/json"], b"{")) as sock:
            began = time.monotonic()
            while not select.select([sock], [], [], 0.05)[0]:
                assert time.monotonic() - began < 5, "it goes on for ever"
                sock.sendall(b" ")
            answer = b""
            while data := sock.recv(65536):  # until the server closes the connection
                answer += data
        assert answer.startswith(b"HTTP/1.1 408 ") and b"did not arrive" in answer
        # Somebody with a key may take longer.
        with closing(web.upload(length=1000)) as sock:
            for _ in range(20):
                sock.sendall(b"-")
                assert not select.select([sock], [], [], 0.05)[0]
    assert Limits().body_time_without_key == 10


@pytest.mark.parametrize("free", [50 * GIB - 1, OSError("/data: input/output error")])
def test_no_upload_on_a_full_disk(server, tmp_path, free):
    server.free = free
    response = ask(server, "POST", BUILDS, **form(files_request(), zipped(tmp_path)))
    error = error_of(response, 503)
    assert "disk" in error and "/data" not in error
    assert int(response.headers["Retry-After"]) > 0
    assert ask(server, "POST", BUILDS, json=GITHUB).status_code == 201


def test_an_upload_that_cannot_be_written(server, tmp_path, monkeypatch, caplog):
    def fail(self, *args, **kwargs):
        raise OSError(28, "No space left on device", str(self))

    monkeypatch.setattr(uploads_module.UploadForm, "feed", fail)
    response = ask(server, "POST", BUILDS, **form(files_request(), zipped(tmp_path)))
    error = error_of(response, 500)
    assert "space" not in error and str(server.data) not in error
    assert "No space left" in caplog.text
    assert uploads(server) == []


# Reading


def test_a_build_and_its_last_lines(server):
    build_id = finished_build(server, b"".join(b"%d\n" % n for n in range(100)))
    detail = BuildDetail.model_validate(ask(server, "GET", f"{BUILDS}/{build_id}").json())
    assert detail.state == State.PASSED
    assert detail.tail == [str(n) for n in range(70, 100)]


def test_the_list(server):
    server.project("other")
    server.restart()
    for project in ("example", "other", "example"):
        server.finished(server.submit(project))

    def ids(query):
        response = ask(server, "GET", f"{BUILDS}{query}")
        assert response.status_code == 200
        return [BuildView.model_validate(view).id for view in response.json()]

    assert ids("") == [3, 2, 1]
    assert ids("?project=example") == [3, 1]
    assert ids("?state=passed&project=other") == [2]
    assert ids("?state=failed") == ids("?project=nope") == []
    assert ids("?limit=1") == [3] and len(ids("?limit=200")) == 3


def test_the_list_has_50_builds_unless_asked_for_more(server, monkeypatch):
    asked = []
    monkeypatch.setattr(server.store, "list", lambda *args: asked.append(args) or [])
    ask(server, "GET", BUILDS)
    assert asked == [(server.caller, None, None, 50, False, None)]


@pytest.mark.parametrize(
    "path",
    [
        f"{BUILDS}?limit=0",
        f"{BUILDS}?limit=201",
        f"{BUILDS}?limit=secret-text",
        f"{BUILDS}?state=secret-text",
        f"{BUILDS}/secret-text",
        f"{BUILDS}/1/logs?offset=-1",
        f"{BUILDS}/1/logs?offset=secret-text",
        f"{BUILDS}/1/logs?offset={2**64}",
        f"{BUILDS}/{2**64}",
    ],
)
def test_a_bad_number_or_state(server, path):
    server.submit()
    assert "secret-text" not in error_of(ask(server, "GET", path), 422)


@pytest.mark.parametrize("build_id", [0, 9, 2**63 - 1])
def test_an_unknown_build(server, build_id):
    for method, what in (("GET", ""), ("GET", "/logs"), ("POST", "/cancel")):
        response = ask(server, method, f"{BUILDS}/{build_id}{what}")
        assert str(build_id) in error_of(response, 404)


def chunk(server, build_id, offset, app=None):
    response = ask(server, "GET", f"{BUILDS}/{build_id}/logs?offset={offset}", app)
    assert response.status_code == 200
    return LogChunk.model_validate(response.json())


def test_logs_are_read_from_an_offset(server):
    server.runner.script(1, 1, output=[b"one\n", b"two\n"], block=True)
    server.submit()
    until(lambda: server.text(1) == "one\ntwo\n")
    assert chunk(server, 1, 0) == LogChunk(
        offset=0, next_offset=8, text="one\ntwo\n", complete=False
    )
    assert chunk(server, 1, 4).text == "two\n"
    server.runner.release(1, 1)
    server.finished(1)
    assert chunk(server, 1, 4) == LogChunk(offset=4, next_offset=8, text="two\n", complete=True)
    for offset in (8, 9, 2**40, 2**63 - 1):  # at the end and past it
        assert chunk(server, 1, offset) == LogChunk(
            offset=offset, next_offset=offset, text="", complete=True
        )


def test_a_log_chunk_is_limited_and_splits_no_character(server):
    text = "a€😀b" * 50
    build_id = finished_build(server, text.encode())
    app, offset, found = make_app(server, log_chunk=10), 0, []
    while True:
        got = chunk(server, build_id, offset, app)
        assert got.text and len(got.text.encode()) <= 10
        found.append(got.text)
        offset = got.next_offset
        if got.complete:
            break
    assert "".join(found) == text and offset == len(text.encode())
    assert Limits().log_chunk == MIB


def test_a_log_that_ends_inside_a_character_has_an_end(server):
    build_id = finished_build(server, b"ab\xe2\x82")
    got = chunk(server, build_id, 0)
    assert got.text == "ab" and not got.complete
    assert chunk(server, build_id, got.next_offset).complete


def passes(server, **query):
    return ask(server, "GET", "/api/v1/passes", params={"project": "example", **query})


def test_a_pass_is_found_by_tree_or_commit(server):
    server.finished(server.submit_github())
    server.finished(server.submit(command=("test", "a b", "")))
    assert passes(server, tree=TREE, command="test").json()["id"] == 1
    assert passes(server, commit="c" * 40, command="test").json()["id"] == 1
    # The same files passed, though they were not sent as this commit.
    for wanted in ({"tree": TREE}, {"commit": "c" * 40}):
        assert passes(server, **wanted, command=["test", "a b", ""]).json()["id"] == 2


def test_nothing_else_is_a_pass(server):
    server.runner.script(2, 1, exit_code=1)
    server.finished(server.submit(command=("test", "a b")))
    server.finished(server.submit(command=("failing",)))
    for command in ("test", ["test", "a", "b"], ["a b", "test"], ["test", "a b", ""], "failing"):
        error_of(passes(server, tree=TREE, command=command), 404)
    command = ["test", "a b"]
    error_of(passes(server, tree="0" * 40, command=command), 404)
    error_of(passes(server, commit="0" * 40, command=command), 404)
    assert passes(server, tree=TREE, command=command).status_code == 200
    server.project(version="newer")
    server.restart()
    error_of(passes(server, tree=TREE, command=command), 404)


@pytest.mark.parametrize(
    "query",
    [
        {"command": "test"},
        {"command": "test", "tree": TREE, "commit": "c" * 40},
        {"command": "test", "tree": TREE, "ref": "main"},
        {"command": "test", "commit": "c" * 40, "ref": "main"},
        {"command": "test", "tree": TREE, "commit": "c" * 40, "ref": "main"},
        {"tree": TREE},
        {"tree": "short", "command": "test"},
        {"commit": "main", "command": "test"},
        {"tree": TREE, "command": "test", "project": "nope"},
    ],
)
def test_a_question_for_a_pass_that_is_not_right(server, query):
    why = error_of(passes(server, **query), 422)
    if len(query.keys() & {"tree", "commit", "ref"}) != 1:
        assert why == "give either a tree, a commit or a ref"
    assert server.github.resolved == []


def test_a_pass_by_ref(server):
    server.finished(server.submit())  # of uploaded files, which are those of the branch as well
    assert passes(server, ref="feature/a", command="test").json()["id"] == 1
    assert server.github.resolved == [("owner/name", "feature/a")]
    error_of(passes(server, ref="feature/a", command="other"), 404)
    server.github.files = FILES[:1]  # the branch moves on
    error_of(passes(server, ref="feature/a", command="test"), 404)


def test_a_pass_by_ref_without_a_repository(server):
    server.project(github=None)
    server.restart()
    why = error_of(passes(server, ref="main", command="test"), 422)
    assert why == "project example has no GitHub repository"
    assert server.github.resolved == []


def test_a_pass_by_ref_that_github_does_not_have(server, caplog):
    """Asked with the real client, as it is the one that has the token."""
    caplog.set_level(logging.DEBUG)
    token, asked = "test-token-not-real", []

    def answer(request):
        asked.append(request.headers["authorization"])
        return httpx.Response(404, json={"message": f"Not Found {token}"})

    server.github = GitHub(token)
    server.github._transport = httpx.MockTransport(answer)
    response = passes(server, ref="gone", command="test")
    why = error_of(response, 422)
    assert why.startswith("owner/name@gone was not found on GitHub: push it first")
    assert asked == [f"Bearer {token}"]  # only once
    assert token not in response.text + str(response.headers) + caplog.text
    error_of(passes(server, ref="a..b", command="test"), 422)
    assert len(asked) == 1


# Users


@pytest.fixture
def people(server, monkeypatch):
    """The keys of two users, and the sign-in of an admin."""
    monkeypatch.setattr(passwords, "_N", 2)  # for quick hashes
    server.project("other")
    server.restart()
    accounts = server.store.accounts
    password = accounts.create_user("anna", Role.ADMIN)
    _, anna = accounts.sign_in("anna", password, False)
    token = accounts.change_password(anna, password, "a password of anna")
    accounts.create_user("bob", Role.USER, ["example"])
    accounts.create_user("carl", Role.USER, ["example", "other"])
    keys = {name: accounts.create_key("pc", name) for name in ("bob", "carl")}
    return keys | {"anna": token}


def test_builds_over_the_api_belong_to_users(server, people, tmp_path):
    for name, key in people.items():
        options = form(files_request(), zipped(tmp_path)) | {"headers": bearer(key)}
        response = ask(server, "POST", BUILDS, **options)
        assert (response.status_code, response.json()["user"]) == (201, name)
        server.finished(response.json()["id"])

    def ids(name):
        return [view["id"] for view in ask_as(name, "GET", BUILDS).json()]

    def ask_as(name, method, path):
        return ask(server, method, path, headers=bearer(people[name]))

    assert (ids("bob"), ids("carl"), ids("anna")) == ([1], [2], [3, 2, 1])
    assert ask_as("anna", "GET", f"{BUILDS}/1").json()["user"] == "bob"
    passed = f"/api/v1/passes?project=example&tree={TREE}&command=test"
    assert [ask_as(name, "GET", passed).json()["id"] for name in people] == [1, 2, 3]


def test_a_pass_of_another_user_is_not_found(server, people):
    finished_build(server)  # which is the admin's
    bob = bearer(people["bob"])
    for command in ("test", "other"):  # one that passed for the admin, and one for nobody
        query = f"/api/v1/passes?project=example&tree={TREE}&command={command}"
        assert "no build" in error_of(ask(server, "GET", query, headers=bob), 404)


def test_a_project_that_may_not_be_used_over_the_api(server, people, tmp_path):
    bob = bearer(people["bob"])
    for project in ("other", "nope"):
        text = f"there is no project '{project}' on this server, or you may not use it"
        sent = files_request(project=project)
        response = ask(server, "POST", BUILDS, **form(sent, zipped(tmp_path)), headers=bob)
        assert error_of(response, 422) == text
        query = f"/api/v1/passes?project={project}&tree={TREE}&command=test"
        assert error_of(ask(server, "GET", query, headers=bob), 422) == text
        assert ask(server, "GET", f"{BUILDS}?project={project}", headers=bob).json() == []
    assert uploads(server) == []


def test_a_ref_is_only_for_projects_one_may_use(server, people):
    bob = bearer(people["bob"])
    for project in ("other", "nope"):
        query = f"/api/v1/passes?project={project}&ref=main&command=test"
        text = f"there is no project '{project}' on this server, or you may not use it"
        assert error_of(ask(server, "GET", query, headers=bob), 422) == text
    assert server.github.resolved == []


@pytest.mark.parametrize(
    ("change", "status", "why"),
    [
        ("given to eve", 404, "no build of these files passed with this command"),
        ("given to fred", 422,
         "there is no project 'example' on this server, or you may not use it"),
        ("revoked", 401, None),
        ("disabled", 401, None),
        ("project taken away", 422,
         "there is no project 'example' on this server, or you may not use it"),
    ],
)  # fmt: skip
def test_who_loses_a_right_while_github_is_asked(server, people, monkeypatch, change, status, why):
    accounts, tree_of = server.store.accounts, server.github.tree_of
    accounts.create_user("eve", Role.USER, ["example"])
    accounts.create_user("fred", Role.USER)
    [key] = accounts.keys("bob")
    other = accounts.identify(accounts.create_key("other", "bob"))  # its build stays bob's
    server.finished(server.engine.submit(files_request(), other, server.zip())[0].id)
    query = "/api/v1/passes?project=example&ref=main&command=test"
    bob = bearer(people["bob"])
    assert ask(server, "GET", query, headers=bob).json()["user"] == "bob"

    def meanwhile(*args):
        match change.split():
            case ["given", "to", name]:
                accounts.give_key(key.id, name)
            case ["revoked"]:
                accounts.revoke_key(key.id)
            case ["disabled"]:
                accounts.change_user("bob", disabled=True)
            case _:
                accounts.change_user("bob", projects=["other"])
        return tree_of(*args)

    monkeypatch.setattr(server.github, "tree_of", meanwhile)
    error = error_of(ask(server, "GET", query, headers=bob), status)
    assert why is None or error == why


@contextmanager
def asked_by_ref(server, web, monkeypatch, keys):
    """Each of the keys asks with a GitHub that answers only at the end. Yields a function that
    asks for another path, and checks at the end that all who waited were answered."""
    go, started, tree_of = threading.Event(), [], server.github.tree_of

    def slow(*args):
        started.append(args)
        assert go.wait(PATIENCE)
        return tree_of(*args)

    def get(key, path):
        response = httpx.get(
            f"http://127.0.0.1:{web.port}{path}", headers=bearer(key), timeout=10, trust_env=False
        )
        return response.status_code, response

    def wait_for_github(key):
        answers.append(
            httpx.get(
                f"http://127.0.0.1:{web.port}{BY_REF}",
                headers=bearer(key),
                timeout=PATIENCE,
                trust_env=False,
            ).status_code
        )

    monkeypatch.setattr(server.github, "tree_of", slow)
    answers = []
    waiting = [threading.Thread(target=wait_for_github, args=(key,)) for key in keys]
    for thread in waiting:
        thread.start()
    try:
        until(lambda: len(started) == len(keys))
        yield get
    finally:
        go.set()
        for thread in waiting:
            thread.join()
    assert answers == [404] * len(keys)


BY_REF = "/api/v1/passes?project=example&ref=main&command=test"


def test_one_user_cannot_take_all_questions_by_ref(server, people, web, monkeypatch):
    bob, second = people["bob"], server.store.accounts.create_key("second", "bob")
    with asked_by_ref(server, web, monkeypatch, [bob] * REFS_PER_USER) as get:
        for key in (bob, second):
            status, response = get(key, BY_REF)
            assert status == 503 and int(response.headers["Retry-After"]) > 0
            # What needs no GitHub is answered all the same.
            assert get(key, BY_REF.replace("example", "nope"))[0] == 422
            assert get(key, BUILDS)[0] == 200
            assert get(key, f"/api/v1/passes?project=example&tree={TREE}&command=test")[0] == 404
        monkeypatch.setattr(server.github, "tree_of", lambda repo, ref: TREE)
        assert get(people["carl"], BY_REF)[0] == 404
    assert get(bob, BY_REF)[0] == 404  # the places are free again


def test_questions_by_ref_are_limited_in_all(server, people, web, monkeypatch):
    accounts = server.store.accounts
    users = [f"user-{number}" for number in range(REFS_AT_ONCE // REFS_PER_USER)]
    for name in users:
        accounts.create_user(name, Role.USER, ["example"])
    keys = [accounts.create_key("pc", name) for name in users] * REFS_PER_USER
    with asked_by_ref(server, web, monkeypatch, keys) as get:
        status, response = get(people["carl"], BY_REF)
        assert status == 503 and "GitHub" in response.json()["error"]
        assert get(people["carl"], BUILDS)[0] == 200
    assert get(people["carl"], BY_REF)[0] == 404


# Cancelling


def test_cancelling(server):
    server.free = 0
    server.submit()
    response = ask(server, "POST", f"{BUILDS}/1/cancel")
    assert response.status_code == 200 and response.json()["state"] == "cancelled"
    assert "finished" in error_of(ask(server, "POST", f"{BUILDS}/1/cancel"), 409)


# Errors


def test_errors_of_the_framework_have_the_same_form(server):
    for method, path, status in (
        ("GET", "/nothing", 404),
        ("GET", f"{BUILDS}/", 404),
        ("GET", "/docs", 404),
        ("GET", "/redoc", 404),
        ("GET", "/openapi.json", 404),
        ("DELETE", BUILDS, 405),
        ("GET", f"{BUILDS}/1/events", 404),
    ):
        response = ask(server, method, path)
        error_of(response, status)
        assert response.headers["Cache-Control"] == "no-store"
    assert ask(server, "GET", BUILDS).headers["Cache-Control"] == "no-store"


def test_an_unexpected_error_is_logged_and_not_shown(server, monkeypatch, caplog):
    def fail(*args):
        raise RuntimeError("trouble in /mnt/secret")

    monkeypatch.setattr(server.store, "list", fail)
    assert "secret" not in error_of(ask(server, "GET", BUILDS), 500)
    assert "trouble in /mnt/secret" in caplog.text
    caplog.clear()
    monkeypatch.setattr(server.store.accounts, "identify", fail)
    assert "secret" not in error_of(ask(server, "GET", BUILDS), 500)
    assert "trouble in /mnt/secret" in caplog.text


def test_a_slow_github_holds_up_nobody_else(server, web, monkeypatch):
    may_answer, asked = threading.Event(), threading.Event()
    resolve = server.github.resolve

    def slow(*args):
        asked.set()
        may_answer.wait(PATIENCE)
        return resolve(*args)

    monkeypatch.setattr(server.github, "resolve", slow)
    build_id = finished_build(server, b"text")
    answers = []
    submitting = threading.Thread(
        target=lambda: answers.append(web.http.post(BUILDS, json=GITHUB).status_code)
    )
    submitting.start()
    try:
        assert asked.wait(PATIENCE)
        assert web.raw("GET", HEALTH)[0] == 200
        assert web.http.get(BUILDS).status_code == 200
        with web.follow(build_id) as events:
            assert messages(events)[-1]["chunk"]["text"] == "text"
        assert answers == []
    finally:
        may_answer.set()
        submitting.join()
    assert answers == [201]


# Health


def test_health(server):
    response = ask(server, "GET", HEALTH, headers={})
    assert (response.status_code, response.json()) == (200, {"status": "ok"})
    server.runner.failing.add("healthy")
    response = ask(server, "GET", HEALTH, headers={})
    assert error_of(response, 503) == "Docker does not answer"


def test_a_health_check_that_fails(server, monkeypatch, caplog):
    def fail():
        raise RuntimeError("trouble in /mnt/secret")

    monkeypatch.setattr(server.runner, "healthy", fail)
    assert error_of(ask(server, "GET", HEALTH, headers={}), 503) == "Docker does not answer"
    assert "trouble in /mnt/secret" in caplog.text


def test_health_while_docker_hangs(server, monkeypatch):
    checks, may_answer = [], threading.Event()

    def hang():
        checks.append(1)
        may_answer.wait(PATIENCE)
        return True

    monkeypatch.setattr(server.runner, "healthy", hang)
    with serve(server, health_patience=0.1, health_reuse=PATIENCE) as web:
        try:
            for _ in range(3):
                assert web.raw("GET", HEALTH)[0] == 503
            assert checks == [1]
        finally:
            may_answer.set()
        until(lambda: web.raw("GET", HEALTH)[0] == 200)
    assert checks == [1]
    assert Limits().health_patience < 3


def test_a_health_check_is_reused_for_a_while(server, monkeypatch):
    checks = []
    monkeypatch.setattr(server.runner, "healthy", lambda: checks.append(1) or True)
    with serve(server, health_reuse=PATIENCE) as web:
        for _ in range(3):
            assert web.raw("GET", HEALTH)[0] == 200
    assert checks == [1]


# WebSockets


def messages(events):
    """All that comes until the server closes, which it must do as finished."""
    found = []
    while True:
        try:
            found.append(json.loads(events.recv(PATIENCE)))
        except ConnectionClosed as end:
            assert end.rcvd.code == CLOSE_FINISHED
            return found


def test_a_build_is_followed_to_its_end(server, web):
    server.free = 0
    server.runner.script(1, 1, output=["a€\n".encode(), b"b\n"], block=True)
    server.submit()
    with web.follow(1) as events:
        first = json.loads(events.recv(PATIENCE))
        assert first["type"] == "state" and first["build"]["state"] == "queued"
        server.free = 100 * GIB
        found = []
        while sum(len(m["chunk"]["text"]) for m in found if m["type"] == "log") < 5:
            found.append(json.loads(events.recv(PATIENCE)))
        server.runner.release(1, 1)
        found += messages(events)
    views = [BuildView.model_validate(m["build"]) for m in found if m["type"] == "state"]
    chunks = [LogChunk.model_validate(m["chunk"]) for m in found if m["type"] == "log"]
    assert views[-1].state == State.PASSED
    assert all(one != other for one, other in zip(views, views[1:], strict=False))
    assert "".join(c.text for c in chunks) == "a€\nb\n"
    assert chunks[0].offset == 0
    assert all(a.next_offset == b.offset for a, b in zip(chunks, chunks[1:], strict=False))


def test_the_final_state_comes_before_the_rest_of_the_log(server):
    build_id = finished_build(server, b"0123456789")
    with serve(server, event_chunk=4) as web, web.follow(build_id, "?offset=2") as events:
        state, *chunks = messages(events)
    assert state["build"]["state"] == "passed"
    assert [m["chunk"]["text"] for m in chunks] == ["2345", "6789"]
    assert chunks[-1]["chunk"] == {
        "offset": 6, "next_offset": 10, "text": "6789", "complete": True,
    }  # fmt: skip


def test_following_from_past_the_end(server, web):
    build_id = finished_build(server, b"text")
    with web.follow(build_id, f"?offset={2**63 - 1}") as events:
        assert [m["type"] for m in messages(events)] == ["state"]


def test_nothing_is_sent_while_nothing_changes(server, web, monkeypatch):
    server.runner.script(1, 1, block=True)
    server.submit()
    server.until_started(1)
    until(lambda: server.view(1).state == State.RUNNING)
    looks, visible = [], server.store.visible
    with web.follow(1) as events:
        assert json.loads(events.recv(PATIENCE))["build"]["state"] == "running"
        monkeypatch.setattr(
            server.store, "visible", lambda *args: looks.append(args) or visible(*args)
        )
        until(lambda: len(looks) > 10)
        with pytest.raises(TimeoutError):
            events.recv(0)
        events.send("what a client sends is ignored")
        server.runner.release(1, 1)
        assert messages(events)[-1]["build"]["state"] == "passed"


def test_a_ping_keeps_an_idle_connection(server):
    server.runner.script(1, 1, block=True)
    server.submit()
    pings = []

    class Client(logging.Handler):
        def emit(self, record):
            if "PING" in record.getMessage():
                pings.append(record)

    logger = logging.Logger("client", logging.DEBUG)
    logger.addHandler(Client())
    options = {"ws_ping_interval": 0.02}
    with serve(server, options) as web, web.follow(1, logger=logger, ping_interval=None):
        until(lambda: len(pings) > 2)
    assert web_config(None).ws_ping_interval == 20


def test_an_unknown_build_has_its_own_close_code(server, web):
    with web.follow(9) as events:
        with pytest.raises(ConnectionClosed) as end:
            events.recv(PATIENCE)
    assert end.value.rcvd.code == CLOSE_NO_BUILD


@pytest.mark.parametrize(
    ("who", "change", "code"),
    [
        ("bob", {"disabled": True}, CLOSE_BAD_KEY),
        ("bob", {"projects": ["other"]}, CLOSE_NO_BUILD),
        # An admin's sign-in, which sees the builds of all.
        ("anna", {"role": Role.USER, "projects": ["example"]}, CLOSE_NO_BUILD),
        # An admin's key, which may use all projects.
        ("anna's key", {"role": Role.USER, "projects": ["other"]}, CLOSE_NO_BUILD),
    ],
)
def test_an_account_that_changes_while_it_follows(server, people, web, who, change, code):
    server.runner.script(1, 1, block=True)
    keys = people | {"anna's key": server.key}
    accounts = server.store.accounts
    sender = accounts.identify(keys["bob" if who == "anna" else who])
    server.engine.submit(files_request(), sender, server.zip())
    accounts.create_user("dora", Role.ADMIN)  # as the last admin has to stay one
    with (
        web.follow(1, key=keys[who]) as events,
        closing(Store(server.data / "localmason.db")) as elsewhere,
    ):
        assert json.loads(events.recv(PATIENCE))["build"]["user"] == sender.user
        elsewhere.accounts.change_user(who.partition("'")[0], **change)
        with pytest.raises(ConnectionClosed) as end:
            while True:
                events.recv(PATIENCE)
        assert end.value.rcvd.code == code


def test_an_account_that_changes_and_still_sees_the_build(server, people, web):
    server.runner.script(1, 1, block=True)
    server.submit()  # which is the admin's
    server.store.accounts.create_user("dora", Role.ADMIN)
    with web.follow(1, key=people["anna"]) as events:
        events.recv(PATIENCE)
        server.store.accounts.change_user("anna", role=Role.USER, projects=["example"])
        time.sleep(3 * LIMITS.key_check)
        server.runner.release(1, 1)
        assert messages(events)[-1]["build"]["state"] == "passed"


@pytest.mark.parametrize("when", ["between two checks", "within a check"])
@pytest.mark.parametrize("change", ["key given", "promoted"])
def test_a_build_that_stays_visible_is_followed_on(server, people, monkeypatch, change, when):
    """Although the caller, as it was at the last check, would no longer see it."""
    server.runner.script(1, 1, block=True)
    accounts = server.store.accounts
    bob = accounts.identify(people["bob"])
    server.engine.submit(files_request(), bob, server.zip())
    accounts.create_user("dora", Role.USER, ["example"])

    def make_change():
        if change == "key given":
            accounts.give_key(bob.credential[1], "dora")
        else:
            accounts.change_user("bob", role=Role.ADMIN, projects=[])

    again, changes = accounts.again, [make_change]

    def again_then_change(caller):
        found = again(caller)
        if changes:
            changes.pop()()
        return found

    with serve(server, key_check=60) as web:
        if when == "within a check":
            monkeypatch.setattr(accounts, "again", again_then_change)
        with web.follow(1, key=people["bob"]) as events:
            events.recv(PATIENCE)
            if when == "between two checks":
                make_change()
            else:
                until(lambda: not changes)
            time.sleep(10 * LIMITS.poll)
            server.runner.release(1, 1)
            assert messages(events)[-1]["build"]["state"] == "passed"


@pytest.mark.parametrize("first", ["the look", "the check"])
def test_nothing_is_sent_once_a_check_has_found_the_build_hidden(server, people, first):
    """Also if the answer to a look, which was asked before, comes at the same moment."""
    finished_build(server, b"secret")
    accounts = server.store.accounts
    reader = app_module.Reader(server.config, server.store, server.engine, server.github)
    sent, answers = [], []

    class Threads:
        async def run(self, call, *args):
            if looks := call == reader.look:
                result = call(*args)
                assert result
            else:
                accounts.change_user("anna", role=Role.USER, projects=["other"])
                result = call(*args)
            future = asyncio.get_running_loop().create_future()
            answers.append((looks, future, result))
            if len(answers) == 2:
                # Each in a turn of its own, or the one that is awaited here would be first.
                answers.sort(key=lambda answer: answer[0], reverse=first == "the look")
                for _, waiting, found in answers:
                    asyncio.get_running_loop().call_soon(waiting.set_result, found)
            return await future

    class Socket:
        state = SimpleNamespace(caller=server.store.accounts.identify(people["anna"]))
        application_state = WebSocketState.CONNECTED

        async def accept(self):
            pass

        async def receive(self):
            await asyncio.Event().wait()

        async def send_json(self, message):
            sent.append(message)

        async def close(self, code):
            sent.append(code)

    accounts.create_user("dora", Role.ADMIN)
    follower = app_module.Follower(
        Socket(),
        1,
        0,
        reader=reader,
        store=server.store,
        engine=server.engine,
        threads=Threads(),
        limits=LIMITS,
    )
    asyncio.run(asyncio.wait_for(follower.run(), PATIENCE))
    assert sent == [CLOSE_NO_BUILD]


@pytest.mark.parametrize(
    ("path", "status"),
    [
        (f"{BUILDS}/1/events?offset=-1", 422),
        (f"{BUILDS}/1/events?offset=x", 422),
        (f"{BUILDS}/x/events", 422),
        ("/nothing", 404),
        (BUILDS, 404),
    ],
)
def test_a_websocket_that_is_not_right(server, web, path, status):
    with pytest.raises(InvalidStatus) as refusal:
        connect(f"ws://127.0.0.1:{web.port}{path}", additional_headers=bearer(server.key),
                proxy=None)  # fmt: skip
    assert refusal.value.response.status_code == status
    assert list(json.loads(refusal.value.response.body)) == ["error"]


def test_trouble_while_following(server, web, monkeypatch, caplog):
    server.submit()

    def fail(build_id):
        raise RuntimeError("trouble in /mnt/secret")

    monkeypatch.setattr(server.engine, "log", fail)
    with web.follow(1) as events, pytest.raises(ConnectionClosed) as end:
        events.recv(PATIENCE)
    assert end.value.rcvd.code == CLOSE_FAILED and "secret" not in end.value.rcvd.reason
    assert "trouble in /mnt/secret" in caplog.text


@pytest.fixture
def slow_reader(server, web, monkeypatch):
    """A client that asks for a log of 32 MB and reads nothing. Gives how far the server got."""
    server.size = 32 * MIB
    finished_build(server, b"x" * server.size)
    read, furthest = LogFile.read, {}

    def noted(self, offset, *args):
        text, after = read(self, offset, *args)
        furthest[offset] = furthest.get(offset, 0) + 1
        return text, after

    monkeypatch.setattr(LogFile, "read", noted)
    with web.follow_unread(1, 4096):
        until(lambda: 0 in furthest)
        yield furthest


def test_a_slow_reader_is_not_read_ahead_for(server, web, slow_reader):
    other = server.store.accounts.create_key("desktop")
    with web.follow(1, key=other, max_size=None) as events:  # which is not held up
        found = messages(events)
    assert sum(len(m["chunk"]["text"]) for m in found[1:]) == server.size
    twice = [offset for offset, times in slow_reader.items() if times > 1]
    assert max(twice) < server.size / 2


def test_a_revoked_key_ends_a_slow_reader(server, web, slow_reader):
    follower = until(lambda: [t for t in web.web.server_state.tasks])
    server.revoke("laptop")
    until(lambda: all(task.done() for task in follower))


@pytest.fixture
def at_its_end(server, monkeypatch):
    """A client that has asked for a finished build and was sent all but the close, which cannot
    go out until the client reads. The time for other closes is over by then."""
    monkeypatch.setattr(app_module, "CLOSE_PATIENCE", 0.05)
    finished_build(server, b"x" * 8 * MIB)

    async def started():
        pass

    monkeypatch.setattr(server.engine, "start", started)
    server.engine._timing = replace(FAST, close=0.5)
    config = web_config(make_app(server, event_chunk=8 * MIB))
    with running(server, WebServer(config, server.engine)) as web:
        read, was_read = LogFile.read, threading.Event()

        def noted(self, *args):
            found = read(self, *args)
            was_read.set()
            return found

        monkeypatch.setattr(LogFile, "read", noted)
        # Windows would take all of it at once from the server, for a client that reads nothing.
        web.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 0)
        with web.follow_unread(1, 65536) as sock:
            assert was_read.wait(PATIENCE)
            time.sleep(0.5)  # nothing shows that the server waits, so give it time to give up
            [web.follower] = web.web.server_state.tasks
            web.client = sock
            yield web


def closing_frame(code):
    return b"\x88\x02" + code.to_bytes(2)


def last_bytes(sock, pause=0):
    """Read until the server's close frame, or until the connection ends without one."""
    last = b""
    while data := sock.recv(65536):
        time.sleep(pause)
        last = (last + data)[-4:]
        if last[:2] == b"\x88\x02":
            break
    return last


def test_a_slow_client_is_told_that_the_build_is_finished(at_its_end):
    assert last_bytes(at_its_end.client, pause=0.01) == closing_frame(CLOSE_FINISHED)


@pytest.mark.parametrize("why", ["revoked", "gone", "stopping"])
def test_waiting_for_a_slow_client_at_the_end_can_be_cut_short(server, at_its_end, why):
    web = at_its_end
    assert not web.follower.done()
    if why == "revoked":
        server.revoke("laptop")
    elif why == "gone":
        web.client.close()
    else:
        web.web.handle_exit(15, None)
    until(web.follower.done)
    assert app_module.FINISH_CLOSE_PATIENCE > PATIENCE  # so that is not why


def test_a_revoked_client_that_is_slow_gets_the_reason(server, web, monkeypatch):
    server.runner.script(1, 1, block=True)
    server.submit()
    server.until_started(1)
    monkeypatch.setattr(app_module, "CLOSE_PATIENCE", PATIENCE)
    (server.data / "logs" / "1.log").write_bytes(b"x" * 8 * MIB)
    again, found = server.store.accounts.again, []

    def noted(caller):
        found.append(again(caller))
        return found[-1]

    monkeypatch.setattr(server.store.accounts, "again", noted)
    with web.follow_unread(1, 65536) as sock:
        until(lambda: found)  # the connection is accepted
        server.revoke("laptop")
        until(lambda: found[-1] is None)
        assert last_bytes(sock) == closing_frame(CLOSE_BAD_KEY)


def test_the_time_for_a_close():
    """More than a moment of a weak network, and less than uvicorn gives it when stopping."""
    assert 2 < app_module.CLOSE_PATIENCE < app_module.FINISH_PATIENCE


# Stopping


@pytest.fixture
def stoppable(server, monkeypatch):
    """The server as main() runs it, with an engine that has been started already."""

    async def started():
        pass

    monkeypatch.setattr(server.engine, "start", started)
    server.engine._timing = replace(FAST, close=0.5)
    web = WebServer(web_config(make_app(server)), server.engine)
    with running(server, web) as web:
        web.stop = lambda: web.web.handle_exit(15, None)
        yield web


def test_the_engine_is_closed_before_open_requests_are_finished(server, stoppable):
    """A build that ends together with the machine must not be taken for one that passed."""
    web = stoppable
    server.runner.script(1, 1, block=True)
    server.submit()
    server.until_started(1)
    upload = web.upload(body=SOURCE[:-2] + b"y" * 2000)
    with web.follow(1) as events:
        events.recv(PATIENCE)
        until(lambda: any(name.startswith("incoming-") for name in uploads(server)))
        close, may_close = server.engine.close, threading.Event()

        async def slow_close():
            await close()
            while not may_close.is_set():
                await asyncio.sleep(0.01)

        server.engine.close = slow_close
        began = time.monotonic()
        web.stop()
        try:
            until(lambda: server.engine.closing)
            server.runner.release(1, 1)  # as the command does when it is told to stop
            for path in (HEALTH, BUILDS):
                response = web.http.get(path)
                error_of(response, 503)
                assert int(response.headers["Retry-After"]) > 0
            with pytest.raises(ConnectionClosed) as end:
                while True:
                    events.recv(PATIENCE)
            assert end.value.rcvd.code == CLOSE_STOPPING
            assert reply(upload)[0] == 503
            assert web.raw("GET", HEALTH)[0] == 503  # it is still there, as the engine is closing
        finally:
            may_close.set()
    web.thread.join(PATIENCE)
    assert not web.thread.is_alive() and time.monotonic() - began < 10
    assert server.view(1).state == State.RUNNING


def test_an_upload_does_not_go_on_while_the_server_stops(server, stoppable):
    upload = stoppable.upload(body=SOURCE[:-2] + b"y" * 2000)
    until(lambda: len(uploads(server)) == 1)
    stoppable.stop()
    assert reply(upload)[0] == 503
    stoppable.thread.join(PATIENCE)
    assert uploads(server) == [] and server.store.list(server.caller) == []


def test_a_request_that_waits_for_github_is_given_up(server, stoppable, monkeypatch):
    """It is answered, and the process does not wait for its thread."""
    asked, may_answer = threading.Event(), threading.Event()

    def hang(*args):
        asked.set()
        may_answer.wait(PATIENCE)
        return "c" * 40

    monkeypatch.setattr(server.github, "resolve", hang)
    stoppable.web.config.timeout_graceful_shutdown = 0.2
    responses = []
    submitting = threading.Thread(
        target=lambda: responses.append(stoppable.http.post(BUILDS, json=GITHUB))
    )
    submitting.start()
    assert asked.wait(PATIENCE)
    stoppable.stop()
    submitting.join()
    stoppable.thread.join(PATIENCE)
    assert not stoppable.thread.is_alive()
    error_of(responses[0], 503)
    may_answer.set()


def test_no_request_is_accepted_before_the_engine_has_started(server, monkeypatch):
    may_start, starting = threading.Event(), threading.Event()

    async def slow_start():
        starting.set()
        while not may_start.is_set():
            await asyncio.sleep(0.01)

    monkeypatch.setattr(server.engine, "start", slow_start)
    web = Web(server, WebServer(web_config(make_app(server)), server.engine))
    web.thread.start()
    try:
        assert starting.wait(PATIENCE)
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", web.port), 0.3)
        may_start.set()
        until(lambda: web.web.started)
        assert web.http.get(HEALTH).status_code == 200
    finally:
        may_start.set()
        web.http.close()
        web.web.should_exit = True
        web.thread.join(PATIENCE)


# The program


class Program:
    """main() in a process of its own, with stand-ins for Docker and the container's limits."""

    def __init__(self, tmp_path, hang=False, make_data=True, **environment):
        self.data = tmp_path / "data"
        if make_data:
            self.data.mkdir(exist_ok=True)
        config = tmp_path / "localmason.toml"
        config.write_text(
            f"data_dir = {json.dumps(str(self.data))}\n"
            'host_data_dir = "/srv/localmason"\n'
            f'[projects.example]\nimage = "sha256:{"a" * 64}"\n',
            encoding="utf-8",
        )
        values = {
            "LOCALMASON_CONFIG": str(config),
            "LOCALMASON_HOST": "127.0.0.1",
            "LOCALMASON_PORT": "0",
            "LOCALMASON_GITHUB_TOKEN": "github-token-value",
            "TEST_HANG": "1" if hang else "",
        }
        self.process = subprocess.Popen(
            [sys.executable, "-W", "error", str(Path(__file__).with_name("serve.py"))],
            env=os.environ | values | environment,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.lines = []
        self.reader = threading.Thread(target=lambda: self.lines.extend(self.process.stdout))
        self.reader.start()

    def port(self):
        def found():
            assert self.process.poll() is None, "".join(self.lines)
            return [line for line in list(self.lines) if "listening on" in line]

        return int(until(found)[0].rsplit(":", 1)[1])

    def stop(self):
        self.process.stdin.write("stop\n")
        self.process.stdin.flush()

    def ended(self):
        code = self.process.wait(PATIENCE)
        self.reader.join()
        self.process.stdin.close()
        self.process.stdout.close()
        return code, "".join(self.lines)

    def kill(self):
        if self.process.poll() is None:
            self.process.kill()
            self.ended()


@pytest.fixture
def program(tmp_path):
    made = []

    def start(**options):
        made.append(Program(tmp_path, **options))
        return made[-1]

    yield start
    for one in made:
        one.kill()


def new_key(data):
    with closing(Store(data / "localmason.db")) as store:
        return store.accounts.create_key("laptop", "admin")


def test_the_program_makes_a_default_admin_who_has_to_choose_a_password(program):
    warning = "the account admin still has the default password"
    started = program()
    url = f"http://127.0.0.1:{started.port()}/api/v1"
    with httpx.Client(base_url=url, trust_env=False, timeout=PATIENCE) as client:
        default, chosen = "localmason", "a password of the owner"
        answer = client.post("/session", json={"name": "admin", "password": default}).json()
        assert answer["session"]["must_change_password"]
        signed_in = bearer(answer["token"])
        assert client.get("/users", headers=signed_in).status_code == 403
        change = {"old": default, "new": chosen}
        answer = client.post("/session/password", json=change, headers=signed_in).json()
        users = client.get("/users", headers=bearer(answer["token"])).json()
        assert [user["name"] for user in users] == ["admin"]
    started.stop()
    code, output = started.ended()
    assert code == 0 and warning in output
    again = program()
    again.port()
    again.stop()
    code, output = again.ended()
    assert code == 0 and warning not in output


@pytest.mark.parametrize("hang", [False, True])
def test_the_program_serves_until_it_is_told_to_stop(program, hang):
    started = program(hang=hang)
    port = started.port()
    key = new_key(started.data)
    address = f"127.0.0.1:{port}"
    with httpx.Client(base_url=f"http://{address}", trust_env=False, timeout=PATIENCE) as client:
        assert client.get(HEALTH).status_code == (503 if hang else 200)
        assert client.get(f"{BUILDS}?key={key}").status_code == 401
        assert client.get(f"{BUILDS}/%0Aforged/{key}", headers=bearer(key)).status_code == 404
        assert client.get(f"{BUILDS}/{SIGN_IN}", headers=bearer(key)).status_code == 422
        request = files_request().model_dump_json()
        files = {"source": b"uploaded-content"}
        response = client.post(BUILDS, data={"request": request}, files=files, headers=bearer(key))
        assert response.status_code in (201, 503)  # the disk here may be full
        with (
            connect(
                f"ws://{address}{BUILDS}/9/events?key={key}",
                additional_headers=bearer(key),
                proxy=None,
            ) as events,
            pytest.raises(ConnectionClosed),
        ):
            events.recv(PATIENCE)
    began = time.monotonic()
    started.stop()
    code, output = started.ended()
    assert code == 0 and time.monotonic() - began < 12
    assert "Traceback" not in output
    assert key not in output and SIGN_IN not in output and "?" not in output
    assert "github-token-value" not in output and "uploaded-content" not in output
    for line in output.splitlines():
        assert line[:4].isdecimal() and line.split()[2] in ("INFO", "WARNING"), line
    assert f"GET {BUILDS} 401" in output


def test_a_second_server_on_the_same_folder_does_not_start(program):
    first = program()
    first.port()
    code, output = program().ended()
    assert code == 1
    assert "another server" in output and "Traceback" not in output
    assert first.process.poll() is None


@pytest.mark.parametrize(
    ("environment", "message"),
    [
        ({"LOCALMASON_PORT": "http"}, "LOCALMASON_PORT"),
        ({"LOCALMASON_PORT": "70000"}, "LOCALMASON_PORT"),
        ({"LOCALMASON_HOST": "192.0.2.1"}, "192.0.2.1"),
        ({"LOCALMASON_CONFIG": "missing.toml"}, "missing.toml"),
        ({"LOCALMASON_GITHUB_TOKEN": "a\nb-secret"}, "token"),
    ],
)
def test_the_program_says_plainly_why_it_does_not_start(program, environment, message):
    code, output = program(**environment).ended()
    assert code == 1
    assert message in output and "Traceback" not in output and "secret" not in output


def test_the_program_does_not_start_without_the_mount_for_files(program, tmp_path):
    folder = tmp_path / "artifacts"
    folder.mkdir()
    config = tmp_path / "files.toml"
    config.write_text(
        f"data_dir = {json.dumps(str(tmp_path / 'data'))}\n"
        f"artifacts_dir = {json.dumps(str(folder))}\n"
        'host_data_dir = "/srv/localmason"\n',
        encoding="utf-8",
    )
    code, output = program(LOCALMASON_CONFIG=str(config)).ended()
    assert code == 1
    assert "artifacts_dir" in output and "not a mount" in output and "Traceback" not in output


def test_a_folder_for_files_that_does_not_answer(monkeypatch, caplog, tmp_path):
    answer = threading.Event()
    monkeypatch.setattr(app_module, "check_folder", lambda folder: answer.wait(PATIENCE))
    caplog.set_level(logging.INFO)
    try:
        with pytest.raises(app_module.StartError, match="did not answer") as refusal:
            app_module.check_files_folder(tmp_path, patience=0.01)
    finally:
        answer.set()
    assert str(tmp_path) in str(refusal.value) and str(tmp_path) in caplog.text
    app_module.check_files_folder(tmp_path)

    def refuse(folder):
        raise ConfigError("not a mount")

    monkeypatch.setattr(app_module, "check_folder", refuse)
    with pytest.raises(ConfigError, match="not a mount"):
        app_module.check_files_folder(tmp_path)


def test_the_program_checks_its_limits_before_anything_else(program, tmp_path):
    """The other settings are wrong as well, and what it would make later is not there."""
    (tmp_path / "cpu.max").write_text("max 100000")
    (tmp_path / "memory.max").write_text("max")
    started = program(
        TEST_CGROUP=str(tmp_path), LOCALMASON_PORT="http", LOCALMASON_GITHUB_TOKEN="a b"
    )
    code, output = started.ended()
    assert code == 1
    [line] = output.splitlines()
    assert line.endswith("cannot start: the server container must be limited to 1 CPUs (--cpus)")
    assert list(started.data.iterdir()) == []


def test_a_missing_data_folder(program):
    code, output = program(make_data=False).ended()
    assert code == 1 and "data folder" in output and "Traceback" not in output


def test_the_defaults(monkeypatch):
    for name in ("LOCALMASON_HOST", "LOCALMASON_PORT"):
        monkeypatch.delenv(name, raising=False)
    assert app_module.address() == ("0.0.0.0", 8090)
    assert Limits().uploads == 2 and Limits().body == MIB

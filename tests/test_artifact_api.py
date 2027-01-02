"""Handing out the files of builds: who gets them, addresses that work once, and hanging shares."""

# ruff: noqa: F811 - the fixtures are imported
import hashlib
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from types import SimpleNamespace

import pytest
from test_app import BUILDS, bearer, error_of, people, serve, server  # noqa: F401
from test_engine import PATIENCE, until

from localmason.protocol import State
from localmason.server import artifact_api, artifacts
from localmason.server.artifact_api import AT_ONCE, LINKS_EACH

FILES = f"{BUILDS}/1/artifacts"
LINK = f"{FILES}/link"
LARGE = 30_000_000  # bytes, which no buffer on the way takes


@pytest.fixture
def downloads(monkeypatch):
    """The downloads of each app that is made, the latest last."""
    made = []

    class Watched(artifact_api.Downloads):
        def __init__(self, *args):
            super().__init__(*args)
            made.append(self)

    monkeypatch.setattr(artifact_api, "Downloads", Watched)
    return made


@pytest.fixture
def keeping(server, tmp_path, monkeypatch):
    """A server that keeps files, with one build that has some."""
    server.kept = tmp_path / "artifacts"
    server.kept.mkdir()
    server.limits(artifacts_dir=server.kept)
    monkeypatch.setattr(artifacts, "is_mounted", lambda folder: True)
    server.restart()
    server.submit(artifacts=["docs", "run.py"])
    assert server.finished(1).artifacts
    return server


@pytest.fixture
def web(keeping, downloads):
    with serve(keeping) as web:
        yield web


def kept_zip(server):
    return server.engine.artifact(1, server.caller)


def no_places(downloads):
    return not downloads[-1]._under_way


class Hang:
    """Opening a zip hangs, as on a share that does not answer."""

    def __init__(self, monkeypatch):
        self.count, self.end = 0, threading.Event()
        original = artifact_api._Download._open

        def hang(download, path):
            self.count += 1
            assert self.end.wait(PATIENCE)
            return original(download, path)

        monkeypatch.setattr(artifact_api._Download, "_open", hang)


def test_the_zip_is_sent(keeping, web):
    answer = web.http.get(FILES)
    view = keeping.view(1).artifacts
    assert answer.status_code == 200 and answer.content == kept_zip(keeping).read_bytes()
    assert hashlib.sha256(answer.content).hexdigest() == view.sha256
    headers = answer.headers
    assert headers["Content-Length"] == str(view.size)
    assert headers["Content-Type"] == "application/zip"
    assert headers["Content-Disposition"] == 'attachment; filename="localmason-example-1.zip"'
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers.get_list("Cache-Control") == ["no-store"]


def test_another_users_files(keeping, people, downloads):
    with serve(keeping) as web:
        for method, path in (("GET", FILES), ("POST", LINK)):
            answer = web.http.request(method, path, headers=bearer(people["bob"]))
            assert error_of(answer, 404) == "there is no build 1"
            assert web.http.request(method, path).status_code == 200


def test_files_that_were_never_kept(keeping, web):
    keeping.submit()
    keeping.submit(artifacts=["nothing"])
    keeping.runner.script(4, 1, exit_code=1)
    keeping.submit(artifacts=["docs"])
    for build_id, words in (
        (2, "there are no files of build 2"),
        (3, "there are no files of build 3: 'nothing' does not exist after the build"),
        (4, "there are no files of build 4: the build did not pass"),
        (9, "there is no build 9"),
    ):
        if build_id < 9:
            keeping.finished(build_id)
        for method, more in (("GET", ""), ("POST", "/link")):
            answer = web.http.request(method, f"{BUILDS}/{build_id}/artifacts{more}")
            assert error_of(answer, 404).startswith(words)


def test_files_that_were_deleted(keeping, web):
    link = web.http.post(LINK).json()["path"]
    path = kept_zip(keeping)
    path.rename(path.with_suffix(".away"))  # as when it goes between the look and the opening
    for address in (FILES, link):
        assert "deleted" in error_of(web.http.get(address), 410)
    keeping.now += timedelta(days=8)
    assert "after 7 days" in error_of(web.http.get(FILES), 410)
    assert "after 7 days" in error_of(web.http.post(LINK), 410)


def test_a_zip_that_cannot_be_read(keeping, web, downloads):
    path = kept_zip(keeping)
    path.unlink()
    path.mkdir()
    answer = web.http.get(FILES)
    assert "cannot read" in error_of(answer, 503) and "Retry-After" not in answer.headers
    until(lambda: no_places(downloads))


def test_a_link_works_once_and_without_a_key(keeping, web):
    answer = web.http.post(LINK)
    assert answer.status_code == 200 and list(answer.json()) == ["path"]
    path = answer.json()["path"]
    assert path.startswith("/api/v1/downloads/") and len(path) > 50
    status, body, headers = web.raw("GET", path)
    assert (status, body) == (200, kept_zip(keeping).read_bytes())
    assert headers["Content-Disposition"].startswith("attachment;")
    assert web.raw("GET", path)[0] == 404
    assert web.raw("GET", "/api/v1/downloads/x")[0] == 404


def test_a_link_is_valid_for_60_seconds(keeping, web, monkeypatch):
    now = made = time.monotonic()
    monkeypatch.setattr(artifact_api, "time", SimpleNamespace(monotonic=lambda: now))
    first, second = (web.http.post(LINK).json()["path"] for _ in range(2))
    now = made + 59.9
    assert web.raw("GET", first)[0] == 200
    now = made + 60  # not 0.1 more, which can round to less than this
    assert web.raw("GET", second)[0] == 404


def test_a_link_has_the_rights_that_its_maker_has_now(keeping, web):
    path = web.http.post(LINK).json()["path"]
    keeping.revoke("laptop")
    assert web.raw("GET", path)[0] == 404


def test_the_number_of_links_is_limited(keeping, web):
    links = artifact_api.Links(60)
    first, second, *_ = [links.make(keeping.caller, 1) for _ in range(LINKS_EACH + 1)]
    assert links.take(first) is None and links.take(second)


def test_the_secret_is_not_in_the_log(keeping, web, caplog):
    caplog.set_level(logging.DEBUG)
    # The test's own client, and uvicorn's log of requests, which web_config() turns off.
    others = ("httpx", "httpcore", "uvicorn.access")
    path = web.http.post(LINK).json()["path"]
    secret = path.rpartition("/")[2]
    odd = path.replace("downloads", "%64ownloads")
    for address in (odd, path.upper(), f"{path}/", path.replace("/v1/", "/v1//"), path, path):
        web.raw("GET", address)
    web.raw("DELETE", path)
    # The line of a request may come after the one of the next, as it follows the answer.
    asked = re.compile("(GET|DELETE) .*, [0-9.]+ s$")
    until(lambda: sum(bool(asked.search(r.getMessage())) for r in list(caplog.records)) == 7)
    lines = [r.getMessage() for r in caplog.records if not r.name.startswith(others)]
    assert not any(secret.lower() in line.lower() for line in lines)
    assert sum("GET /api/v1/downloads/… 200" in line for line in lines) == 1
    assert sum("/api/v1/downloads/… 40" in line for line in lines) == 6


def test_a_fifth_download_is_refused(keeping, web, monkeypatch, downloads):
    hang = Hang(monkeypatch)
    link = web.http.post(LINK).json()["path"]
    with ThreadPoolExecutor(AT_ONCE) as pool:
        under_way = [pool.submit(web.http.get, FILES) for _ in range(AT_ONCE)]
        until(lambda: hang.count == AT_ONCE)
        for path in (FILES, link):
            answer = web.http.get(path)
            assert "sending other files" in error_of(answer, 503)
            assert int(answer.headers["Retry-After"]) > 0
        assert web.http.get(f"{BUILDS}/1").status_code == 200  # which needs a thread as well
        hang.end.set()
        assert [one.result().status_code for one in under_way] == [200] * AT_ONCE
    until(lambda: no_places(downloads))
    assert web.http.get(link).status_code == 200  # the refusal did not use it up


def test_downloads_that_hang_keep_their_places(keeping, downloads, monkeypatch):
    hang = Hang(monkeypatch)
    with serve(keeping, download_patience=0.05) as web:
        for _ in range(AT_ONCE):
            answer = web.http.get(FILES)
            assert "does not answer" in error_of(answer, 503)
        assert "sending other files" in error_of(web.http.get(FILES), 503)
        assert web.http.get(BUILDS).status_code == 200
        hang.end.set()
        until(lambda: no_places(downloads))
    with serve(keeping) as web:
        assert web.http.get(FILES).status_code == 200


def begin(web, size=LARGE):
    """A download of a large file, of which only the beginning is read."""
    path = kept_zip(web.server)
    path.write_bytes(bytes(size))
    sock = web.open([f"GET {FILES} HTTP/1.1", f"Authorization: Bearer {web.server.key}"])
    assert sock.recv(12) == b"HTTP/1.1 200"
    return path, sock


@pytest.mark.skipif(os.name == "nt", reason="Windows does not delete an open file")
def test_a_zip_that_is_deleted_while_it_is_sent(keeping, web):
    path, sock = begin(web)
    path.unlink()
    with closing(sock), sock.makefile("rb") as file:
        while file.readline().strip():
            pass
        assert len(file.read(LARGE)) == LARGE


def test_a_client_that_leaves_gives_its_place_back(keeping, web, downloads):
    begin(web)[1].close()
    until(lambda: no_places(downloads))
    assert web.http.get(BUILDS).status_code == 200


def test_a_client_that_takes_nothing_loses_its_place(keeping, downloads):
    with serve(keeping, download_patience=0.2) as web:
        with closing(begin(web)[1]):
            until(lambda: no_places(downloads))


def test_a_zip_that_becomes_shorter_is_not_taken_for_whole(keeping, web, monkeypatch):
    original = artifact_api._Download._open
    monkeypatch.setattr(
        artifact_api._Download, "_open", lambda download, path: original(download, path) + 5
    )
    with pytest.raises(Exception, match="(?i)peer closed|incomplete"):
        web.http.get(FILES)


def test_files_while_they_are_collected(keeping, web, monkeypatch):
    """The command has passed, and there is no zip yet."""
    reached, go_on = threading.Event(), threading.Event()
    original = artifacts.collect

    def collect(*args, **options):
        reached.set()
        assert go_on.wait(PATIENCE)
        return original(*args, **options)

    monkeypatch.setattr(artifacts, "collect", collect)
    keeping.submit(artifacts=["docs"])
    assert reached.wait(PATIENCE)
    assert error_of(web.http.get(f"{BUILDS}/2/artifacts"), 404) == "there are no files of build 2"
    go_on.set()
    assert keeping.finished(2).state == State.PASSED

"""Nothing here reaches a registry: httpx.MockTransport answers in their place."""

import asyncio
import base64
import gzip
import hashlib
import http.client
import inspect
import json
import logging
import os
import random
import re
import signal
import socket
import tempfile
import threading
import time
import tracemalloc
from contextlib import AsyncExitStack, closing, contextmanager
from dataclasses import dataclass
from io import BytesIO

import httpx
import pytest
from test_engine import until

from localmason.server import packages
from localmason.server.app import listen
from localmason.server.package_store import PackageStore

PATIENCE = 30  # seconds, far more than anything here takes
JSON = "application/vnd.pypi.simple.v1+json"
PIP = f"{JSON}, application/vnd.pypi.simple.v1+html; q=0.1, text/html; q=0.01"
SHORT = "application/vnd.npm.install-v1+json"
NPM = f"{SHORT}; q=1.0, application/json; q=0.8, */*"
OURS = "LocalMason's package cache: "

WHEEL = b"the wheel " * 500
OTHER = b"another wheel " * 500
FILES = "https://files.pythonhosted.org"
WHEEL_PATH = "packages/c0/01/demo-1.0-py3-none-any.whl"
OTHER_PATH = "packages/c0/02/other-1.0-py3-none-any.whl"


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def integrity(data):
    return "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()


def simple(**changes):
    """PyPI's list of the versions of demo."""
    file = {
        "filename": "demo-1.0-py3-none-any.whl",
        "url": f"{FILES}/{WHEEL_PATH}",
        "hashes": {"sha256": sha256(WHEEL)},
        "requires-python": ">=3.8,<4",
        "yanked": 'it is "bad" <really> \u00e9',
        "core-metadata": {"sha256": "ab" * 32},
        "size": len(WHEEL),
    }
    return {
        "files": [file | changes],
        "meta": {"_last-serial": 1, "api-version": "1.4"},
        "name": "demo",
        "versions": ["1.0"],
    }


def manifest(**dist):
    return {
        "name": "ms",
        "dist-tags": {"latest": "2.1.3"},
        "versions": {
            "2.1.2": {"dist": {"tarball": "https://registry.npmjs.org/ms/-/ms-2.1.2.tgz"}},
            "2.1.3": {"dist": {"tarball": "https://registry.npmjs.org/ms/-/ms-2.1.3.tgz"} | dist},
        },
    }


class Registries:
    """What each address answers. A value that can be called gets the request."""

    def __init__(self):
        self.pages = {}
        self.requests = []

    async def __call__(self, request):
        self.requests.append(request)
        page = self.pages.get(str(request.url), httpx.Response(404, text="none"))
        if callable(page):
            page = page(request)
        if inspect.isawaitable(page):
            page = await page
        if isinstance(page, Exception):
            raise page
        if isinstance(page, dict):
            kind = request.headers["accept"]
            page = httpx.Response(200, json=page, headers={"Content-Type": kind})
        if isinstance(page, bytes):
            page = httpx.Response(200, content=page)
        if page.is_stream_consumed:  # as it was made from bytes, unlike one from a network
            content = page.content

            async def parts():
                yield content[:3000]
                yield content[3000:]

            page = httpx.Response(page.status_code, headers=page.headers, content=parts())
        return page

    def asked(self, part=""):
        return [str(r.url) for r in self.requests if part in str(r.url)]


@dataclass
class Answer:
    status: int
    headers: dict[str, str]
    body: bytes
    whole: bool  # otherwise the connection broke before its end

    @property
    def text(self):
        return self.body.decode()


class Cache:
    def __init__(self, folder, limit=10**9):
        self.registries = Registries()
        self.store = PackageStore(folder, limit)
        client = httpx.AsyncClient(transport=httpx.MockTransport(self.registries))
        self.now = 1000.0
        self.sites = packages.create_sites(self.store, client, lambda: self.now)

    def ask(self, site, path, accept="*/*", method="GET", body=b"", leave_after=None, **headers):
        """Send a request whose path arrives as it is."""
        return asyncio.run(
            self.send(site, path, accept, method, body, leave_after=leave_after, headers=headers)
        )

    async def send(
        self,
        site,
        path,
        accept="*/*",
        method="GET",
        body=b"",
        leave_after=None,
        headers=(),
        client="192.0.2.1",
        left=None,
    ):
        """The same among others. Left is an event for the moment at which the build leaves."""
        sent = []
        left = left or asyncio.Event()
        to_come = [body[:10], body[10:]] if body else [b""]

        async def receive():
            if to_come:
                part = to_come.pop(0)
                return {"type": "http.request", "body": part, "more_body": bool(to_come)}
            await left.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)
            if len(sent) == leave_after:
                left.set()
                await asyncio.sleep(0)

        headers = {"accept": accept} | {
            name.replace("_", "-"): value for name, value in dict(headers).items()
        }
        scope = {
            "type": "http",
            "method": method,
            "path": "/only/raw_path/counts",
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [(name.encode(), value.encode()) for name, value in headers.items()],
            "client": (client, 1234),
        }
        await self.sites[site](scope, receive, send)
        start = sent[0] if sent else {"status": None, "headers": []}
        return Answer(
            start["status"],
            {name.decode(): value.decode() for name, value in start["headers"]},
            b"".join(message.get("body", b"") for message in sent[1:]),
            bool(sent[1:]) and not sent[-1].get("more_body", False),
        )

    def kept(self):
        """The package files in the store."""
        return [path for path in (self.store.folder / "files").rglob("*") if path.is_file()]

    def left(self):
        return list((self.store.folder / "incoming").iterdir())

    def make_lists_old(self):
        for path in (self.store.folder / "lists").rglob("*"):
            if path.is_file():
                os.utime(path, (1000, 1000))


@pytest.fixture
def cache(tmp_path):
    cache = Cache(tmp_path / "packages")
    cache.registries.pages = {
        "https://pypi.org/simple/demo/": simple(),
        f"{FILES}/{WHEEL_PATH}": WHEEL,
        f"{FILES}/{OTHER_PATH}": OTHER,
        f"{FILES}/{WHEEL_PATH}.metadata": b"Metadata-Version: 2.1",
        "https://registry.npmjs.org/ms": manifest(integrity=integrity(WHEEL)),
        "https://registry.npmjs.org/ms/-/ms-2.1.3.tgz": WHEEL,
        "https://registry.npmjs.org/ms/-/ms-2.1.2.tgz": OTHER,
        "https://index.crates.io/na/to/natord": index(("1.0.8", OTHER), ("1.0.9", WHEEL)),
        "https://static.crates.io/crates/natord/natord-1.0.9.crate": WHEEL,
    }
    return cache


def index(*versions, name="natord"):
    lines = [{"name": name, "vers": vers, "cksum": sha256(data)} for vers, data in versions]
    return "".join(json.dumps(line) + "\n" for line in lines).encode()


def wheel(digest=None, path=WHEEL_PATH):
    return f"/files/{digest or sha256(WHEEL)}/{path}"


TARBALL = "/ms/-/ms-2.1.3.tgz"
CRATE = "/crates/natord/1.0.9/download"
# For each registry: the address of a file, and of the same at the registry.
EACH = pytest.mark.parametrize(
    ("site", "path", "upstream"),
    [
        ("pypi", wheel(), f"{FILES}/{WHEEL_PATH}"),
        ("npm", TARBALL, "https://registry.npmjs.org/ms/-/ms-2.1.3.tgz"),
        ("crates", CRATE, "https://static.crates.io/crates/natord/natord-1.0.9.crate"),
    ],
)
LISTS = pytest.mark.parametrize(
    ("site", "path", "upstream"),
    [
        ("pypi", "/simple/demo/", "https://pypi.org/simple/demo/"),
        ("npm", "/ms", "https://registry.npmjs.org/ms"),
        ("crates", "/index/na/to/natord", "https://index.crates.io/na/to/natord"),
    ],
)


def test_the_addresses_that_builds_get():
    assert packages.PORTS == {"pypi": 8101, "npm": 8102, "crates": 8103}
    assert packages.HOST == "localmason-package-cache"


# Files


@EACH
def test_a_file_is_downloaded_once(cache, site, path, upstream):
    for _ in range(2):
        answer = cache.ask(site, path)
        assert (answer.status, answer.body, answer.whole) == (200, WHEEL, True)
        assert answer.headers["content-length"] == str(len(WHEEL))
    assert cache.registries.asked().count(upstream) == 1
    assert len(cache.kept()) == 1


@EACH
def test_a_wrong_checksum_is_never_stored(cache, caplog, site, path, upstream):
    for wrong in (OTHER, WHEEL[:-1], WHEEL + b"x", b""):
        cache.registries.pages[upstream] = wrong
        answer = cache.ask(site, path)
        assert not answer.whole or answer.status == 502
        assert answer.body != wrong or not wrong
        assert cache.kept() == cache.left() == []
    assert "does not have the checksum" in caplog.text


@EACH
def test_a_broken_download_leaves_nothing(cache, site, path, upstream):
    async def parts():
        yield WHEEL[:2000]
        yield WHEEL[2000:3000]
        raise httpx.ReadError("the connection broke")

    cache.registries.pages[upstream] = lambda _: httpx.Response(200, content=parts())
    answer = cache.ask(site, path)
    assert (answer.status, answer.whole) == (200, False)
    assert WHEEL.startswith(answer.body)
    assert cache.kept() == cache.left() == []


def test_a_download_ends_with_the_build_that_wanted_it(cache):
    sent = []

    async def parts():
        for number in range(1000):
            sent.append(number)
            yield b"x" * 1000
            await asyncio.sleep(0)

    cache.registries.pages[f"{FILES}/{WHEEL_PATH}"] = lambda _: httpx.Response(200, content=parts())
    assert not cache.ask("pypi", wheel(), leave_after=3).whole
    assert len(sent) < 1000
    assert cache.kept() == cache.left() == []


@EACH
def test_a_file_that_the_registry_does_not_have(cache, site, path, upstream):
    del cache.registries.pages[upstream]
    answer = cache.ask(site, path)
    assert answer.status == 404
    assert answer.text.startswith(OURS)
    cache.registries.pages[upstream] = httpx.Response(500)
    assert cache.ask(site, path).status == 502


@EACH
def test_unchanged_is_no_answer_for_a_file(cache, site, path, upstream):
    """Nobody has asked the registry whether it changed."""
    cache.registries.pages[upstream] = httpx.Response(304)
    assert cache.ask(site, path).status == 502


def test_a_checksum_that_cannot_be_read_counts_as_none(cache):
    pages = cache.registries.pages
    pages["https://index.crates.io/na/to/natord"] = b'{"vers": "1.0.9", "cksum"\n'
    assert cache.ask("crates", CRATE).status == 404
    pages["https://registry.npmjs.org/ms"] = httpx.Response(
        200, content=b'{"versions"', headers={"Content-Type": SHORT}
    )
    assert cache.ask("npm", TARBALL).body == WHEEL
    assert cache.kept() == []


def test_a_made_up_digest_stores_nothing(cache):
    """Neither can it put another file in the place of one."""
    answer = cache.ask("pypi", wheel(sha256(WHEEL), OTHER_PATH))
    assert not answer.whole or answer.status == 502
    assert cache.kept() == []
    cache.ask("pypi", wheel())
    assert cache.ask("pypi", wheel(sha256(WHEEL), OTHER_PATH)).body == WHEEL
    assert [path.read_bytes() for path in cache.kept()] == [WHEEL]


def test_a_digest_must_be_one(cache):
    for digest in ("a" * 63, sha256(WHEEL).upper(), "a" * 128, "x" * 64):
        assert cache.ask("pypi", wheel(digest)).status == 404
    assert cache.registries.requests == []


def test_metadata_is_passed_on_and_not_stored(cache):
    for _ in range(2):
        answer = cache.ask("pypi", wheel() + ".metadata")
        assert (answer.status, answer.body, answer.whole) == (200, b"Metadata-Version: 2.1", True)
    assert len(cache.registries.requests) == 2
    assert cache.kept() == []


def test_old_npm_packages_are_passed_on_but_not_stored(cache):
    for dist in ({}, {"shasum": "ab" * 20}, {"integrity": "sha1-q6urq6s="}, {"integrity": 5}):
        cache.make_lists_old()
        cache.registries.pages["https://registry.npmjs.org/ms"] = manifest(**dist)
        answer = cache.ask("npm", TARBALL)
        assert (answer.status, answer.body, answer.whole) == (200, WHEEL, True)
    assert cache.kept() == []


def test_the_best_checksum_of_an_npm_package_is_used(cache):
    cache.registries.pages["https://registry.npmjs.org/ms"] = manifest(
        integrity=f"sha1-q6urq6s= {integrity(WHEEL)}?x"
    )
    assert cache.ask("npm", TARBALL).body == WHEEL
    [path] = cache.kept()
    assert path.name == hashlib.sha512(WHEEL).hexdigest()


def test_a_version_that_the_index_does_not_have(cache):
    answer = cache.ask("crates", "/crates/natord/9.9.9/download")
    assert answer.status == 404
    assert cache.registries.asked("static.crates.io") == []


def test_a_plus_in_a_version_is_encoded_for_the_registry(cache):
    pages = cache.registries.pages
    pages["https://index.crates.io/na/to/natord"] = index(("1.0.0+abc", WHEEL))
    pages["https://static.crates.io/crates/natord/natord-1.0.0%2Babc.crate"] = WHEEL
    for plus in ("+", "%2B", "%2b"):
        assert cache.ask("crates", f"/crates/natord/1.0.0{plus}abc/download").body == WHEEL


# Lists


def test_files_of_pypi_come_from_here(cache):
    answer = cache.ask("pypi", "/simple/demo/", PIP)
    assert (answer.status, answer.headers["content-type"]) == (200, JSON)
    assert json.loads(answer.body) == simple(url=wheel())
    assert cache.ask("pypi", json.loads(answer.body)["files"][0]["url"]).body == WHEEL


def test_only_files_that_can_be_checked_are_listed(cache):
    good = simple()["files"][0]
    page = simple() | {
        "files": [
            good | {"url": "https://example.com/demo-1.0.whl"},
            good | {"url": "http://files.pythonhosted.org/demo-1.0.whl"},
            good | {"url": f"{FILES}@example.com/demo-1.0.whl"},
            good | {"url": f"{FILES}/../demo-1.0.whl"},
            good | {"url": 5},
            good | {"hashes": {"md5": "ab" * 16}},
            good | {"hashes": {"sha256": "../../x"}},
            good | {"hashes": None},
            "text",
            good,
        ]
    }
    cache.registries.pages["https://pypi.org/simple/demo/"] = page
    answer = cache.ask("pypi", "/simple/demo/", PIP)
    assert json.loads(answer.body) == simple(url=wheel())


def test_html_for_an_old_pip(cache):
    answer = cache.ask("pypi", "/simple/demo/", "text/html")
    assert answer.headers["content-type"] == "text/html; charset=utf-8"
    assert (
        f'<a href="{wheel()}#sha256={sha256(WHEEL)}" data-requires-python="&gt;=3.8,&lt;4" '
        'data-yanked="it is &quot;bad&quot; &lt;really&gt; \u00e9" '
        f'data-core-metadata="sha256={"ab" * 32}" data-dist-info-metadata="sha256={"ab" * 32}">'
        "demo-1.0-py3-none-any.whl</a>"
    ) in answer.text
    assert cache.ask("pypi", "/simple/demo/", "*/*").body == answer.body
    assert len(cache.registries.requests) == 1


def test_the_rest_of_the_list_is_html_too(cache):
    page = simple(**{"core-metadata": True, "yanked": False, "requires-python": None})
    cache.registries.pages["https://pypi.org/simple/demo/"] = page
    answer = cache.ask("pypi", "/simple/demo/", "text/html")
    assert 'data-core-metadata="true"' in answer.text
    assert "yanked" not in answer.text and "requires-python" not in answer.text


def test_names_of_pypi_are_written_in_one_way(cache):
    for name in ("demo", "Demo", "DEMO"):
        assert cache.ask("pypi", f"/simple/{name}/", PIP).status == 200
    assert len(cache.registries.requests) == 1
    cache.ask("pypi", "/simple/A_b.-c", PIP)
    assert cache.registries.asked()[-1] == "https://pypi.org/simple/a-b-c/"


def test_npm_lists_are_unchanged_and_kept_apart(cache):
    def page(request):
        kind = request.headers["accept"]
        body = b'{"kind": "%s"}' % kind.encode()
        return httpx.Response(200, content=body, headers={"Content-Type": kind})

    cache.registries.pages["https://registry.npmjs.org/ms"] = page
    for _ in range(2):
        for accept, kind in ((NPM, SHORT), ("application/json", "application/json")):
            answer = cache.ask("npm", "/ms", accept)
            assert answer.headers["content-type"] == kind
            assert answer.body == b'{"kind": "%s"}' % kind.encode()
    assert len(cache.registries.requests) == 2


def test_scoped_npm_names(cache):
    registry = "https://registry.npmjs.org"
    tarball = f"{registry}/@types/node/-/node-1.0.0.tgz"
    page = {"versions": {"1.0.0": {"dist": {"tarball": tarball, "integrity": integrity(WHEEL)}}}}
    cache.registries.pages = {f"{registry}/@types%2fnode": page, tarball: WHEEL}
    for path in ("/@types%2fnode", "/@types%2Fnode", "/@types/node", "/%40types%2fnode"):
        assert json.loads(cache.ask("npm", path, NPM).body) == page
    for path in ("/@types/node/-/node-1.0.0.tgz", "/@types%2fnode/-/node-1.0.0.tgz"):
        assert cache.ask("npm", path).body == WHEEL
    assert cache.registries.asked() == [f"{registry}/@types%2fnode", tarball]
    assert len(cache.kept()) == 1


def test_a_scope_may_begin_with_a_dash(cache):
    registry = "https://registry.npmjs.org"
    tarball = f"{registry}/@-xun/debug/-/debug-1.0.0.tgz"
    page = {"versions": {"1.0.0": {"dist": {"tarball": tarball, "integrity": integrity(WHEEL)}}}}
    cache.registries.pages = {f"{registry}/@-xun%2fdebug": page, tarball: WHEEL}
    assert json.loads(cache.ask("npm", "/@-xun%2fdebug", NPM).body) == page
    assert cache.ask("npm", "/@-xun/debug/-/debug-1.0.0.tgz").body == WHEEL


def test_the_index_of_crates(cache):
    answer = cache.ask("crates", "/index/config.json")
    assert json.loads(answer.body) == {"dl": "http://localmason-package-cache:8103/crates"}
    assert cache.registries.requests == []
    answer = cache.ask("crates", "/index/na/to/natord")
    assert answer.body == cache.registries.pages["https://index.crates.io/na/to/natord"]


@pytest.mark.parametrize("name", ["a", "ab", "abc", "abcd", "Abc_D-e"])
def test_where_the_index_has_a_crate(cache, name):
    small = name.lower()
    place = {1: f"1/{small}", 2: f"2/{small}", 3: f"3/a/{small}"}.get(len(name))
    place = place or f"ab/{small[2:4]}/{small}"
    cache.registries.pages[f"https://index.crates.io/{place}"] = index(("1.0.0", WHEEL), name=name)
    cache.registries.pages[f"https://static.crates.io/crates/{name}/{name}-1.0.0.crate"] = WHEEL
    assert cache.ask("crates", f"/index/{place}").status == 200
    assert cache.ask("crates", f"/crates/{name}/1.0.0/download").body == WHEEL
    assert cache.ask("crates", f"/index/xx/yy/{small}").status == 404


@LISTS
def test_a_list_is_fresh_for_a_while(cache, site, path, upstream):
    page = cache.registries.pages[upstream]

    def with_tag(request):
        if request.headers.get("if-none-match") == '"one"':
            return httpx.Response(304)
        headers = {"ETag": '"one"', "Content-Type": "application/json"}
        content = page if isinstance(page, bytes) else json.dumps(page).encode()
        return httpx.Response(200, content=content, headers=headers)

    cache.registries.pages[upstream] = with_tag
    first = cache.ask(site, path)
    assert cache.ask(site, path).body == first.body
    assert len(cache.registries.requests) == 1
    cache.make_lists_old()
    for _ in range(2):  # the second time it is fresh again
        assert cache.ask(site, path).body == first.body
        assert len(cache.registries.requests) == 2
    assert cache.registries.requests[1].headers["if-none-match"] == '"one"'
    again = cache.ask(site, path, if_none_match=first.headers["etag"])
    assert (again.status, again.body, again.whole) == (304, b"", True)


@LISTS
def test_a_list_is_asked_for_again(cache, site, path, upstream):
    first = cache.ask(site, path)
    cache.make_lists_old()
    page = cache.registries.pages[upstream]
    cache.registries.pages[upstream] = (
        page + index(("2.0.0", OTHER)) if isinstance(page, bytes) else page | {"files": []}
    )
    assert cache.ask(site, path).body != first.body
    assert "if-none-match" not in cache.registries.requests[-1].headers


@LISTS
def test_an_old_list_is_used_while_the_registry_is_down(cache, caplog, site, path, upstream):
    first = cache.ask(site, path)
    for down in (
        httpx.ConnectError("no route"),
        httpx.ReadTimeout("nothing came"),
        httpx.Response(503),
        httpx.Response(429),
        httpx.Response(302, headers={"Location": "https://example.com/"}),
    ):
        caplog.clear()
        cache.make_lists_old()
        cache.now += packages.DOWN
        requests = len(cache.registries.requests)
        cache.registries.pages[upstream] = down
        answer = cache.ask(site, path)
        assert (answer.status, answer.body) == (200, first.body)
        assert "an old list is used" in caplog.text
        assert len(cache.registries.requests) == requests + 1


@LISTS
def test_without_a_list_the_error_says_who_it_is_from(cache, site, path, upstream):
    for down in (httpx.ConnectError("no route"), httpx.Response(503)):
        cache.registries.pages[upstream] = down
        answer = cache.ask(site, path)
        assert answer.status == 502
        assert answer.text.startswith(OURS)
        assert answer.headers["content-type"].startswith("text/plain")


@LISTS
def test_what_does_not_exist_is_not_stored(cache, site, path, upstream):
    page = cache.registries.pages.pop(upstream)
    for _ in range(2):
        answer = cache.ask(site, path)
        assert answer.status == 404
        assert answer.text.startswith(OURS)
    assert len(cache.registries.requests) == 2
    cache.registries.pages[upstream] = page
    assert cache.ask(site, path).status == 200


@LISTS
def test_a_list_has_a_limit(cache, monkeypatch, site, path, upstream):
    monkeypatch.setattr(packages, "LIST_LIMIT", 20)
    answer = cache.ask(site, path)
    assert answer.status == 502
    assert "larger than" in answer.text
    assert cache.left() == []


@pytest.mark.parametrize(
    "body",
    [b"", b"[]", b"{", b"<html>", b'{"files": [}', b'{"files": 5}', b"{}", b"[" * 100_000]
    + [b'{"files": [' + b"[" * 100_000],
)
def test_a_list_that_makes_no_sense_is_not_stored(cache, body):
    page = httpx.Response(200, content=body, headers={"Content-Type": JSON})
    cache.registries.pages["https://pypi.org/simple/demo/"] = page
    answer = cache.ask("pypi", "/simple/demo/", PIP)
    assert answer.status == 502
    assert answer.text.startswith(OURS)
    assert cache.left() == []


def test_a_page_of_something_else_is_no_list(cache):
    """Such as the page of a network that first wants one to sign in."""
    page = httpx.Response(200, content=b"<html>", headers={"Content-Type": "text/html"})
    cache.registries.pages["https://registry.npmjs.org/ms"] = page
    assert cache.ask("npm", "/ms", NPM).status == 502


def members(text):
    return [(key, text[value]) for key, value in packages.members(text, "files")]


def test_a_list_is_no_object_of_members():
    """It is refused before any item is taken for a version, and a checksum read from it."""
    with pytest.raises(ValueError):
        next(packages.members('[{"dist": {}}]', "versions"))


def test_an_address_of_half_a_character_is_left_out():
    """Valid JSON, but no address can be spelled with it. The rest of the list is still used."""
    good = simple()["files"][0]
    bad = good | {"url": good["url"] + "\ud800"}
    page = json.dumps(simple() | {"files": [bad, good]}).encode()
    assert len(json.loads(b"".join(packages.pypi_json(BytesIO(page))))["files"]) == 1


def test_members_of_a_list_in_any_order():
    text = ' { "a" : {"files": [1]} , "files" : [ {"x": "]}"} , 2 ] , "b":"\\"files\\"" } '
    assert members(text) == [
        ("a", '{"files": [1]}'),
        (None, '{"x": "]}"}'),
        (None, "2"),
        ("b", '"\\"files\\""'),
    ]
    assert members('{"files": {"a": 1, "b": {}}}') == [(None, "1"), (None, "{}")]
    assert members('{"fil\\u0065s": [1]}') == [(None, "1")]
    assert members('{"files": []}') == []
    for text in ("{}", "[]", '{"files": []} x', '{"files": [1 2]}', '{"files"', '{"files": [x]}'):
        with pytest.raises(ValueError):
            members(text)


def something(random, depth=0):
    kind = random.randrange(5 if depth > 5 else 9)
    if kind < 4:
        texts = ("", '"', "\\", '\\"]', "{[", "a,b:c", "\u00e9\n", "}" * 5)
        return (
            random.choice(texts),
            random.randrange(-9, 9),
            -1.5e-7,
            random.choice([True, None]),
        )[kind]
    if kind < 7:
        return [something(random, depth + 1) for _ in range(random.randrange(5))]
    return {str(key): something(random, depth + 1) for key in range(random.randrange(5))}


@pytest.mark.parametrize("seed", range(20))
def test_a_value_is_skipped_as_a_whole(monkeypatch, seed):
    """As it is not decoded, its end is found by other means than Python's."""
    monkeypatch.setattr(packages, "LOOK_AHEAD", 7)
    monkeypatch.setattr(packages, "BRACKETS", 2)
    generator = random.Random(seed)
    for _ in range(200):
        value = something(generator)
        text = json.dumps(value, indent=generator.choice([None, 1]))
        after = generator.choice(["", " ", ",", "]", '"', "}", "[1]"]) if text[-1] in '"]}' else ""
        reader = packages._Reader(" " + text + after)
        assert reader.value() == slice(1, 1 + len(text))
        if text[0] in '"[{':
            with pytest.raises(ValueError):
                packages._Reader(text[:-1]).value()


DEEP = "[" * 100_000 + "]" * 100_000


def put_lists(cache, more):
    """One of each registry, with more in what is there for the version, written as JSON."""

    def put(url, page, kind):
        body = json.dumps(page).replace('"MORE"', more).encode()
        headers = {"Content-Type": kind}
        cache.registries.pages[url] = httpx.Response(200, content=body, headers=headers)
        return body

    version = manifest(integrity=integrity(WHEEL))
    version["versions"]["2.1.3"] = {"dependencies": "MORE"} | version["versions"]["2.1.3"]
    line = json.loads(index(("1.0.9", WHEEL))) | {"features": "MORE"}
    put("https://pypi.org/simple/demo/", simple(more="MORE"), JSON)
    put("https://index.crates.io/na/to/natord", line, "text/plain")
    return put("https://registry.npmjs.org/ms", version, SHORT)


@pytest.mark.parametrize("more", [DEEP, '{"a":' * 100_000 + "1" + "}" * 100_000])
def test_nesting_does_no_harm(cache, more):
    body = put_lists(cache, more)
    assert cache.ask("npm", "/ms", NPM).body == body
    for path in (("npm", TARBALL), ("crates", CRATE), ("pypi", wheel())):
        assert cache.ask(*path).body == WHEEL
    assert wheel() in cache.ask("pypi", "/simple/demo/").text
    answer = cache.ask("pypi", "/simple/demo/", PIP)
    assert answer.status == 200 and more.encode() in answer.body


@pytest.mark.parametrize("more", ["[" * 100_000, '{"a":' * 100_000])
def test_nesting_that_does_not_end_is_no_list(cache, more):
    put_lists(cache, more)
    assert cache.ask("pypi", "/simple/demo/", PIP).status == 502
    assert cache.ask("crates", CRATE).status == 404
    assert cache.ask("npm", TARBALL).body == WHEEL  # which is passed on
    assert cache.kept() == []


@pytest.mark.parametrize("more", ["[" + "[]," * 300_000 + "1]", "[" + '{"":0},' * 150_000 + "1]"])
def test_a_list_takes_few_times_its_size(cache, more):
    """As Python's objects these take 20 times as much, and who publishes a package could end the
    program with that."""
    body = put_lists(cache, more)
    line = cache.registries.pages["https://index.crates.io/na/to/natord"].content
    page = cache.registries.pages["https://pypi.org/simple/demo/"].content

    def use(read):
        tracemalloc.start()
        try:
            result = read()
            return result, tracemalloc.get_traced_memory()[1] / len(more)
        finally:
            tracemalloc.stop()

    digest, times = use(lambda: packages.npm_digest(BytesIO(body), "ms/-/ms-2.1.3.tgz"))
    assert digest == hashlib.sha512(WHEEL).hexdigest() and times < 5
    digest, times = use(lambda: packages.crate_digest(BytesIO(line), "1.0.9"))
    assert digest == sha256(WHEEL) and times < 5
    for convert in (packages.pypi_json, packages.pypi_html):
        size, times = use(lambda convert=convert: sum(map(len, convert(BytesIO(page)))))
        assert size and times < 5


def test_a_value_that_is_needed_has_a_limit(cache, monkeypatch):
    monkeypatch.setattr(packages, "VALUE_LIMIT", 1000)
    long = "x" * 2000
    body = put_lists(cache, json.dumps(long))  # which nobody needs
    for path in (("npm", TARBALL), ("pypi", wheel()), ("crates", CRATE)):
        assert cache.ask(*path).body == WHEEL
    assert cache.ask("npm", "/ms", NPM).body == body
    assert long in cache.ask("pypi", "/simple/demo/", PIP).text
    cache.make_lists_old()
    pages = cache.registries.pages
    pages["https://registry.npmjs.org/ms"] = manifest(integrity=long)
    pages["https://pypi.org/simple/demo/"] = simple(yanked=long)
    pages["https://pypi.org/simple/other/"] = simple(url=f"{FILES}/{long}")
    answers = [
        cache.ask("npm", TARBALL),
        cache.ask("pypi", "/simple/demo/", "text/html"),
        cache.ask("pypi", "/simple/other/", PIP),
    ]
    for answer in answers:
        assert answer.status == 502
        assert answer.text.startswith(OURS) and "larger than 1000 bytes" in answer.text
    assert cache.ask("npm", "/ms", NPM).status == 200
    assert long in cache.ask("pypi", "/simple/demo/", PIP).text


def test_many_members_take_no_more():
    """Each alone is small, so none of them may be kept."""
    many = "".join(f'"{number}":0,' for number in range(50_000))
    page = json.dumps(simple()).replace("{", "{" + many, 1).encode()
    tracemalloc.start()
    try:
        size = sum(map(len, packages.pypi_json(BytesIO(page))))
        assert size > len(many) and tracemalloc.get_traced_memory()[1] < 5 * len(page)
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize("order", [("meta", "files", "name"), ("files", "meta"), ("meta", "files")])
@pytest.mark.parametrize("files", [0, 1, 2])
def test_the_list_of_pypi_keeps_its_form(order, files):
    page = {"meta": {"api-version": "1.1"}, "name": "demo", "files": simple()["files"][:1] * files}
    page = {name: page[name] for name in order}
    sent = json.loads(b"".join(packages.pypi_json(BytesIO(json.dumps(page).encode()))))
    assert list(sent) == list(order) or not files
    assert len(sent.pop("files")) == files
    del page["files"]
    assert sent == page


# What builds cannot do


@EACH
def test_a_redirect_elsewhere_is_refused(cache, site, path, upstream):
    for target in (
        "https://example.com/file",
        upstream.replace("https:", "http:"),
        upstream.replace("https://", "https://user:word@"),
        "https://pypi.org:8443/file",
        "https://pypi.org.example.com/file",
        "//192.0.2.1/file",
        "file:///etc/passwd",
        "https://[",
    ):
        cache.registries.requests.clear()
        page = httpx.Response(302, headers={"Location": target})
        cache.registries.pages[upstream] = page
        answer = cache.ask(site, path)
        assert answer.status == 502
        assert "redirect" in answer.text or target == "https://["
        hosts = {request.url.host for request in cache.registries.requests}
        assert hosts <= packages.HOSTS
        assert cache.registries.requests[-1].url == upstream
    assert cache.kept() == []


@EACH
def test_a_redirect_to_a_registry_is_followed(cache, site, path, upstream):
    pages = cache.registries.pages
    pages[upstream] = httpx.Response(301, headers={"Location": "https://pypi.org/1"})
    pages["https://pypi.org/1"] = httpx.Response(302, headers={"Location": "/2"})
    pages["https://pypi.org/2"] = httpx.Response(307, headers={"Location": "/3"})
    pages["https://pypi.org/3"] = WHEEL
    assert cache.ask(site, path).body == WHEEL
    cache.kept()[0].unlink()
    pages["https://pypi.org/3"] = httpx.Response(307, headers={"Location": "/4"})
    pages["https://pypi.org/4"] = WHEEL
    assert cache.ask(site, path).status == 502


SECRET = "not-a-real-key"


@pytest.mark.parametrize(
    ("site", "path", "method"),
    [
        ("pypi", "/simple/demo/", "GET"),
        ("pypi", wheel(), "GET"),
        ("npm", "/ms", "GET"),
        ("npm", TARBALL, "GET"),
        ("crates", "/index/na/to/natord", "GET"),
        ("crates", CRATE, "GET"),
        ("npm", "/-/npm/v1/security/audits/quick", "POST"),
    ],
)
def test_the_keys_of_a_build_are_not_passed_on(cache, site, path, method):
    cache.ask(
        *(site, path, SECRET, method),
        authorization=f"Bearer {SECRET}",
        cookie=SECRET,
        npm_session=SECRET,
        x_forwarded_for=SECRET,
        user_agent=SECRET,
        if_none_match=SECRET,
        content_type=SECRET,
    )
    assert cache.registries.requests
    for request in cache.registries.requests:
        assert SECRET not in str(request.headers.raw) + str(request.url)
        assert set(request.headers) <= {
            *("host", "user-agent", "accept", "accept-encoding"),
            *("content-type", "content-length"),
        }


def test_cookies_of_a_registry_are_not_sent_back(cache):
    page = httpx.Response(200, content=WHEEL, headers={"Set-Cookie": "a=b"})
    cache.registries.pages[f"{FILES}/{WHEEL_PATH}"] = page
    cache.ask("pypi", wheel())
    cache.ask("pypi", wheel(sha256(OTHER), OTHER_PATH))
    assert "cookie" not in cache.registries.requests[-1].headers


@pytest.mark.parametrize("site", ["pypi", "npm", "crates"])
@pytest.mark.parametrize(
    "path",
    [
        "/simple/../demo/",
        "/simple/%2e%2e/",
        "/simple//demo/",
        "//demo",
        "/..",
        "/%2e%2e",
        "/.%2E/ms",
        "/@types%2f..",
        "/@types%2f..%2f..",
        "/@types/node%2f..",
        "/ms/-/..%2f..%2fx.tgz",
        "/ms/-/../x.tgz",
        "/ms/-/%2e%2e",
        "/ms%3fx",
        "/ms%23x",
        "/ms%0d%0ax",
        "/ms%00",
        "/ms%5cx",
        "/%252e%252e",
        "/ms%",
        "/@example.com",
        "/\u00e9",
        f"/files/{'a' * 64}/../x.whl",
        f"/files/{'a' * 64}/%2e%2e/x.whl",
        f"/files/{'a' * 64}//example.com/x.whl",
        f"/files/{'a' * 64}/a/..%2fx.whl",
        f"/files/{'a' * 64}/x%5c..%5cy.whl",
        f"/files/{'a' * 64}/{'x' * 5000}",
        f"/files/{'a' * 64}",
        f"/files/{'a' * 64}/",
        "/index/../config.json",
        "/index/na/to/%2e%2e",
        "/index//na/to/natord",
        "/index/na/to/natord/",
        "/crates/../1.0.9/download",
        "/crates/natord/../download",
        "/crates/natord/..%2f1.0.9/download",
        "/crates/natord/1.0.9/../download",
        "http://example.com/ms",
        "*",
        "",
        "/",
    ],
)
def test_paths_cannot_leave_the_registry(cache, site, path):
    answer = cache.ask(site, path)
    assert answer.status == 404
    assert answer.text.startswith(OURS)
    assert cache.registries.requests == []


# npm audit


@pytest.mark.parametrize("path", ["advisories/bulk", "audits/quick"])
def test_npm_audit_is_passed_on(cache, path):
    def page(request):
        assert request.method == "POST"
        assert json.loads(gzip.decompress(request.content)) == {"ms": ["2.1.3"]}
        assert request.headers["content-type"] == "application/json"
        assert request.headers["content-encoding"] == "gzip"
        return httpx.Response(200, json={"found": 1})

    path = f"/-/npm/v1/security/{path}"
    cache.registries.pages[f"https://registry.npmjs.org{path}"] = page
    body = gzip.compress(b'{"ms": ["2.1.3"]}')
    answer = cache.ask("npm", path, "application/json", "POST", body, content_encoding="gzip")
    assert (answer.status, json.loads(answer.body), answer.whole) == (200, {"found": 1}, True)
    assert answer.headers["content-type"] == "application/json"


def test_a_question_to_npm_audit_has_a_limit(cache, monkeypatch):
    monkeypatch.setattr(packages, "QUESTION_LIMIT", 100)
    path = "/-/npm/v1/security/audits/quick"
    assert cache.ask("npm", path, method="POST", body=b"x" * 101).status == 413
    assert cache.ask("npm", path, method="POST", body=b"x", content_encoding="br").status == 415
    assert cache.registries.requests == []


@pytest.mark.parametrize("site", ["pypi", "npm", "crates"])
@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "HEAD"])
def test_builds_can_only_ask(cache, site, method):
    for path in ("/ms", "/simple/demo/", CRATE, TARBALL, "/-/npm/v1/login"):
        assert cache.ask(site, path, method=method).status in (404, 405)
    assert cache.registries.requests == []


# Many at once


GREEDY, NORMAL = "192.0.2.1", "192.0.2.2"


async def soon(condition):
    async with asyncio.timeout(PATIENCE):
        while not condition():
            await asyncio.sleep(0.001)


def at_once(run):
    asyncio.run(asyncio.wait_for(run, PATIENCE))


class Held:
    """Pages that come only once they may."""

    def __init__(self, page):
        self._page = page
        self.may_come = asyncio.Event()
        self.asked = 0

    async def __call__(self, request):
        self.asked += 1
        await self.may_come.wait()
        return self._page


class Anything(dict):
    """The same page for all addresses that have none of their own."""

    def __init__(self, page, **pages):
        super().__init__(**pages)
        self._page = page

    def get(self, address, _):
        return super().get(address, self._page)


@pytest.mark.parametrize(
    ("site", "path", "waiting"),
    [
        ("pypi", "/simple/evil{}/", "lists"),
        ("npm", "/evil{}", "lists"),
        ("npm", "/evil{0}/-/evil{0}-1.0.0.tgz", "lists"),
        ("crates", "/index/ev/il/evil{}", "lists"),
        ("npm", "/evil", "lists"),
        ("pypi", "/files/{:064x}/packages/evil.whl", "downloads"),
    ],
)
def test_what_a_build_asked_for_ends_when_it_leaves(cache, site, path, waiting):
    most = {"lists": packages.LISTS, "downloads": packages.DOWNLOADS}[waiting] // packages.SHARE

    async def run():
        held = Held(httpx.Response(500))
        cache.registries.pages = Anything(held, **cache.registries.pages)
        left = asyncio.Event()
        before = asyncio.all_tasks()
        tasks = [
            asyncio.create_task(cache.send(site, path.format(number), left=left))
            for number in range(100, 200)
        ]
        await soon(lambda: held.asked == (1 if path == "/evil" else most))
        left.set()
        answers = await asyncio.gather(*tasks)
        assert {answer.status for answer in answers} == {None}
        assert asyncio.all_tasks() == before
        assert held.asked <= most
        # And the places are free again, also for the same build.
        answer = await cache.send("pypi", "/simple/demo/", PIP)
        assert answer.status == 200

    at_once(run())
    assert cache.left() == []


@pytest.mark.parametrize("site", ["pypi", "npm", "crates"])
def test_a_greedy_build_leaves_room_for_others(cache, site):
    """It waits for all that it may, and another gets its lists and files meanwhile."""

    async def run():
        held = Held(httpx.Response(500))
        cache.registries.pages = Anything(held, **cache.registries.pages)
        paths = [f"/simple/evil{number}/" for number in range(60)]
        paths += [f"/files/{number:064x}/packages/evil.whl" for number in range(60)]
        tasks = [asyncio.create_task(cache.send("pypi", path, client=GREEDY)) for path in paths]
        paths = [f"/evil{number}" for number in range(60)]
        tasks += [asyncio.create_task(cache.send("npm", path, client=GREEDY)) for path in paths]
        most = packages.DOWNLOADS // packages.SHARE + 2 * packages.LISTS // packages.SHARE
        await soon(lambda: held.asked == most)
        path = {"pypi": "/simple/demo/", "npm": "/ms", "crates": "/index/na/to/natord"}[site]
        file = {"pypi": wheel(), "npm": TARBALL, "crates": CRATE}[site]
        assert (await cache.send(site, path, client=NORMAL)).status == 200
        assert (await cache.send(site, file, client=NORMAL)).body == WHEEL
        assert held.asked == most
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    at_once(run())


def test_turns_go_from_client_to_client():
    async def run():
        turns = packages.Turns(3, 2)
        order = []
        ends = {}

        async def take(who, number):
            async with turns.take(who):
                order.append(f"{who}{number}")
                ends[f"{who}{number}"] = end = asyncio.Event()
                await end.wait()

        tasks = {}
        for name in ("a1", "a2", "a3", "a4", "a5", "b1", "b2", "c1"):
            tasks[name] = asyncio.create_task(take(name[0], name[1]))
            await asyncio.sleep(0)
        await soon(lambda: order == ["a1", "a2", "b1"])
        tasks["a3"].cancel()  # while it waits
        ends["a1"].set()
        await soon(lambda: len(order) == 4)
        ends["a2"].set()
        await soon(lambda: len(order) == 5)
        ends["b1"].set()
        await soon(lambda: len(order) == 6)
        assert order[:3] + sorted(order[3:]) == ["a1", "a2", "b1", "a4", "b2", "c1"]
        # One that gets its place and is cancelled in the same moment gives it back.
        ends[order[3]].set()
        await soon(lambda: len(order) == 7)
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
        async with turns.take("a"), turns.take("a"), turns.take(None):
            pass
        assert turns._free == 3 and not turns._waiting and not turns._taken

    at_once(run())


def test_a_turn_that_comes_as_its_client_leaves_is_given_on():
    async def run():
        turns = packages.Turns(1, 1)

        async def take(who):
            async with turns.take(who):
                pass

        async with turns.take("a"):
            leaving = asyncio.create_task(take("b"))
            await asyncio.sleep(0)
        assert turns._taken["b"] == 1  # it has the place and does not know it yet
        leaving.cancel()
        with pytest.raises(asyncio.CancelledError):
            await leaving
        await take("c")
        assert turns._free == 1

    at_once(run())


def test_what_is_urgent_comes_first_for_its_own_client_only():
    async def run():
        turns = packages.Turns(1, 1)
        order = []

        async def take(who, name, **options):
            async with turns.take(who, **options):
                order.append(name)

        async with turns.take("a"):
            tasks = [asyncio.create_task(take("a", "a1")), asyncio.create_task(take("b", "b1"))]
            await asyncio.sleep(0)
            tasks.append(asyncio.create_task(take("a", "a2", first=True)))
            tasks.append(asyncio.create_task(take("b", "b2")))
            await asyncio.sleep(0)
        await asyncio.gather(*tasks)
        assert order == ["a2", "b1", "a1", "b2"]

    at_once(run())


def test_what_is_urgent_keeps_its_order():
    """An older one may be what others wait for, and newer ones could pass it for ever."""

    async def run():
        turns = packages.Turns(1, 1)
        order = []

        async def take(name, first):
            async with turns.take("a", first=first):
                order.append(name)

        async with turns.take("a"):
            tasks = []
            for name in ("normal1", "urgent1", "normal2", "urgent2", "urgent3"):
                tasks.append(asyncio.create_task(take(name, name.startswith("urgent"))))
                await asyncio.sleep(0)
            tasks.pop(3).cancel()
            await asyncio.sleep(0)
        await asyncio.gather(*tasks)
        assert order == ["urgent1", "urgent3", "normal1", "normal2"]

    at_once(run())


class Reading:
    """Notes which large lists are read, and lets each end only when it may."""

    def __init__(self, monkeypatch):
        self.begun = []
        self._may_end = threading.Semaphore(0)
        monkeypatch.setattr(packages, "SMALL_LIST", 2000, raising=False)
        pypi_json, npm_digest = packages.pypi_json, packages.npm_digest

        def convert(file):  # which begins only once its first part is taken, as the real one
            self._note(file)
            yield from pypi_json(file)

        def look_up(file, path):
            self._note(file)
            return npm_digest(file, path)

        monkeypatch.setattr(packages, "pypi_json", convert)
        monkeypatch.setattr(packages, "npm_digest", look_up)

    def _note(self, file):
        start = file.tell()
        body = file.read()
        file.seek(start)
        if len(body) > 2000:
            self.begun.append(re.search(rb'"name": ?"([^"]+)', body)[1].decode())
            self._may_end.acquire(timeout=PATIENCE)

    def let_end(self, number=1):
        self._may_end.release(number)


def large(page, name):
    return page | {"name": name, "filler": "x" * 3000}


def test_small_lists_pass_large_ones(cache, monkeypatch):
    """One build with huge lists could else keep the others waiting for longer than pip does."""
    reading = Reading(monkeypatch)
    pages = cache.registries.pages
    pages["https://registry.npmjs.org/big"] = large(manifest(), "big")
    for number in range(3):
        pages[f"https://pypi.org/simple/huge{number}/"] = large(simple(), f"huge{number}")

    async def run():
        paths = [("npm", "/big/-/big-1.0.0.tgz")] * 3
        paths += [("pypi", f"/simple/huge{number}/") for number in range(3)]
        tasks = [
            asyncio.create_task(cache.send(*path, accept=PIP, client=GREEDY)) for path in paths
        ]
        try:
            await soon(lambda: reading.begun)
            for client in (NORMAL, GREEDY):
                for path in (("pypi", "/simple/demo/"), ("npm", TARBALL), ("crates", CRATE)):
                    answer = await cache.send(*path, accept=PIP, client=client)
                    assert answer.status == 200
                cache.make_lists_old()
            assert len(reading.begun) == 1  # also of the large ones only one is in the memory
        finally:
            reading.let_end(100)
            await asyncio.gather(*tasks)

    at_once(run())


def test_a_build_has_one_turn_for_all_large_lists(cache, monkeypatch):
    """Whether it looks something up in them or has them fetched."""
    reading = Reading(monkeypatch)
    pages = cache.registries.pages
    pages["https://registry.npmjs.org/big"] = large(manifest(), "big")
    names = ("huge1", "huge2", "normal")
    for name in names:
        pages[f"https://pypi.org/simple/{name}/"] = large(simple(), name)

    async def run():
        keeper = cache.sites["pypi"]._keeper
        send = cache.send
        assert (await send("npm", "/big", accept=NPM)).status == 200
        tasks = []

        async def start(turns, number, *args, **options):
            tasks.append(asyncio.create_task(send(*args, **options)))
            await soon(lambda: sum(map(len, turns._waiting.values())) == number)

        try:
            tarball = ("npm", "/big/-/big-1.0.0.tgz")
            tasks.append(asyncio.create_task(send(*tarball, client=GREEDY)))
            await soon(lambda: reading.begun == ["big"])
            await start(keeper._reading, 1, *tarball, client=GREEDY)
            for number, name in enumerate(names, 2):
                client = NORMAL if name == "normal" else GREEDY
                path = f"/simple/{name}/"
                await start(keeper._reading, number, "pypi", path, accept=PIP, client=client)
            reading.let_end()
            await soon(lambda: len(reading.begun) == 2)
            reading.let_end()
            await soon(lambda: len(reading.begun) == 3)
            assert "normal" in reading.begun[1:3]
        finally:
            reading.let_end(100)
            await asyncio.gather(*tasks)

    at_once(run())


def test_a_list_that_others_want_is_not_passed_by_newer_ones(cache, monkeypatch):
    """The greedy build asked for it first, so the other waits until that has fetched it."""
    reading = Reading(monkeypatch)
    for name in ("huge1", "wanted", "huge2", "huge3"):
        cache.registries.pages[f"https://pypi.org/simple/{name}/"] = large(simple(), name)

    async def run():
        keeper = cache.sites["pypi"]._keeper

        def ask(name, client):
            sent = cache.send("pypi", f"/simple/{name}/", accept=PIP, client=client)
            return asyncio.create_task(sent)

        tasks = [ask("huge1", GREEDY)]
        try:
            await soon(lambda: reading.begun == ["huge1"])
            for number, name in enumerate(("wanted", "huge2", "huge3"), 1):
                tasks.append(ask(name, GREEDY))
                await soon(
                    lambda number=number: sum(map(len, keeper._reading._waiting.values())) == number
                )
            other = ask("wanted", NORMAL)
            tasks.append(other)
            reading.let_end()
            await soon(lambda: len(reading.begun) == 2)
            assert reading.begun[1] == "wanted"
            reading.let_end()
            assert (await other).status == 200
            assert len(reading.begun) <= 3
        finally:
            reading.let_end(100)
            await asyncio.gather(*tasks)

    at_once(run())


def test_a_list_that_grows_while_it_waits_is_read_as_a_large_one(cache, monkeypatch):
    reading = Reading(monkeypatch)
    listing = packages.Listing("npm", "ms", "https://registry.npmjs.org/ms", SHORT, SHORT)
    keeper = cache.sites["npm"]._keeper

    def keep(page):
        body = json.dumps(page).encode()
        cache.store.keep_list("npm", "ms", [body], SHORT, None)

    async def run():
        keep(manifest(integrity=integrity(WHEEL)))
        async with AsyncExitStack() as held:
            for number in range(packages.SMALL_LISTS):
                await held.enter_async_context(keeper._reading_small.take(number))
            answer = packages.Answer("192.0.2.1", None, None)
            looking = keeper.digest(listing, packages.npm_digest, "ms/-/ms-2.1.3.tgz", answer)
            task = asyncio.create_task(looking)
            await soon(lambda: keeper._reading_small._waiting)
            keep(large(manifest(integrity=integrity(WHEEL)), "ms"))
        await soon(lambda: reading.begun)
        assert keeper._reading._free == 0
        assert keeper._reading_small._free == packages.SMALL_LISTS
        reading.let_end()
        assert await task == hashlib.sha512(WHEEL).hexdigest()

    at_once(run())


def test_a_build_that_leaves_as_its_file_is_made_leaves_nothing(cache, monkeypatch):
    made, may_go_on = threading.Event(), threading.Event()
    mkstemp = tempfile.mkstemp

    def make(**options):
        result = mkstemp(**options)
        if not made.is_set():  # the first is the file, as PyPI needs no list for it
            made.set()
            may_go_on.wait(PATIENCE)
        return result

    monkeypatch.setattr(tempfile, "mkstemp", make)

    async def run():
        left = asyncio.Event()
        task = asyncio.create_task(cache.send("pypi", wheel(), left=left))
        await soon(made.is_set)
        left.set()
        for _ in range(10):
            await asyncio.sleep(0)
        may_go_on.set()
        await task

    at_once(run())
    assert cache.left() == cache.kept() == []


def test_room_is_made_for_all_of_a_file(tmp_path):
    """Its length is known before it comes."""
    cache = Cache(tmp_path / "packages", 10_000)
    full = cache.store.path("sha256", sha256(OTHER))
    full.parent.mkdir(parents=True)
    full.write_bytes(b"x" * 7000)
    cache.store.trim()
    cache.registries.pages = {f"{FILES}/{WHEEL_PATH}": WHEEL}
    for stored in (False, True):
        assert cache.ask("pypi", wheel()).body == WHEEL
        assert (cache.store.find("sha256", sha256(WHEEL)) is not None) is stored
        assert cache.store.needs_trim(10**9) is not stored
        cache.store.trim()


def test_a_call_that_runs_is_waited_for():
    """What it uses would else be given to others while it still runs."""
    begun, may_end = threading.Event(), threading.Event()

    def call():
        begun.set()
        may_end.wait(PATIENCE)

    async def run():
        task = asyncio.create_task(packages.in_thread(call))
        await soon(begun.is_set)
        task.cancel()
        for _ in range(10):
            await asyncio.sleep(0)
        assert not task.done()
        may_end.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    at_once(run())


@LISTS
def test_a_failure_of_a_registry_is_remembered(cache, site, path, upstream):
    """Or those who want the same old list would wait for it one after the other."""
    first = cache.ask(site, path)
    cache.make_lists_old()

    async def run():
        held = Held(httpx.ConnectError("no route"))
        cache.registries.pages[upstream] = held
        tasks = [asyncio.create_task(cache.send(site, path, client=n)) for n in range(20)]
        await soon(lambda: held.asked == 1)
        held.may_come.set()
        for answer in await asyncio.gather(*tasks):
            assert (answer.status, answer.body) == (200, first.body)
        assert held.asked == 1
        cache.now += packages.DOWN - 1
        assert (await cache.send(site, path)).body == first.body
        assert held.asked == 1
        cache.now += 1
        assert (await cache.send(site, path)).body == first.body
        assert held.asked == 2

    at_once(run())


def test_only_lists_that_are_stored_are_not_asked_for(cache):
    """And the failure of one registry says nothing about another."""
    for path in ("/simple/demo/", "/simple/other/"):
        cache.registries.pages[f"https://pypi.org{path}"] = httpx.Response(500)
        assert cache.ask("pypi", path, PIP).status == 502
    cache.registries.pages["https://pypi.org/simple/demo/"] = simple()
    assert cache.ask("pypi", "/simple/demo/", PIP).status == 200
    cache.ask("npm", "/ms")
    cache.registries.pages["https://pypi.org/simple/other/"] = httpx.Response(500)
    cache.ask("pypi", "/simple/other/", PIP)
    cache.make_lists_old()
    requests = len(cache.registries.requests)
    cache.ask("npm", "/ms")
    assert len(cache.registries.requests) == requests + 1


@LISTS
def test_an_old_list_does_not_wait_long(cache, monkeypatch, site, path, upstream):
    """Neither for the registry nor for a place. A renewal that runs already goes on."""
    first = cache.ask(site, path)
    cache.make_lists_old()
    page = cache.registries.pages[upstream]
    newer = page + index(("2.0.0", OTHER)) if isinstance(page, bytes) else page | {"files": []}
    monkeypatch.setattr(packages, "OLD_PATIENCE", 0.01)

    async def run():
        held = Held(newer)
        cache.registries.pages[upstream] = held
        for _ in range(10):
            assert (await cache.send(site, path)).body == first.body
        assert held.asked == 1
        held.may_come.set()
        before = {asyncio.current_task()}
        await soon(lambda: asyncio.all_tasks() == before)
        assert (await cache.send(site, path)).body != first.body
        assert held.asked == 1

    at_once(run())


def test_a_list_reaches_a_build_although_the_disk_is_full(cache, monkeypatch):
    monkeypatch.setattr(cache.store, "reserve", lambda *_: False)
    for _ in range(2):
        answer = cache.ask("pypi", "/simple/demo/", PIP)
        assert json.loads(answer.body) == simple(url=wheel())
        assert answer.headers["content-length"] == str(len(answer.body))
        assert "demo-1.0-py3-none-any.whl</a>" in cache.ask("pypi", "/simple/demo/").text
        for site, path in (("pypi", wheel()), ("npm", TARBALL), ("crates", CRATE)):
            assert cache.ask(site, path).body == WHEEL
    assert cache.kept() == cache.left() == []
    monkeypatch.setattr(packages, "MEMORY", 300)
    full = packages.create_sites(
        cache.store, httpx.AsyncClient(transport=httpx.MockTransport(cache.registries))
    )
    monkeypatch.setattr(cache, "sites", full)
    answer = cache.ask("pypi", "/simple/demo/", PIP)
    assert answer.status == 503 and answer.text.startswith(OURS)


def test_lists_in_the_memory_count_until_they_are_closed():
    memory = packages.Memory(100, 60)
    first = packages.InMemory(memory, "a")
    first.write(b"x" * 50)
    second = packages.InMemory(memory, "b")
    for who, size in ((first, 11), (second, 51)):
        with pytest.raises(packages.Refusal):
            who.write(b"x" * size)
    second.write(b"x" * 50)
    first.close()
    first.close()
    del second, who
    packages.InMemory(memory, "c").write(b"x" * 60)
    assert memory._taken.total() == 0


# The program


@pytest.mark.parametrize("site", ["pypi", "npm", "crates"])
def test_every_site_says_that_it_runs(cache, site):
    assert cache.ask(site, "/health").status == 200


def test_an_error_of_our_own_is_not_shown(cache, caplog, monkeypatch):
    monkeypatch.setattr(cache.store, "find", lambda *_: 1 / 0)
    answer = cache.ask("pypi", wheel())
    assert answer.status == 500
    assert answer.text.startswith(OURS) and "division" not in answer.text
    assert "ZeroDivisionError" in caplog.text


@contextmanager
def running(cache):
    """The program on ports of its own, over real HTTP. Gives it and the port of each site."""
    sockets = {site: listen("127.0.0.1", 0) for site in packages.PORTS}
    ports = {site: sock.getsockname()[1] for site, sock in sockets.items()}
    client = httpx.AsyncClient(transport=httpx.MockTransport(cache.registries))
    server = packages.Server(cache.store, client, ports)
    thread = threading.Thread(target=server.run, args=(list(sockets.values()),))
    thread.start()
    try:
        until(lambda: server.started or not thread.is_alive())
        yield server, ports
    finally:
        server.should_exit = True
        thread.join(PATIENCE)
        assert not thread.is_alive()
        assert client.is_closed


def get(port, path):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=PATIENCE)
    with closing(connection):
        connection.request("GET", path, headers={"Accept": NPM})
        response = connection.getresponse()
        return response.status, response.read()


def test_one_program_has_all_ports(cache):
    cache.registries.pages[f"{FILES}/{OTHER_PATH}"] = OTHER * 100
    with running(cache) as (_, ports):
        for port in ports.values():
            assert get(port, "/health")[0] == 200
        assert get(ports["npm"], "/ms")[0] == 200
        assert get(ports["pypi"], "/ms")[0] == 404
        assert get(ports["crates"], "/index/na/to/natord")[0] == 200
        for _ in range(2):
            assert get(ports["pypi"], wheel()) == (200, WHEEL)
        with pytest.raises((http.client.HTTPException, OSError)):  # it has another checksum
            get(ports["pypi"], wheel(sha256(b"x"), OTHER_PATH))
        assert len(cache.kept()) == 1


def test_one_build_cannot_take_all_connections(cache, monkeypatch):
    monkeypatch.setattr(packages, "CONNECTIONS_EACH", 2)
    with running(cache) as (server, ports):
        address = ("127.0.0.1", ports["npm"])
        with socket.create_connection(address), socket.create_connection(address):
            until(lambda: len(server.server_state.connections) == 2)
            with pytest.raises((http.client.HTTPException, OSError)):
                get(ports["pypi"], "/health")
        until(lambda: not server.server_state.connections)
        assert get(ports["pypi"], "/health")[0] == 200


def is_stuck(connection):
    """Whether nothing more can be sent. While the system still takes some, it also pauses."""
    paused = connection._unread
    for _ in range(20):
        turned = threading.Event()
        connection.loop.call_soon_threadsafe(turned.set)
        assert turned.wait(PATIENCE)
        time.sleep(0.01)
        if paused is None or connection._unread is not paused:
            return False
    return True


@pytest.mark.parametrize("breaks_off", [False, True])
def test_a_build_that_reads_nothing_is_cut_off(cache, monkeypatch, breaks_off):
    """Closing its connection would wait for ever until it has read what was sent."""
    lost = []
    monkeypatch.setattr(packages, "SEND_PATIENCE", 10**6 if breaks_off else 0.05)
    connection_lost = packages.Connection.connection_lost

    def note(connection, error):
        lost.append(1)
        connection_lost(connection, error)

    monkeypatch.setattr(packages.Connection, "connection_lost", note)
    data = b"x" * 50_000_000
    path = cache.store.path("sha256", sha256(data))
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    with running(cache) as (server, ports), socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        sock.connect(("127.0.0.1", ports["pypi"]))
        sock.sendall(f"GET {wheel(sha256(data))} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        if breaks_off:
            until(lambda: server.server_state.connections)
            [connection] = server.server_state.connections
            until(lambda: is_stuck(connection))
            for call in (connection.transport.close, connection._check_idle):
                connection.loop.call_soon_threadsafe(call)
            looked = threading.Event()
            connection.loop.call_soon_threadsafe(looked.set)
            assert looked.wait(PATIENCE) and not lost  # what was sent may still be read
            connection.loop.call_soon_threadsafe(connection._check_idle)
        until(lambda: lost)
        until(lambda: not server.server_state.connections and not server.server_state.tasks)


def test_it_stops_in_the_middle_of_a_download(cache, monkeypatch):
    """Without handing the signal on, which would end the process before it is done."""

    async def parts():
        for _ in range(3):
            yield b"x" * 1000
        await asyncio.Event().wait()

    cache.registries.pages[f"{FILES}/{WHEEL_PATH}"] = lambda _: httpx.Response(200, content=parts())
    with running(cache) as (server, ports):
        server.config.timeout_graceful_shutdown = 0.01
        with socket.create_connection(("127.0.0.1", ports["pypi"]), PATIENCE) as sock:
            sock.sendall(f"GET {wheel()} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
            assert sock.recv(100).startswith(b"HTTP/1.1 200")
            server.handle_exit(signal.SIGTERM, None)
            until(lambda: not server.started or server.server_state.tasks == set())
    assert server._captured_signals == []
    assert cache.kept() == cache.left() == []


def test_the_store_is_trimmed_at_the_start_and_when_much_came(cache, monkeypatch):
    trimmed = []

    def trim():
        trimmed.append(cache.store.received)
        cache.store.received = 0

    async def run():
        tidying = asyncio.create_task(packages.tidy(cache.store, look=0.001))
        while len(trimmed) < 1:
            await asyncio.sleep(0.001)
        cache.store.received = packages.TRIM_AFTER
        while len(trimmed) < 2:
            await asyncio.sleep(0.001)
        tidying.cancel()

    monkeypatch.setattr(cache.store, "trim", trim)
    monkeypatch.setattr(packages, "TRIM_EVERY", 10**9)
    asyncio.run(asyncio.wait_for(run(), PATIENCE))
    assert trimmed == [0, packages.TRIM_AFTER]


@pytest.mark.parametrize("limit", [None, "", "50g", "0", "-1", "1" * 30])
def test_it_does_not_start_without_a_limit(monkeypatch, caplog, tmp_path, limit):
    monkeypatch.setattr(packages, "FOLDER", tmp_path)
    monkeypatch.setattr(logging, "basicConfig", lambda **_: None)
    monkeypatch.delenv("LOCALMASON_PACKAGES_LIMIT", raising=False)
    if limit is not None:
        monkeypatch.setenv("LOCALMASON_PACKAGES_LIMIT", limit)
    assert packages.main() == 1
    assert re.search("cannot start: LOCALMASON_PACKAGES_LIMIT", caplog.text)

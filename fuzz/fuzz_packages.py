"""The lists of PyPI, npm and crates.io, much of which is written by who publishes a package.

The package proxy goes through them with its own reader of JSON, which decodes only what it needs.
json.loads says what that should be. It is also given text that is not JSON, of which it may make
anything, as long as it ends, with a result or with ValueError or Refusal.
"""

import json
from base64 import b64encode
from collections.abc import Callable
from html.parser import HTMLParser
from io import BytesIO

import common

from localmason.server import packages

_ERRORS = (ValueError, packages.Refusal)
_NOT_JSON = object()
_DIGEST = "a" * 64
_INTEGRITY = "sha512-" + b64encode(b"a" * 64).decode()
_URL = f"{packages.PYPI_FILES}/packages/demo-1.0.tar.gz"
_TARBALL = f"{packages.NPM}/demo/-/demo-1.0.0.tgz"

SEEDS = [
    text.encode()
    for text in (
        json.dumps(
            {
                "meta": {"api-version": "1.1"},
                "name": "demo",
                "files": [
                    {
                        "filename": "demo-1.0.tar.gz",
                        "url": _URL,
                        "hashes": {"sha256": _DIGEST},
                        "requires-python": ">=3.8",
                        "yanked": "broken <b>",
                        "core-metadata": {"sha256": _DIGEST},
                    },
                    {"filename": "é", "url": _URL, "hashes": {"sha256": _DIGEST}, "yanked": True},
                    {"filename": "no-checksum", "url": _URL, "hashes": {}},
                    {"url": "https://elsewhere.example/x", "hashes": None},
                    # Half a character, which no address can be spelled with.
                    {"filename": "x", "url": _URL + "\ud800", "hashes": {"sha256": _DIGEST}},
                    [1, "]}", {"{": []}],
                ],
                "versions": ["1.0"],
            }
        ),
        json.dumps(
            {
                "name": "demo",
                "versions": {
                    "0.9.0": {"dist": None},
                    "0.9.1": {"dist": {"tarball": _TARBALL + "\ud800"}},
                    "1.0.0": {"dist": {"tarball": _TARBALL, "integrity": _INTEGRITY}},
                },
            }
        ),
        json.dumps({"name": "demo", "vers": "0.9.0", "cksum": _DIGEST})
        + "\n"
        + json.dumps({"name": "demo", "vers": "1.0.0", "deps": [{}], "cksum": _DIGEST})
        + "\n",
        # The name of the file is in the version, but spelled another way in its URL.
        json.dumps(
            {
                "versions": {
                    "1.0.0": {
                        "x": "demo-1.0.0.tgz",
                        "dist": {
                            "tarball": _TARBALL.replace("demo-1", "demo%2d1"),
                            "integrity": _INTEGRITY,
                        },
                    }
                }
            }
        ),
        '{"fil\\u0065s": [{"url": "a\\"b"}], "versions": {"1": {"dist": []}}}',
        '[{"dist": {"tarball": "' + _TARBALL + '", "integrity": "' + _INTEGRITY + '"}}]',
        '{"files": {"a": 1}, "versions": []}',
        '{"files": [[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[1',
    )
]


# What json.loads says


class _Object(dict):
    repeated = False  # whether a name is in it twice, of which the readers may see both


def _object(pairs: list[tuple[str, object]]) -> _Object:
    found = _Object(pairs)
    found.repeated = len(found) < len(pairs)
    return found


def _no_constant(name: str) -> None:
    raise ValueError(f"{name} is not JSON")


def _load(data: bytes) -> object:
    try:
        return json.loads(data.decode(), object_pairs_hook=_object, parse_constant=_no_constant)
    except (ValueError, RecursionError):  # also a number of more digits than Python takes
        return _NOT_JSON


def _entries(page: object, member: str) -> list | None:
    """The values in the object or list of that name, or None if there is no such thing."""
    if not isinstance(page, dict) or not isinstance(page.get(member), dict | list):
        return None
    found = page[member]
    return list(found.values()) if isinstance(found, dict) else found


def _repeats(page: object, member: str) -> bool:
    return any(getattr(value, "repeated", False) for value in (page, dict(page).get(member)))


def _member(value: object, name: str) -> object:
    return value.get(name) if isinstance(value, dict) else None


def _address(url: str, start: str) -> str | None:
    """The path of a URL below another, spelled as the proxy spells it."""
    try:
        return packages.encoded(packages.segments(url.removeprefix(start).encode()))
    except (packages.Refusal, UnicodeEncodeError):
        return None


def _checked(entry: object) -> dict | None:
    """A file of PyPI's list with its address here, if it can be checked."""
    digest, url = _member(_member(entry, "hashes"), "sha256"), _member(entry, "url")
    if not (isinstance(digest, str) and packages.SHA256.fullmatch(digest)):
        return None
    if not (isinstance(url, str) and url.startswith(f"{packages.PYPI_FILES}/")):
        return None
    path = _address(url, packages.PYPI_FILES)
    if path is None or not isinstance(entry.get("filename"), str):
        return None
    return entry | {"url": f"/files/{digest}/{path}"}


def _link(file: dict) -> tuple[dict[str, str], str]:
    """The attributes and text of the link to a file, as a browser or pip reads them."""
    attributes = {"href": f"{file['url']}#sha256={file['hashes']['sha256']}"}
    if isinstance(python := file.get("requires-python"), str):
        attributes["data-requires-python"] = python
    yanked = file.get("yanked")
    if yanked is True:
        attributes["data-yanked"] = ""
    elif yanked and isinstance(yanked, str):
        attributes["data-yanked"] = yanked
    metadata = file.get("core-metadata", file.get("dist-info-metadata"))
    digest = _member(metadata, "sha256")
    digest = digest if isinstance(digest, str) else None
    if digest or metadata is True:
        for name in ("data-core-metadata", "data-dist-info-metadata"):
            attributes[name] = f"sha256={digest}" if digest else "true"
    readable = {name: _encodable(value) for name, value in attributes.items()}
    return readable, _encodable(file["filename"])


def _encodable(text: str) -> str:
    return text.encode("utf-8", "replace").decode()


class _Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.found: list[tuple[dict[str, str], str]] = []
        self._inside = False

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.found.append((dict(attrs), ""))
            self._inside = True

    def handle_endtag(self, tag):
        self._inside = self._inside and tag != "a"

    def handle_data(self, data):
        if self._inside:
            attributes, text = self.found[-1]
            self.found[-1] = (attributes, text + data)


# The readers


def _outcome(read: Callable[[], object]) -> tuple[object, Exception | None]:
    """What a reader gives, or the documented error that it ends with."""
    try:
        return read(), None
    except _ERRORS as error:
        return None, error


def _pypi(data: bytes, page: object) -> None:
    converted, error = _outcome(lambda: b"".join(packages.pypi_json(BytesIO(data))))
    html, html_error = _outcome(lambda: b"".join(packages.pypi_html(BytesIO(data))))
    if page is _NOT_JSON:
        return
    entries = _entries(page, "files")
    if entries is None:
        assert error and html_error, "a list without files was taken"
        return
    assert not error and not html_error, error or html_error
    if _repeats(page, "files"):
        return
    files = [file for entry in entries if (file := _checked(entry))]
    assert json.loads(converted) == page | {"files": files}
    links = _Links()
    links.feed(html.decode())
    links.close()
    # A browser reads a carriage return as a new line, and a NUL not as what it is.
    if not any(sign in html for sign in (b"\r", b"\0")):
        assert links.found == [_link(file) for file in files]


def _npm(data: bytes, page: object) -> None:
    entries = None if page is _NOT_JSON else _entries(page, "versions")
    # Asked for is the file of the first version that has one.
    path = "demo/-/demo-1.0.0.tgz"
    matching = []  # (path, the tarball's URL, the checksum) of all versions that have one
    for entry in entries or []:
        dist = _member(entry, "dist")
        url = _member(dist, "tarball")
        address = packages.NPM_TARBALL.fullmatch(url) if isinstance(url, str) else None
        if address is None or (found := _address(address[1], "")) is None:
            continue
        if not matching:
            path = found
        if found != path:
            continue
        integrity = _member(dist, "integrity")
        sha = packages.SHA512.search(integrity) if isinstance(integrity, str) else None
        digest = packages.b64decode(sha[1]).hex() if sha else None
        matching.append((url, digest))

    result, error = _outcome(lambda: packages.npm_digest(BytesIO(data), path))
    if page is _NOT_JSON:
        return
    if entries is None:
        assert error, "a list without versions was taken"
        return
    assert not error, error
    if _repeats(page, "versions"):
        return
    # It looks for the file's name in the text of a version first. A URL may spell it another
    # way, and then the name may or may not be elsewhere in that version.
    name = path.rpartition("/")[2]
    if b"\\" in data or (matching and name not in matching[0][0]):
        assert result in {None, *(digest for _, digest in matching)}
    else:
        expected = matching[0][1] if matching else None
        assert result == expected, (path, result, expected)


def _crate(data: bytes) -> None:
    lines = [_load(line) for line in data.split(b"\n") if line.strip(b" \t\r")]
    # Asked for is the first version in it that an address can name.
    versions = (_member(line, "vers") for line in lines)
    usable = (v for v in versions if isinstance(v, str) and v and _address(f"/{v}", "") == v)
    version = next(usable, "1.0.0")

    result, error = _outcome(lambda: packages.crate_digest(BytesIO(data), version))
    if any(line is _NOT_JSON for line in lines):
        return
    assert not error, error
    found = [_member(line, "cksum") for line in lines if _member(line, "vers") == version]
    digests = [d if isinstance(d, str) and packages.SHA256.fullmatch(d) else None for d in found]
    # It looks for the version in the text of a line first, where it may be spelled another way.
    if b"\\" in data:
        assert result in {None, *digests}
    else:
        assert result == (digests[0] if digests else None), (version, result, digests)


def one_input(data: bytes) -> None:
    page = _load(data)
    _pypi(data, page)
    _npm(data, page)
    _crate(data)


if __name__ == "__main__":
    common.run(one_input, SEEDS)

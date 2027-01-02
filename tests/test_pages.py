"""The web page: which files are served, to whom and with which headers."""

# ruff: noqa: F811 - the fixtures are imported
import logging
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest
from test_app import bearer, server, web  # noqa: F401 - fixtures
from test_engine import until

from localmason.server.pages import FILES, FOLDER

POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
SERVED = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/page/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/page/storage.js": ("storage.js", "text/javascript; charset=utf-8"),
    "/page/style.css": ("style.css", "text/css; charset=utf-8"),
    "/page/icon.svg": ("icon.svg", "image/svg+xml"),
}


def text(name):
    return (FOLDER / name).read_text("utf-8")


def test_the_page_is_served_without_a_key(web):
    assert SERVED.items() <= FILES.items()
    for path, (name, kind) in FILES.items():
        status, body, headers = web.raw("GET", path)
        assert (status, body) == (200, (FOLDER / name).read_bytes()), path
        assert headers.get_all("Content-Type") == [kind], path
        assert headers.get_all("Content-Security-Policy") == [POLICY], path
        assert headers.get_all("X-Content-Type-Options") == ["nosniff"], path
        assert headers.get_all("Referrer-Policy") == ["no-referrer"], path
        assert headers.get_all("Cache-Control") == ["no-store"], path


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/page/"),
        ("GET", "/page/../app.py"),
        ("GET", "/page/%2e%2e/app.py"),
        ("GET", "/page/app.js/"),
        ("GET", "/page/%61pp.js"),
        ("GET", "/favicon.ico"),
        ("HEAD", "/"),
        ("POST", "/"),
    ],
)
def test_nothing_else_is_served(web, method, path):
    assert web.raw(method, path)[0] == 401


def test_the_requests_for_the_page_are_not_logged(server, web, caplog):
    caplog.set_level(logging.DEBUG, "localmason.server.http")

    def level_of(method, path, headers=None):
        caplog.clear()
        web.raw(method, path, headers)
        # The line is written after the answer is sent.
        until(lambda: any(path in record.getMessage() for record in caplog.records))
        [level] = [r.levelno for r in caplog.records if path in r.getMessage()]
        return level

    for path in FILES:
        assert level_of("GET", path) == logging.DEBUG, path
    assert level_of("GET", "/favicon.ico") == logging.INFO
    assert level_of("POST", "/", bearer(server.key)) == logging.INFO


def test_every_file_of_the_folder_is_served():
    assert sorted(path.name for path in FOLDER.iterdir()) == sorted(n for n, _ in FILES.values())


class Page(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.tags = []  # of (name, attributes, text directly in it)
        self.feed(source)
        self.close()

    def handle_starttag(self, tag, attributes):
        self.tags.append((tag, dict(attributes), []))

    def handle_data(self, data):
        if self.tags and data.strip():
            self.tags[-1][2].append(data)


# What could run text as code, make elements or styles from it, or load something from elsewhere.
FORBIDDEN = {
    ".js": [
        *(r"innerHTML", r"outerHTML", r"insertAdjacentHTML", r"setHTMLUnsafe", r"srcdoc"),
        *(r"createContextualFragment", r"DOMParser", r"document\s*\.\s*write"),
        *(r"\beval\s*\(", r"\bFunction\s*\(", r"\bset(Timeout|Interval)\s*\(\s*[\"'`]"),
        *(r"setAttribute\(\s*[\"'`](style|on)", r"javascript:", r"https?://", r"[\"'`]//"),
    ],
    ".css": [r"@import", r"https?://", r"url\(\s*[\"']?\s*//"],
    ".html": [r"javascript:", r"https?://", r"srcdoc", r"(src|href)\s*=\s*[\"']?\s*//"],
}
FORBIDDEN[".svg"] = FORBIDDEN[".html"] + FORBIDDEN[".css"]


def dangers(name, source):
    """What a file has that the page must not have."""
    kind = Path(name).suffix
    if kind == ".svg":  # the namespace is only a name
        source = source.replace('xmlns="http://www.w3.org/2000/svg"', "")
    found = [pattern for pattern in FORBIDDEN[kind] if re.search(pattern, source, re.IGNORECASE)]
    if kind in (".html", ".svg"):
        for tag, attributes, content in Page(source).tags:
            if tag == "style" or (tag == "script" and (content or not attributes.get("src"))):
                found.append(tag)
            found += [name for name in attributes if name == "style" or name.startswith("on")]
    return found


def test_the_page_has_nothing_inline_and_nothing_dangerous():
    for name, _ in FILES.values():
        assert dangers(name, text(name)) == [], name


@pytest.mark.parametrize(
    ("name", "source"),
    [
        ("a.js", "box.innerHTML = text"),
        ("a.js", "eval (text)"),
        ("a.js", "new Function(text)"),
        ("a.js", "setTimeout( 'go()', 1)"),
        ("a.js", 'box.setAttribute("style", text)'),
        ("a.js", 'box.setAttribute("onclick", text)'),
        ("a.js", "range.createContextualFragment(text)"),
        ("a.js", "new DOMParser()"),
        ("a.js", "box.setHTMLUnsafe(text)"),
        ("a.js", "frame.srcdoc = text"),
        ("a.js", 'link.href = "javascript:go()"'),
        ("a.js", 'import "//elsewhere/a.js"'),
        ("a.css", '@import "a.css";'),
        ("a.css", "a { background: url( '//elsewhere/a.png') }"),
        ("a.html", '<script src="//elsewhere/a.js"></script>'),
        ("a.html", "<script>go()</script>"),
        ("a.html", '<p onclick="go()">'),
        ("a.svg", '<svg onload="go()"/>'),
        ("a.svg", '<svg><rect style="fill: red"/></svg>'),
        ("a.svg", "<svg><style>a {}</style></svg>"),
        ("a.svg", "<svg><script>go()</script></svg>"),
    ],
)
def test_what_the_page_must_not_have_is_found(name, source):
    assert dangers(name, source)

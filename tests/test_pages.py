"""The web page: which files are served, to whom and with which headers."""

# ruff: noqa: F811 - the fixtures are imported
import logging
from html.parser import HTMLParser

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


def test_the_page_has_nothing_inline():
    page = Page(text("index.html"))
    for tag, attributes, content in page.tags:
        assert tag != "style"
        assert not [name for name in attributes if name == "style" or name.startswith("on")], tag
        if tag == "script":
            assert attributes.get("src") and not content
    for name, _ in FILES.values():
        source = text(name)
        if name.endswith(".js"):
            for word in (
                *("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("),
                *("http://", "https://"),
            ):
                assert word not in source, (name, word)
        else:  # nothing is loaded from elsewhere; the namespace of SVG is only a name
            source = source.replace('xmlns="http://www.w3.org/2000/svg"', "")
            assert "http://" not in source and "https://" not in source, name

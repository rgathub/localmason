"""The page in a real browser, against a real server.

The browser is Playwright's Chromium, or an installed one that LOCALMASON_TEST_BROWSER names, such
as msedge. Nothing is imported from Playwright before a test needs it, so that the other tests
also run where it is missing.
"""

import os
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from test_app import serve
from test_engine import Server

from localmason.server import passwords, workspace
from localmason.server.accounts import Role

PASSWORDS = {"admin": "a password of admin", "anna": "a password of anna"}
TOKEN = "localmason-token"  # where the page keeps its sign-in
SESSION = "/api/v1/session"
PATIENCE = 10_000  # milliseconds: only a test that fails waits this long


@pytest.fixture(scope="session")
def browser():
    from playwright.sync_api import Error, expect, sync_playwright

    expect.set_options(timeout=PATIENCE)
    channel = os.environ.get("LOCALMASON_TEST_BROWSER") or None
    with sync_playwright() as tool:
        try:
            browser = tool.chromium.launch(channel=channel)
        except Error as error:
            missing = "Executable doesn't exist" in error.message
            if channel or os.environ.get("CI") or not missing:
                raise
            pytest.skip(
                "there is no browser: run 'playwright install chromium', or set "
                "LOCALMASON_TEST_BROWSER to an installed one such as msedge"
            )
        yield browser
        browser.close()


@pytest.fixture
def start_site(tmp_path, monkeypatch):
    """Starts one server, and prepares it with a function that gets its accounts."""
    monkeypatch.setattr(passwords, "_N", 2)  # for quick hashes
    if os.name != "nt" and os.geteuid() != 0:  # only root may give files away
        monkeypatch.setattr(workspace, "_give", lambda path: None)
    data = tmp_path / "data"
    data.mkdir()
    server = Server(data)
    server.project("other")
    serving = []
    # Playwright runs an event loop in this thread, and a thread can have only one.
    with ThreadPoolExecutor(1) as thread:

        def start(prepare):
            thread.submit(server.start).result()
            prepare(server.store.accounts)
            serving.append(serve(server))
            web = serving[0].__enter__()
            return SimpleNamespace(
                url=f"http://127.0.0.1:{web.port}",
                server=server,
                store=server.store,
                engine=server.engine,
                runner=server.runner,
            )

        yield start
        for each in serving:
            each.__exit__(None, None, None)
        thread.submit(server.close).result()
    for build_id in server.runner.labelled():  # ends the threads that were given up
        server.runner.remove(build_id)


@pytest.fixture
def site(start_site):
    """A server with the admin `admin`, and `anna`, who may use one of its two projects."""

    def prepare(accounts):
        accounts.create_user("admin", Role.ADMIN)
        accounts.create_user("anna", Role.USER, ["example"])
        for name, password in PASSWORDS.items():
            row = accounts._user(name)
            accounts._set_password(row["id"], passwords.hash_password(password), must_change=False)

    return start_site(prepare)


class Watch:
    """Collects what goes wrong in pages and is not expected."""

    def __init__(self):
        self.expected = set()  # of (status, path) of answers, which Chromium reports as errors
        self.problems = []

    def expect(self, status, path):
        self.expected.add((status, path))

    def follow(self, page):
        page.on("pageerror", lambda error: self.problems.append(f"page error: {error}"))
        page.on("console", self._console)

    def _console(self, message):
        if message.type != "error":
            return
        path = "/" + message.location["url"].partition("://")[2].partition("/")[2]
        if message.text.startswith("Failed to load resource") and any(
            f"status of {status} " in message.text and path == known
            for status, known in self.expected
        ):
            return
        self.problems.append(f"{message.text} ({path})")


@pytest.fixture
def watch():
    """Declare with watch.expect(401, SESSION) the refusals that a test is about."""
    return Watch()


@pytest.fixture
def new_page(browser, watch):
    """Opens a page in a browser context of its own. The test fails if anything goes wrong in it."""
    contexts = []

    def new_page(**options):
        context = browser.new_context(**options)
        context.set_default_timeout(PATIENCE)
        contexts.append(context)
        page = context.new_page()
        watch.follow(page)
        return page

    yield new_page
    for context in contexts:
        for page in context.pages:
            page.evaluate("0")  # its answer comes after all messages of before
        context.close()
    assert watch.problems == []


@pytest.fixture
def page(new_page):
    return new_page()


@pytest.fixture
def signed_in(site, new_page):
    """Opens the page as somebody, without the form."""

    def signed_in(name, at="#/", **options):
        token, _ = site.store.accounts.sign_in(name, PASSWORDS[name], False)
        page = new_page(**options)
        # Only before the first load, so that a reload finds what the page has left there.
        page.add_init_script(
            "if (!sessionStorage.getItem('begun')) {"
            f" sessionStorage.setItem('begun', 'yes'); sessionStorage.setItem('{TOKEN}', '{token}')"
            "}"
        )
        page.goto(f"{site.url}/{at}")
        return page

    return signed_in

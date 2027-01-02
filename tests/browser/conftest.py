"""The page in a real browser, against a real server.

The browser is Playwright's Chromium, or an installed one that LOCALMASON_TEST_BROWSER names, such
as msedge. Without Playwright itself these tests are not collected, and all others still are.

A file here must not have the name of one in the folder above, as pytest imports both by it.
"""

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from importlib.util import find_spec
from types import SimpleNamespace

import pytest
import uvicorn
from test_app import make_app, serve
from test_engine import Server, files_request, github_request, until

from localmason.server import passwords, workspace
from localmason.server.accounts import Role
from localmason.server.app import listen, web_config

if find_spec("playwright") is None:
    collect_ignore_glob = ["*"]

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
    """Starts one server, and prepares it with a function that gets its accounts. Another one can
    change the Server of test_engine.py before its start."""
    monkeypatch.setattr(passwords, "_N", 2)  # for quick hashes
    if os.name != "nt" and os.geteuid() != 0:  # only root may give files away
        monkeypatch.setattr(workspace, "_give", lambda path, owner=None: None)
    data = tmp_path / "data"
    data.mkdir()
    server = Server(data)
    server.project("other")
    server.project("local", github=None)
    serving = []
    restarted = []  # of (web server, thread)
    # Playwright runs an event loop in this thread, and a thread can have only one.
    with ThreadPoolExecutor(1) as thread:

        def start(prepare, configure=lambda server: None):
            configure(server)
            thread.submit(server.start).result()
            prepare(server.store.accounts)
            serving.append(serve(server))
            web = serving[0].__enter__()

            def stop():
                """The page's server is away, and the builds go on."""
                serving.pop().__exit__(None, None, None)

            def start_again():
                """On the same port."""
                again = uvicorn.Server(web_config(make_app(server)))
                sockets = [listen("127.0.0.1", web.port)]
                running = threading.Thread(target=again.run, args=(sockets,))
                running.start()
                restarted.append((again, running))
                until(lambda: again.started)

            return SimpleNamespace(
                url=f"http://127.0.0.1:{web.port}",
                server=server,
                store=server.store,
                engine=server.engine,
                runner=server.runner,
                stop=stop,
                start_again=start_again,
            )

        yield start
        for each in serving:
            each.__exit__(None, None, None)
        for again, running in restarted:
            again.should_exit = True
            running.join()
        thread.submit(server.close).result()
    for build_id in server.runner.labelled():  # ends the threads that were given up
        server.runner.remove(build_id)


def two_accounts(accounts):
    """The admin `admin`, and `anna`, who may use two of the three projects."""
    accounts.create_user("admin", Role.ADMIN)
    accounts.create_user("anna", Role.USER, ["example", "local"])
    for name, password in PASSWORDS.items():
        row = accounts._user(name)
        accounts._set_password(row["id"], passwords.hash_password(password), must_change=False)


@pytest.fixture
def site(start_site):
    """A server with two_accounts(). The project `local` has no GitHub repository. A file whose
    tests need other settings has a fixture of this name of its own."""
    return start_site(two_accounts)


class Builds:
    """Sends builds as the client does, and says what becomes of them."""

    def __init__(self, site):
        self._site = site
        self._keys = {}

    def start(
        self,
        user="anna",
        *,
        github=False,
        project="example",
        command=("test",),
        artifacts=None,
        **script,
    ):
        """Queue a build and return its number. It runs until end(), or with block=False until it
        has given its output. Two fit beside each other."""
        accounts, server = self._site.store.accounts, self._site.server
        if user not in self._keys:
            self._keys[user] = accounts.create_key(f"{user}-pc", user)
        caller = accounts.identify(self._keys[user])
        last = self._site.store.db.rows("SELECT MAX(id) AS id FROM builds")[0]["id"] or 0
        self._site.runner.script(last + 1, 1, **{"block": True, **script})
        if github:
            request = github_request(project=project)
            request = request.model_copy(update={"command": list(command), "artifacts": artifacts})
        else:
            request = files_request(project=project, command=command, artifacts=artifacts)
        view, _ = self._site.engine.submit(request, caller, None if github else server.zip())
        assert view.id == last + 1
        return view.id

    def until_started(self, build_id):
        self._site.server.until_started(build_id)

    def end(self, build_id):
        self.until_started(build_id)
        self._site.runner.release(build_id, 1)
        return self._site.server.finished(build_id)

    def finished(self, user="anna", **options):
        build_id = self.start(user, **{"block": False, **options})
        self._site.server.finished(build_id)
        return build_id

    def set(self, build_id, **fields):
        """Change what is stored of it, such as its times."""
        for name, value in fields.items():
            self._site.store.db.execute(
                f"UPDATE builds SET {name} = ? WHERE id = ?", (value, build_id)
            )


@pytest.fixture
def builds(site):
    return Builds(site)


class Held:
    """The answer to the next request of a kind: the server has done it, and the page waits."""

    def __init__(self, page, path, method="POST"):
        self._method = method
        self._request = None
        self._answer = None
        self._page = page
        page.route(f"**{path}", self._take)

    def _take(self, route):
        if route.request.method == self._method and self._request is None:
            self._request = route.request
            self._answer = (route, route.fetch())
        else:
            route.fallback()

    def wait(self):
        """Until the server has answered."""
        while self._answer is None:
            self._page.wait_for_timeout(5)

    def release(self):
        """Let the page have the answer, and act on it."""
        self.wait()
        route, answer = self._answer
        with self._page.expect_event("requestfinished", lambda r: r == self._request):
            route.fulfill(response=answer)
        self._settle()

    def lose(self):
        """As when the connection breaks. Needs watch.expect(0, path)."""
        self.wait()
        route, _ = self._answer
        with self._page.expect_event("requestfailed", lambda r: r == self._request):
            route.abort()
        self._settle()

    def _settle(self):
        self._page.evaluate("new Promise(done => requestAnimationFrame(() => setTimeout(done)))")


@pytest.fixture
def hold():
    """hold(page, path, method="POST") keeps back the answer to the next such request."""
    return Held


class Watch:
    """Collects what goes wrong in pages and is not expected."""

    def __init__(self):
        self.expected = set()  # of (status, path) of answers, which Chromium reports as errors
        self.problems = []

    def expect(self, status, path):
        """Status 0 is for an answer that does not come."""
        self.expected.add((status, path))
        if (status, path) == (401, SESSION):
            # The sign-in has ended. The list of builds may ask by itself at that moment, too.
            self.expected |= {(401, "/api/v1/queue"), (401, "/api/v1/builds")}

    def follow(self, page):
        page.on("pageerror", lambda error: self.problems.append(f"page error: {error}"))
        page.on("console", self._console)

    def _console(self, message):
        if message.type != "error":
            return
        path = "/" + message.location["url"].partition("://")[2].partition("/")[2]
        if message.text.startswith("Failed to load resource") and any(
            (f"status of {status} " if status else "net::") in message.text
            and path.partition("?")[0] == known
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
            # A handler that still waits for the server would raise in the next test.
            page.unroute_all(behavior="wait")
            page.evaluate("0")  # its answer comes after all messages of before
        context.close()
    assert watch.problems == []


@pytest.fixture
def page(new_page):
    return new_page()


def account_is_shown(page):
    """Wait for the Account page with its keys. While they load, a sign-in that ends would have
    them refused, which no test expects."""
    from playwright.sync_api import expect

    expect(page.get_by_role("heading", name="Account", exact=True)).to_be_visible()
    expect(page.get_by_text("Loading…")).to_have_count(0)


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
        if at == "#/account":
            account_is_shown(page)
        return page

    return signed_in

"""The Users pages: what an admin does with the accounts and keys of others, and with their own."""

import re

import pytest
from conftest import SESSION
from playwright.sync_api import expect

from localmason.protocol import State
from localmason.server.accounts import Role

pytestmark = pytest.mark.browser

ONE_TIME = "One-time password"
NEW = "correct horse battery"
LAST = "admin is the last enabled admin, and has to stay one"


@pytest.fixture
def second_admin(site):
    """So that `admin` is not the last one."""
    site.store.accounts.create_user("boss", Role.ADMIN)


def heading(page, text):
    return page.get_by_role("heading", name=text, exact=True)


def sign_in(page, name, password):
    page.get_by_label("Name", exact=True).fill(name)
    page.get_by_label("Password").fill(password)
    page.get_by_role("button", name="Sign in").click()


def ask(page):
    """Any request of the page, as its views make them."""
    page.evaluate("import('/page/api.js').then(api => api.call('GET', '/session')).catch(() => 0)")


def queued(site, user, project="example"):
    """A build of somebody that waits."""
    accounts = site.store.accounts
    site.server.caller = accounts.identify(accounts.create_key("sender", user))
    site.engine.pause("admin", lambda: None)
    return site.server.submit(project)


def press(page, name):
    page.get_by_role("button", name=name, exact=True).click()


def answer(page, question, button):
    """Answer a question that has to contain all these texts."""
    dialog = page.get_by_role("dialog")
    for text in question:
        expect(dialog).to_contain_text(text)
    dialog.get_by_role("button", name=button, exact=True).click()
    expect(dialog).to_have_count(0)


def answer_and_keep_open(page, button):
    """Answer a question after which another dialog comes."""
    page.get_by_role("dialog").get_by_role("button", name=button, exact=True).click()


def one_time_password(page):
    """Read it, and close its dialog, after which it is gone."""
    dialog = page.get_by_role("dialog")
    password = dialog.get_by_label(ONE_TIME, exact=True).input_value()
    assert password
    dialog.get_by_role("button", name="Close").click()
    expect(page.locator("dialog")).to_have_count(0)
    assert password not in page.content()
    return password


def choose_password(page, name, one_time, then="Builds"):
    sign_in(page, name, one_time)
    expect(heading(page, "Choose a password")).to_be_visible()
    page.get_by_label("New password", exact=True).fill(NEW)
    page.get_by_label("New password again").fill(NEW)
    press(page, "Save the password")
    expect(heading(page, then)).to_be_visible()


def message(page, text):
    expect(page.get_by_role("status")).to_contain_text(text)


def account(site, name):
    return site.store.accounts.user(name)


def test_the_list_of_accounts(site, signed_in):
    accounts = site.store.accounts
    accounts.create_user("bob", Role.USER)
    accounts.change_user("bob", disabled=True)
    accounts.create_user("carl", Role.USER, ["other", "example"])
    page = signed_in("admin")
    page.get_by_role("link", name="Users").click()
    expect(heading(page, "Users")).to_be_focused()
    rows = page.get_by_role("row")
    for i, cells in enumerate(
        [
            ["Name", "Role", "Projects", "Keys", "State"],
            ["admin", "admin", "all projects", "1", "active"],
            ["anna", "user", "example", "0", "active"],
            ["bob", "user", "none", "0", "disabled"],
            ["carl", "user", "example, other", "0", "has a one-time password"],
        ]
    ):
        expect(rows.nth(i).locator("th, td")).to_have_text(cells)
    page.get_by_role("link", name="anna").click()
    expect(heading(page, "anna")).to_be_focused()
    assert page.url.endswith("#/users/anna")
    page.get_by_role("link", name="All users").click()
    expect(heading(page, "Users")).to_be_focused()


def test_make_a_user(site, signed_in, new_page):
    page = signed_in("admin", "#/users")
    page.get_by_label("Name of the new user").fill(" bob ")
    page.get_by_label("other", exact=True).check()
    press(page, "Make the account")
    password = one_time_password(page)
    row = page.get_by_role("row").filter(has_text="bob")
    expect(row.get_by_role("cell")).to_have_text(
        ["bob", "user", "other", "0", "has a one-time password"]
    )
    expect(page.get_by_label("Name of the new user")).to_have_value("")
    expect(page.get_by_label("other", exact=True)).not_to_be_checked()

    theirs = new_page()
    theirs.goto(site.url)
    choose_password(theirs, "bob", password)
    projects = theirs.evaluate(
        "import('/page/api.js').then(api => api.call('GET', '/projects'))"
        ".then(all => all.map(project => project.name))"
    )
    assert projects == ["other"]


def test_make_an_admin(site, signed_in):
    page = signed_in("admin", "#/users")
    page.get_by_label("Name of the new user").fill("boss")
    page.get_by_label("example", exact=True).check()
    page.get_by_label("Admin", exact=True).check()
    press(page, "Make the account")
    one_time_password(page)
    boss = account(site, "boss")
    assert (boss.role, boss.projects) == (Role.ADMIN, ())


def test_change_role_and_projects(site, signed_in, second_admin):
    page = signed_in("admin", "#/users/anna")
    other = page.get_by_label("other", exact=True)
    expect(page.get_by_label("User", exact=True)).to_be_checked()
    expect(page.get_by_label("example", exact=True)).to_be_checked()
    expect(other).not_to_be_checked()
    other.check()
    press(page, "Save")
    message(page, "anna is changed.")
    assert account(site, "anna").projects == ("example", "other")

    page.get_by_label("Admin", exact=True).check()
    expect(page.get_by_text("all projects", exact=True)).to_be_visible()
    expect(page.get_by_role("checkbox")).to_have_count(0)
    press(page, "Save")
    expect(page.locator("main p").filter(has_text="made on")).to_contain_text("Admin")
    assert account(site, "anna").role is Role.ADMIN

    page.reload()
    expect(page.get_by_text("all projects", exact=True)).to_be_visible()
    expect(page.get_by_role("checkbox")).to_have_count(0)
    page.get_by_label("User", exact=True).check()
    expect(other).to_be_checked()
    other.uncheck()
    press(page, "Save")
    answer(page, ["Make anna a user?", "queued builds"], "Make them a user")
    expect(page.locator("main p").filter(has_text="made on")).to_contain_text("User")
    anna = account(site, "anna")
    assert (anna.role, anna.projects) == (Role.USER, ("example",))


def test_nothing_to_save(signed_in):
    page = signed_in("admin", "#/users/anna")
    sent = []
    page.on("request", lambda request: sent.append(request.method))
    press(page, "Save")
    message(page, "There is nothing to save.")
    assert "PATCH" not in sent


def test_taking_a_project_away(site, signed_in):
    build = queued(site, "anna")
    page = signed_in("admin", "#/users/anna")
    page.get_by_label("example", exact=True).uncheck()
    press(page, "Save")
    answer(page, ["example", "anna", "queued builds", "cancelled"], "No")
    assert account(site, "anna").projects == ("example",)
    press(page, "Save")
    answer(page, ["example"], "Take it away")
    message(page, "anna is changed.")
    assert account(site, "anna").projects == ()
    assert site.server.result(build)[0] == State.CANCELLED


def test_a_project_that_is_no_longer_configured(site, signed_in):
    site.store.accounts.change_user("anna", projects=["example", "gone"])
    page = signed_in("admin", "#/users/anna")
    expect(page.get_by_text("no longer in the configuration: gone")).to_be_visible()
    page.get_by_label("other", exact=True).check()
    press(page, "Save")
    message(page, "anna is changed.")
    expect(page.get_by_text("no longer in the configuration")).to_be_hidden()
    assert account(site, "anna").projects == ("example", "other")


def test_reset_a_password(site, signed_in, new_page, watch):
    theirs = signed_in("anna")
    expect(heading(theirs, "Builds")).to_be_visible()
    page = signed_in("admin", "#/users/anna")
    press(page, "Reset the password")
    answer(page, ["anna", "signed out"], "No")
    ask(theirs)
    expect(heading(theirs, "Builds")).to_be_visible()

    press(page, "Reset the password")
    answer_and_keep_open(page, "Reset it")
    password = one_time_password(page)
    expect(page.locator("main p").filter(has_text="made on")).to_contain_text("one-time password")
    watch.expect(401, SESSION)
    ask(theirs)
    expect(theirs.get_by_text("You were signed out.")).to_be_visible()
    choose_password(theirs, "anna", password)


def test_disable_and_enable(site, signed_in):
    build = queued(site, "anna")
    page = signed_in("admin", "#/users/anna")
    press(page, "Disable the account")
    answer(page, ["anna", "keys", "stop working", "queued builds", "cancelled"], "Disable it")
    message(page, "anna is disabled.")
    expect(page.locator("main p").filter(has_text="made on")).to_contain_text("disabled")
    expect(page.get_by_role("button", name="Disable the account")).to_have_count(0)
    assert account(site, "anna").disabled
    assert site.server.result(build)[0] == State.CANCELLED

    press(page, "Enable the account")
    message(page, "anna is enabled.")
    expect(page.locator("main p").filter(has_text="made on")).not_to_contain_text("disabled")
    expect(page.get_by_role("button", name="Disable the account")).to_be_visible()
    assert not account(site, "anna").disabled


def test_keys_of_a_user(site, signed_in):
    accounts = site.store.accounts
    accounts.create_user("bob", Role.USER)
    page = signed_in("admin", "#/users/anna")
    expect(page.get_by_text("This account has no keys yet.")).to_be_visible()
    for name in ("laptop", "main-pc"):
        page.get_by_label("Name of the new key").fill(name)
        press(page, "Make the key")
        dialog = page.get_by_role("dialog")
        key = dialog.get_by_label("Key", exact=True).input_value()
        assert accounts.identify(key).user == "anna"
        expect(dialog.get_by_label("PowerShell lines")).to_have_value(re.compile(re.escape(key)))
        press(page, "Close")
        expect(page.locator("dialog")).to_have_count(0)
        expect(page.get_by_role("row").filter(has_text=name)).to_be_visible()

    press(page, "Revoke laptop")
    answer(page, ["laptop"], "Revoke")
    message(page, "The key laptop is revoked.")
    expect(page.get_by_role("row").filter(has_text="laptop")).to_have_count(0)
    assert [key.name for key in accounts.keys("anna")] == ["main-pc"]

    press(page, "Give main-pc to another account")
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("builds")
    expect(dialog.get_by_role("option")).to_have_text(["admin", "bob"])
    dialog.get_by_label("Account").select_option("bob")
    dialog.get_by_role("button", name="Give the key").click()
    message(page, "The key main-pc is bob's now.")
    expect(dialog).to_have_count(0)
    expect(page.get_by_text("This account has no keys yet.")).to_be_visible()
    assert [key.name for key in accounts.keys("bob")] == ["main-pc"]
    assert accounts.identify(key).user == "bob"


def test_a_key_that_cannot_be_given(site, signed_in, watch):
    accounts = site.store.accounts
    accounts.create_user("bob", Role.USER)
    for name in ("anna", "bob"):
        accounts.create_key("same", name)
    [key] = accounts.keys("anna")
    page = signed_in("admin", "#/users/anna")
    press(page, "Give same to another account")
    watch.expect(422, f"/api/v1/users/anna/keys/{key.id}/give")
    dialog = page.get_by_role("dialog")
    dialog.get_by_label("Account").select_option("bob")
    dialog.get_by_role("button", name="Give the key").click()
    expect(dialog.get_by_role("alert")).to_have_text("bob already has a key named same")
    dialog.get_by_role("button", name="Close").click()
    expect(page.get_by_role("button", name="Give same")).to_be_focused()


def test_the_last_admin_stays(site, signed_in, watch):
    page = signed_in("admin", "#/users/admin")
    watch.expect(422, "/api/v1/users/admin")
    page.get_by_label("User", exact=True).check()
    press(page, "Save")
    answer(page, ["Take away your own admin rights?"], "Take them away")
    expect(page.get_by_role("alert").filter(has_text=LAST)).to_have_count(1)
    expect(page.get_by_label("Admin", exact=True)).to_be_checked()
    expect(page.get_by_text("all projects", exact=True)).to_be_visible()

    press(page, "Disable the account")
    answer(page, ["Disable your own account?"], "Disable it")
    expect(page.get_by_role("alert").filter(has_text=LAST)).to_have_count(2)
    expect(page.get_by_role("button", name="Disable the account")).to_be_visible()
    admin = account(site, "admin")
    assert (admin.role, admin.disabled) == (Role.ADMIN, False)


def test_an_account_that_changed_meanwhile(site, signed_in):
    """Only what was changed here is sent, so what another admin did stays."""
    accounts = site.store.accounts
    page = signed_in("admin", "#/users/anna")
    other = page.get_by_label("other", exact=True)
    other.check()
    accounts.change_user("anna", role=Role.ADMIN)
    press(page, "Save")
    expect(page.get_by_text("all projects", exact=True)).to_be_visible()
    anna = account(site, "anna")
    assert (anna.role, anna.projects) == (Role.ADMIN, ("example", "other"))

    accounts.change_user("anna", role=Role.USER)
    page.reload()
    other.uncheck()
    accounts.change_user("anna", projects=["other"])  # so example is not allowed any more
    press(page, "Save")
    answer(page, ["other"], "Take it away")
    message(page, "anna is changed.")
    expect(page.get_by_label("example", exact=True)).not_to_be_checked()
    assert account(site, "anna").projects == ()


def test_losing_ones_own_rights(site, signed_in, second_admin):
    page = signed_in("admin", "#/users/admin")
    page.get_by_label("User", exact=True).check()
    press(page, "Save")
    answer(page, ["Take away your own admin rights?"], "Take them away")
    expect(heading(page, "Builds")).to_be_visible()
    message(page, "You are no longer an admin.")
    assert page.url.endswith("#/")
    expect(page.get_by_role("navigation").get_by_role("link")).to_have_text(["Builds", "Account"])


@pytest.mark.parametrize("at", ["#/users", "#/users/anna"])
def test_another_admin_takes_ones_rights(site, signed_in, watch, second_admin, at):
    page = signed_in("admin", at)
    button = page.get_by_role("button", name="Make the", exact=False)
    expect(button).to_be_visible()
    page.get_by_label(re.compile("^Name of the new")).fill("new")
    site.store.accounts.change_user("admin", role=Role.USER)
    watch.expect(403, "/api/v1/users" if at == "#/users" else "/api/v1/users/anna/keys")
    button.click()
    expect(heading(page, "Builds")).to_be_visible()
    message(page, "only an admin can do this")
    expect(page.get_by_role("link", name="Users")).to_have_count(0)


def test_disable_ones_own_account(site, signed_in, watch, second_admin):
    page = signed_in("admin", "#/users/admin")
    press(page, "Disable the account")
    watch.expect(401, SESSION)
    answer(page, ["Disable your own account?", "signed out"], "Disable it")
    expect(heading(page, "Sign in")).to_be_visible()
    expect(page.get_by_text("You were signed out.")).to_be_visible()
    assert account(site, "admin").disabled


def test_reset_ones_own_password(signed_in, watch):
    """It shows until it is closed, and only then the page asks to sign in with it."""
    page = signed_in("admin", "#/users/admin")
    press(page, "Reset the password")
    expect(page.get_by_role("dialog")).to_contain_text("signed out everywhere, also here")
    answer_and_keep_open(page, "Reset it")
    watch.expect(401, SESSION)
    password = one_time_password(page)
    expect(heading(page, "Sign in")).to_be_visible()
    choose_password(page, "admin", password, then="admin")  # where they were


class Hold:
    """Lets the server answer a request, and keeps the answer until it is let go."""

    def __init__(self, page, method, path):
        self.held = []
        self.page = page
        self.method = method
        page.route(f"**/api/v1{path}", self._hold)

    def _hold(self, route):
        if route.request.method != self.method or self.held:
            route.fallback()
        else:
            self.held.append((route, route.fetch()))

    def wait(self):
        for _ in range(1000):
            if self.held:
                return
            self.page.wait_for_timeout(10)  # lets Playwright call _hold
        raise AssertionError("the request did not come")

    def let_go(self):
        [(route, response)] = self.held
        with self.page.expect_event("requestfinished"):
            route.fulfill(response=response)
        # Two turns of the page's loop, in which it would show what it got.
        self.page.evaluate("new Promise(done => setTimeout(() => setTimeout(done)))")


def lose(page, method, path):
    """The server does what is asked, and its answer is lost."""

    def handle(route):
        if route.request.method == method:
            route.fetch()
            route.fulfill(status=200, body="{")
        else:
            route.fallback()

    page.route(f"**/api/v1{path}", handle)


SECRETS = [  # where one is made, its request, and how to ask for it
    ("#/users/anna", "/users/anna/keys", lambda page: make_key(page)),
    ("#/users/anna", "/users/anna/reset", lambda page: start_reset(page)),
    ("#/users", "/users", lambda page: make_bob(page)),
]


def make_key(page):
    page.get_by_label("Name of the new key").fill("late")
    press(page, "Make the key")


def start_reset(page):
    press(page, "Reset the password")
    answer_and_keep_open(page, "Reset it")


def make_bob(page):
    page.get_by_label("Name of the new user").fill("bob")
    press(page, "Make the account")


@pytest.mark.parametrize(("at", "path", "start"), SECRETS)
@pytest.mark.parametrize("other", [False, True], ids=["another view", "another person"])
def test_a_late_secret_does_not_show(site, signed_in, at, path, start, other):
    page = signed_in("admin", at)
    hold = Hold(page, "POST", path)
    start(page)
    hold.wait()
    page.get_by_role("link", name="Account").click()
    expect(heading(page, "Account")).to_be_visible()
    title = "Account"
    if other:
        site.store.accounts.create_user("carl", Role.ADMIN, password=NEW)
        press(page, "Sign out")
        sign_in(page, "carl", NEW)
        title = "Choose a password"
    expect(heading(page, title)).to_be_visible()
    hold.let_go()
    expect(heading(page, title)).to_be_visible()
    expect(page.locator("dialog")).to_have_count(0)
    expect(page.get_by_role("status")).to_be_empty()


def test_a_change_is_not_sent_in_the_name_of_another(site, signed_in):
    """Saving projects asks for the account first, and meanwhile the view goes."""
    page = signed_in("admin", "#/users/anna")
    page.get_by_label("other", exact=True).check()
    hold = Hold(page, "GET", "/users")
    sent = []
    page.on("request", lambda request: sent.append(request.method))
    press(page, "Save")
    hold.wait()
    page.get_by_role("link", name="Account").click()
    expect(heading(page, "Account")).to_be_visible()
    hold.let_go()
    assert "PATCH" not in sent
    assert account(site, "anna").projects == ("example",)


@pytest.mark.parametrize(("at", "path", "start"), SECRETS)
def test_a_lost_answer(signed_in, at, path, start):
    page = signed_in("admin", at)
    lose(page, "POST", path)
    start(page)
    expect(page.get_by_role("alert").filter(has_text="all the same")).to_be_visible()
    expect(page.locator("dialog")).to_have_count(0)
    if path.endswith("reset"):
        shown = page.locator("main p").filter(has_text="has a one-time password")
    else:
        shown = page.get_by_role("row").filter(has_text="late" if "keys" in path else "bob")
    expect(shown).to_be_visible()


def test_a_lost_answer_to_a_change(signed_in):
    page = signed_in("admin", "#/users/anna")
    lose(page, "PATCH", "/users/anna")
    page.get_by_label("other", exact=True).check()
    press(page, "Save")
    expect(page.get_by_role("alert").filter(has_text="may have been made")).to_be_visible()
    expect(page.get_by_label("other", exact=True)).to_be_checked()
    press(page, "Save")
    message(page, "There is nothing to save.")


@pytest.mark.parametrize("at", ["#/users", "#/users/anna"])
def test_an_older_list_does_not_replace_a_newer_one(signed_in, at):
    page = signed_in("admin")
    expect(heading(page, "Builds")).to_be_visible()
    hold = Hold(page, "GET", "/users" if at == "#/users" else "/users/anna/keys")
    page.evaluate("address => { location.hash = address }", at)
    hold.wait()
    make_bob(page) if at == "#/users" else make_key(page)
    row = page.get_by_role("row").filter(has_text="bob" if at == "#/users" else "late")
    press(page, "Close")
    expect(row).to_be_visible()
    hold.let_go()
    expect(row).to_be_visible()


def test_a_user_has_no_users_page(signed_in):
    page = signed_in("anna", "#/users")
    expect(heading(page, "Builds")).to_be_visible()
    assert page.url.endswith("#/")
    expect(page.get_by_role("link", name="Users")).to_have_count(0)


def test_a_name_that_looks_like_html(signed_in, watch):
    name = "<img src=x onerror=alert(1)>"
    page = signed_in("admin", "#/users")
    watch.expect(422, "/api/v1/users")
    page.get_by_label("Name of the new user").fill(name)
    press(page, "Make the account")
    expect(page.get_by_role("alert").filter(has_text="a user name is up to 64")).to_be_visible()
    expect(page.get_by_label("Name of the new user")).to_have_value(name)

    page.evaluate("name => { location.hash = `#/users/${encodeURIComponent(name)}` }", name)
    expect(heading(page, name)).to_be_visible()
    expect(page.get_by_text(f"there is no user named {name}")).to_be_visible()
    expect(page.locator("main img")).to_have_count(0)


def test_the_accounts_cannot_be_loaded(signed_in):
    page = signed_in("admin", "#/")
    expect(heading(page, "Builds")).to_be_visible()
    page.route("**/api/v1/users", lambda route: route.fulfill(status=200, body="{"))
    for address, title in (("#/users", "Users"), ("#/users/anna", "anna")):
        page.evaluate("address => { location.hash = address }", address)
        expect(heading(page, title)).to_be_visible()
        expect(page.get_by_text("The server does not answer.")).to_be_visible()
    page.unroute("**/api/v1/users")
    press(page, "Load the account again")
    expect(page.get_by_label("example", exact=True)).to_be_checked()


@pytest.mark.parametrize("width", [375, 1280])
def test_the_users_pages_fit(site, signed_in, width):
    accounts = site.store.accounts
    name = "n" * 64
    accounts.create_user(name, Role.USER, ["example", "other"])
    accounts.create_key("k" * 64, name)
    page = signed_in("admin", "#/users", viewport={"width": width, "height": 800})
    expect(page.get_by_role("row")).to_have_count(4)
    assert page.evaluate("document.documentElement.scrollWidth") <= width
    page.get_by_role("link", name=name).click()
    expect(page.get_by_role("button", name="Give")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth") <= width
    page.get_by_role("button", name="Give").click()
    expect(page.get_by_role("dialog")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth") <= width

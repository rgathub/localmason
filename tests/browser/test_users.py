"""The Users pages: what an admin does with the accounts and keys of others, and with their own."""

import re

import pytest
from conftest import SESSION, TOKEN
from playwright.sync_api import expect
from test_builds import QUEUE, look
from test_engine import until
from test_page_signin import NEW, ask, heading, sign_in

from localmason.protocol import State
from localmason.server.accounts import Role

pytestmark = pytest.mark.browser

API = "/api/v1"
ONE_TIME = "One-time password"
LAST = "admin is the last enabled admin, and has to stay one"


@pytest.fixture
def second_admin(site):
    """So that `admin` is not the last one."""
    site.store.accounts.create_user("boss", Role.ADMIN)


def queued(site, user, project="example"):
    """A build of somebody that waits."""
    accounts = site.store.accounts
    site.server.caller = accounts.identify(accounts.create_key("sender", user))
    site.engine.pause("admin", lambda: None)
    return site.server.submit(project)


def requests(page):
    """The addresses of all requests to the API from now on."""
    sent = []
    page.on("request", lambda request: sent.append(request.url) if API in request.url else None)
    return sent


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
            ["anna", "user", "example, local", "0", "active"],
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
    assert account(site, "anna").projects == ("example", "local", "other")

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
    assert (anna.role, anna.projects) == (Role.USER, ("example", "local"))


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
    assert account(site, "anna").projects == ("example", "local")
    press(page, "Save")
    answer(page, ["example"], "Take it away")
    message(page, "anna is changed.")
    assert account(site, "anna").projects == ("local",)
    assert site.server.result(build)[0] == State.CANCELLED


def test_projects_that_are_not_in_the_configuration(site, signed_in):
    """They stay until an admin takes them away knowingly, as they may come back."""
    accounts = site.store.accounts
    accounts.change_user("anna", projects=["example", "gone"])
    page = signed_in("admin", "#/users/anna")
    gone = page.get_by_label("gone (not in the configuration)")
    expect(gone).to_be_checked()
    page.get_by_label("example", exact=True).uncheck()
    accounts.change_user("anna", projects=["example", "gone", "new"])  # unknown to the page
    press(page, "Save")
    answer(page, ["Take example away"], "Take it away")
    expect(page.get_by_label("new (not in the configuration)")).to_be_checked()
    assert account(site, "anna").projects == ("gone", "new")

    gone.uncheck()
    press(page, "Save")
    answer(page, ["Take gone away"], "Take it away")
    expect(gone).to_have_count(0)
    assert account(site, "anna").projects == ("new",)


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
    watch.expect(401, API + "/queue")  # which the list of builds asks for by itself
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
    assert (anna.role, anna.projects) == (Role.ADMIN, ("example", "local", "other"))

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
def test_a_late_secret_does_not_show(site, signed_in, hold, at, path, start, other):
    page = signed_in("admin", at)
    held = hold(page, API + path)
    start(page)
    held.wait()
    page.get_by_role("link", name="Account").click()
    expect(heading(page, "Account")).to_be_visible()
    title = "Account"
    if other:
        site.store.accounts.create_user("carl", Role.ADMIN, password=NEW)
        press(page, "Sign out")
        sign_in(page, "carl", NEW)
        title = "Choose a password"
    expect(heading(page, title)).to_be_visible()
    held.release()
    expect(heading(page, title)).to_be_visible()
    expect(page.locator("dialog")).to_have_count(0)
    assert page.get_by_role("status").inner_text() == ""  # a message would go by itself later


def test_a_change_is_not_sent_in_the_name_of_another(site, signed_in, hold):
    """Saving projects asks for the account first, and meanwhile the view goes."""
    page = signed_in("admin", "#/users/anna")
    page.get_by_label("other", exact=True).check()
    held = hold(page, API + "/users", "GET")
    sent = []
    page.on("request", lambda request: sent.append(request.method))
    press(page, "Save")
    held.wait()
    page.get_by_role("link", name="Account").click()
    expect(heading(page, "Account")).to_be_visible()
    held.release()
    assert "PATCH" not in sent
    assert account(site, "anna").projects == ("example", "local")


@pytest.mark.parametrize(("at", "path", "start"), SECRETS)
def test_a_lost_answer(signed_in, watch, hold, at, path, start):
    page = signed_in("admin", at)
    watch.expect(0, API + path)
    held = hold(page, API + path)
    start(page)
    held.lose()
    expect(page.get_by_role("alert").filter(has_text="all the same")).to_be_visible()
    expect(page.locator("dialog")).to_have_count(0)
    if path.endswith("reset"):
        shown = page.locator("main p").filter(has_text="has a one-time password")
    else:
        shown = page.get_by_role("row").filter(has_text="late" if "keys" in path else "bob")
    expect(shown).to_be_visible()


def test_a_lost_answer_to_a_change(signed_in, watch, hold):
    page = signed_in("admin", "#/users/anna")
    watch.expect(0, API + "/users/anna")
    held = hold(page, API + "/users/anna", "PATCH")
    page.get_by_label("other", exact=True).check()
    press(page, "Save")
    held.lose()
    expect(page.get_by_role("alert").filter(has_text="may have been made")).to_be_visible()
    expect(page.get_by_label("other", exact=True)).to_be_checked()
    press(page, "Save")
    message(page, "There is nothing to save.")


@pytest.mark.parametrize("at", ["#/users", "#/users/anna"])
def test_an_older_list_does_not_replace_a_newer_one(signed_in, hold, at):
    page = signed_in("admin")
    expect(heading(page, "Builds")).to_be_visible()
    held = hold(page, API + ("/users" if at == "#/users" else "/users/anna/keys"), "GET")
    page.evaluate("address => { location.hash = address }", at)
    held.wait()
    make_bob(page) if at == "#/users" else make_key(page)
    row = page.get_by_role("row").filter(has_text="bob" if at == "#/users" else "late")
    press(page, "Close")
    expect(row).to_be_visible()
    held.release()
    expect(row).to_be_visible()


def make_me_a_user(page):
    page.get_by_label("User", exact=True).check()
    press(page, "Save")
    answer(page, ["your own"], "Take them away")


def disable_me(page):
    press(page, "Disable the account")
    answer(page, ["your own", "Builds that run go on"], "Disable it")


@pytest.mark.parametrize(
    ("path", "method", "start", "help", "then"),
    [
        ("/users/admin/reset", "POST", start_reset, "user reset admin", "Sign in"),
        ("/users/admin", "PATCH", disable_me, "user enable admin", "Sign in"),
        ("/users/admin", "PATCH", make_me_a_user, "user role admin admin", "Builds"),
    ],
    ids=["reset", "disabled", "demoted"],
)
def test_a_lost_answer_about_ones_own_account(
    signed_in, watch, hold, second_admin, path, method, start, help, then
):
    """The next request could lead to the sign-in form, so this is explained before it."""
    page = signed_in("admin", "#/users/admin")
    expect(page.get_by_role("button", name="Revoke laptop")).to_be_visible()
    held = hold(page, API + path, method)
    watch.expect(0, API + path)
    watch.expect(401, SESSION)
    start(page)
    held.wait()
    sent = requests(page)
    held.lose()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("all the same")
    expect(dialog).to_contain_text("another admin")
    expect(dialog).to_contain_text(f"localmason-admin {help}")
    assert sent == []
    press(page, "Close")
    expect(heading(page, then)).to_be_visible()


def test_nothing_is_sent_while_ones_own_password_is_reset(signed_in, watch, hold):
    """It would be refused, and the sign-in form would come in place of the password."""
    page = signed_in("admin", "#/users/admin")
    expect(page.get_by_role("button", name="Revoke laptop")).to_be_visible()
    held = hold(page, API + "/users/admin/reset")
    start_reset(page)
    held.wait()
    sent = requests(page)
    press(page, "Give laptop to another account")
    make_key(page)
    page.evaluate("new Promise(done => setTimeout(done))")
    assert sent == []
    held.release()
    watch.expect(401, SESSION)
    password = one_time_password(page)
    expect(heading(page, "Sign in")).to_be_visible()
    assert [url.rpartition("/")[2] for url in sent] == ["session"]
    choose_password(page, "admin", password, then="admin")


def test_a_reset_waits_for_what_is_under_way(site, signed_in, watch, hold):
    """A key that is being made shows first, and the password once that is closed."""
    page = signed_in("admin", "#/users/admin")
    held = hold(page, API + "/users/admin/keys")
    make_key(page)
    held.wait()
    sent = requests(page)
    start_reset(page)
    page.evaluate("new Promise(done => setTimeout(done))")
    assert sent == []
    held.release()
    dialog = page.get_by_role("dialog")
    expect(dialog.get_by_label("PowerShell lines")).to_be_visible()
    until(lambda: account(site, "admin").must_change_password)
    press(page, "Close")
    watch.expect(401, SESSION)
    one_time_password(page)
    expect(heading(page, "Sign in")).to_be_visible()


@pytest.mark.parametrize("button", ["Give same to another account", "Revoke same"])
def test_a_double_click_opens_one_dialog(site, signed_in, button):
    site.store.accounts.create_key("same", "anna")
    page = signed_in("admin", "#/users/anna")
    target = page.get_by_role("button", name=button)
    target.evaluate("button => { button.click(); button.click() }")
    dialog = page.get_by_role("dialog")
    expect(dialog).to_be_visible()
    page.evaluate("import('/page/api.js').then(api => api.call('GET', '/users'))")
    expect(page.locator("dialog")).to_have_count(1)
    dialog.get_by_role("button", name=re.compile("^(Close|No)$")).click()
    expect(page.locator("dialog")).to_have_count(0)
    target.click()  # and then it works again
    expect(dialog).to_be_visible()


@pytest.mark.parametrize("leave", [False, True])
def test_give_does_not_open_over_a_password(site, signed_in, hold, leave):
    site.store.accounts.create_key("same", "anna")
    page = signed_in("admin", "#/users/anna")
    button = page.get_by_role("button", name="Give same")
    expect(button).to_be_visible()
    held = hold(page, API + "/users", "GET")
    button.click()
    held.wait()
    start_reset(page)
    dialog = page.get_by_role("dialog")
    expect(dialog.get_by_label(ONE_TIME, exact=True)).to_be_visible()
    held.release()
    expect(page.locator("dialog")).to_have_count(1)
    one_time = dialog.get_by_label(ONE_TIME, exact=True)
    expect(one_time).to_be_visible()
    if leave:  # then what waits does not open in the next view
        page.evaluate("location.hash = '#/account'")
        expect(heading(page, "Account")).to_be_focused()
        page.evaluate("new Promise(done => setTimeout(done))")
        expect(page.locator("dialog")).to_have_count(0)
    else:
        press(page, "Close")
        expect(dialog.get_by_label("Account")).to_be_visible()


@pytest.mark.parametrize("when", ["before the question", "after it", "no reset"])
def test_give_does_not_hide_ones_own_new_password(site, signed_in, hold, watch, when):
    site.store.accounts.create_key("same", "admin")
    page = signed_in("admin", "#/users/admin")
    button = page.get_by_role("button", name="Give same")
    expect(button).to_be_visible()
    held = hold(page, API + "/users", "GET")
    button.click()
    held.wait()
    press(page, "Reset the password")
    if when != "after it":
        held.release()
    answer_and_keep_open(page, "No" if when == "no reset" else "Reset it")
    if when == "after it":
        held.release()
    dialog = page.get_by_role("dialog")
    if when == "no reset":
        expect(dialog.get_by_label("Account")).to_be_visible()
        return
    expect(dialog.get_by_label(ONE_TIME, exact=True)).to_be_visible()
    watch.expect(401, SESSION)
    one_time = one_time_password(page)
    expect(heading(page, "Sign in")).to_be_visible()
    choose_password(page, "admin", one_time, then="admin")


@pytest.mark.parametrize("when", ["its next poll", "it is shown again", "before the answer"])
def test_another_window_does_not_hide_ones_own_new_password(site, builds, page, watch, hold, when):
    """It finds the sign-in gone, and removes it from what the two share."""
    if when == "its next poll":
        builds.start("admin")  # so that it asks often
    page.goto(f"{site.url}/#/users/admin")
    sign_in(page, "admin", remember=True)
    expect(page.get_by_role("button", name="Reset the password")).to_be_visible()
    other = page.context.new_page()
    watch.follow(other)
    other.goto(f"{site.url}/#/")
    expect(other.get_by_text("Nothing waits.")).to_be_visible()
    for path in (SESSION, QUEUE, f"{API}/builds"):
        watch.expect(401, path)
    held = hold(page, f"{API}/users/admin/reset") if when == "before the answer" else None
    start_reset(page)
    if held:
        held.wait()
    else:
        expect(page.get_by_role("dialog").get_by_label(ONE_TIME, exact=True)).to_be_visible()
    if when != "its next poll":
        look(other)
    expect(heading(other, "Sign in")).to_be_visible()
    page.wait_for_function(f"localStorage.getItem('{TOKEN}') === null")
    page.evaluate("new Promise(done => setTimeout(done, 100))")  # the event comes by itself
    if held:
        held.release()
    expect(page.get_by_role("dialog").get_by_label(ONE_TIME, exact=True)).to_be_visible()
    one_time = one_time_password(page)
    expect(heading(page, "Sign in")).to_be_visible()
    choose_password(page, "admin", one_time, then="admin")


def test_give_waits_for_what_began_while_it_waited(site, signed_in, hold, watch):
    site.store.accounts.create_key("same", "admin")
    page = signed_in("admin", "#/users/admin")
    button = page.get_by_role("button", name="Give same")
    expect(button).to_be_visible()
    users = hold(page, API + "/users", "GET")
    button.click()
    users.wait()
    press(page, "Disable the account")
    answer_and_keep_open(page, "Disable it")
    watch.expect(422, f"{API}/users/admin")
    refusal = hold(page, f"{API}/users/admin", "PATCH")
    users.release()
    refusal.wait()
    press(page, "Reset the password")
    refusal.release()
    expect(page.locator("main [role=alert]").filter(has_text=LAST)).to_have_count(1)
    answer_and_keep_open(page, "Reset it")
    expect(page.get_by_role("dialog").get_by_label(ONE_TIME, exact=True)).to_be_visible()
    watch.expect(401, SESSION)
    one_time_password(page)
    expect(heading(page, "Sign in")).to_be_visible()


def test_leaving_while_ones_own_password_is_reset(signed_in, watch):
    page = signed_in("admin", "#/users/admin")
    path = f"{API}/users/admin/reset"
    held = []
    page.route(f"**{path}", held.append)
    with page.expect_request(f"**{path}"):
        start_reset(page)
    page.evaluate("location.hash = '#/account'")
    expect(page.get_by_role("table", name="Your keys")).to_be_visible()
    with page.expect_event("requestfinished", lambda request: request.url.endswith(path)):
        held[0].continue_()
    watch.expect(401, SESSION)
    ask(page)
    expect(heading(page, "Sign in")).to_be_visible()
    expect(page.get_by_role("alert")).to_contain_text("another admin can reset it again")


def test_a_late_give_leaves_other_dialogs_open(site, signed_in, hold):
    accounts = site.store.accounts
    accounts.create_key("same", "anna")
    page = signed_in("admin", "#/users/anna")
    press(page, "Give same to another account")
    [key] = accounts.keys("anna")
    held = hold(page, f"{API}/users/anna/keys/{key.id}/give")
    press(page, "Give the key")
    held.wait()
    press(page, "Close")
    start_reset(page)
    password = page.get_by_role("dialog").get_by_label(ONE_TIME, exact=True)
    expect(password).to_be_visible()
    held.release()
    expect(page.get_by_text("This account has no keys yet.")).to_have_count(1)
    expect(password).to_be_visible()


def test_a_key_to_give_that_is_gone(site, signed_in, watch):
    accounts = site.store.accounts
    accounts.create_key("same", "anna")
    [key] = accounts.keys("anna")
    page = signed_in("admin", "#/users/anna")
    press(page, "Give same to another account")
    expect(page.get_by_role("dialog")).to_be_visible()
    accounts.revoke_key(key.id, "anna")
    watch.expect(404, f"{API}/users/anna/keys/{key.id}/give")
    press(page, "Give the key")
    message(page, "there is no such key")
    expect(page.locator("dialog")).to_have_count(0)
    expect(page.get_by_text("This account has no keys yet.")).to_be_visible()


def test_a_revoke_whose_answer_is_lost(site, signed_in, watch, hold):
    accounts = site.store.accounts
    accounts.create_key("same", "anna")
    [key] = accounts.keys("anna")
    page = signed_in("admin", "#/users/anna")
    path = f"{API}/users/anna/keys/{key.id}"
    held = hold(page, path, "DELETE")
    watch.expect(0, path)
    press(page, "Revoke same")
    answer(page, ["same"], "Revoke")
    held.lose()
    message(page, "may have been revoked all the same")
    expect(page.get_by_text("This account has no keys yet.")).to_be_visible()


def make_an_admin(page):
    page.get_by_label("Admin", exact=True).check()
    press(page, "Save")


def revoke_same(page):
    press(page, "Revoke same")
    answer(page, ["same"], "Revoke")


def open_give(page):
    press(page, "Give same to another account")


def give_same(page):
    open_give(page)
    press(page, "Give the key")


@pytest.mark.parametrize(
    ("method", "path", "start"),
    [
        ("PATCH", "/users/anna", make_an_admin),
        ("DELETE", "/users/anna/keys/{key}", revoke_same),
        ("GET", "/users", open_give),
        ("POST", "/users/anna/keys/{key}/give", give_same),
    ],
    ids=["change", "revoke", "list to give", "give"],
)
def test_a_late_answer_changes_nothing_in_another_view(site, signed_in, hold, method, path, start):
    accounts = site.store.accounts
    accounts.create_key("same", "anna")
    page = signed_in("admin", "#/users/anna")
    expect(page.get_by_role("button", name="Give same")).to_be_visible()
    held = hold(page, API + path.format(key=accounts.keys("anna")[0].id), method)
    start(page)
    held.wait()
    page.evaluate("location.hash = '#/account'")  # also from under a dialog
    expect(heading(page, "Account")).to_be_focused()
    sent = requests(page)
    held.release()
    ask(page)  # a whole request, so the page has long acted on the answer
    assert page.get_by_role("status").inner_text() == ""  # a message would go by itself later
    expect(page.locator("dialog")).to_have_count(0)
    expect(heading(page, "Account")).to_be_focused()
    assert [url for url in sent if not url.endswith(SESSION)] == []


def test_an_account_that_loads_after_its_view_has_gone(signed_in, hold):
    page = signed_in("admin", "#/account")
    expect(heading(page, "Account")).to_be_visible()
    held = hold(page, API + "/users", "GET")
    page.evaluate("location.hash = '#/users/anna'")
    held.wait()
    page.evaluate("location.hash = '#/account'")
    expect(heading(page, "Account")).to_be_focused()
    expect(page.get_by_role("button", name="Revoke laptop")).to_be_visible()
    sent = requests(page)
    held.release()
    ask(page)  # a whole request, so the page has long acted on the answer
    assert [url for url in sent if not url.endswith(SESSION)] == []


def test_overlapping_changes_are_sent_one_after_the_other(site, signed_in, hold):
    """So that an older answer does not show the account as it was before the newer one."""
    page = signed_in("admin", "#/users/anna")
    page.get_by_label("Admin", exact=True).check()
    held = hold(page, API + "/users/anna", "PATCH")
    sent = []
    page.on("request", lambda request: sent.append(request.method))
    press(page, "Save")
    held.wait()
    press(page, "Disable the account")
    answer(page, ["Disable anna?"], "Disable it")
    page.evaluate("new Promise(done => setTimeout(done))")
    assert sent.count("PATCH") == 1
    held.release()
    message(page, "anna is disabled.")
    expect(page.get_by_role("button", name="Enable the account")).to_be_focused()
    expect(page.locator("main p").filter(has_text="made on")).to_contain_text("Admin, made on")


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
    with page.expect_response("**/api/v1/users"):
        press(page, "Load the account again")
    expect(page.get_by_role("button", name="Load the account again")).to_be_focused()
    page.unroute("**/api/v1/users")
    press(page, "Load the account again")
    expect(page.get_by_label("example", exact=True)).to_be_checked()
    expect(heading(page, "anna")).to_be_focused()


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

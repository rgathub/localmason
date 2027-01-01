"""Signing in and out, and the first password."""

import re

import pytest
from conftest import PASSWORDS, SESSION, TOKEN
from playwright.sync_api import expect
from test_engine import until

from localmason.server import signin
from localmason.server.accounts import Role

pytestmark = pytest.mark.browser

WRONG = "the name or the password is wrong"
SIGNED_OUT = "You were signed out."
NEW = "correct horse battery"


def sign_in(page, name="admin", password=None, remember=False):
    page.get_by_label("Name").fill(name)
    page.get_by_label("Password").fill(password or PASSWORDS[name])
    if remember:
        page.get_by_label("Remember on this device").check()
    page.get_by_role("button", name="Sign in").click()


def heading(page, text):
    return page.get_by_role("heading", name=text, exact=True)


def stored(page):
    return page.evaluate(
        "name => [sessionStorage.getItem(name), localStorage.getItem(name)]", TOKEN
    )


def ask(page, path="/session"):
    """Any request of the page, as its views make them."""
    page.evaluate(
        "path => import('/page/api.js').then(api => api.call('GET', path)).catch(() => 0)", path
    )


def test_the_default_admin_has_to_choose_a_password(start_site, page, new_page, watch):
    site = start_site(lambda accounts: accounts.create_default_admin())
    page.goto(site.url)
    sign_in(page, "admin", "localmason")
    expect(heading(page, "Choose a password")).to_be_visible()
    expect(page.get_by_role("navigation")).to_be_hidden()
    expect(page.locator("input:visible")).to_have_count(2)  # it was typed just now

    for address in ("", "#/users"):
        page.goto(f"{site.url}/{address}")
        page.reload()
        expect(heading(page, "Choose a password")).to_be_visible()
        expect(page.get_by_role("navigation")).to_be_hidden()
        expect(page.get_by_role("heading")).to_have_count(1)
    page.goto(f"{site.url}/#/")
    page.reload()

    page.get_by_label("The password you signed in with").fill("localmason")
    page.get_by_label("New password", exact=True).fill("x" * 12)
    page.get_by_label("New password again").fill("x" * 12)
    page.get_by_role("button", name="Save the password").click()
    expect(heading(page, "Builds")).to_be_visible()

    other = new_page()
    other.goto(site.url)
    watch.expect(401, SESSION)
    sign_in(other, "admin", "localmason")
    expect(other.get_by_role("alert")).to_have_text(WRONG)
    sign_in(other, "admin", "x" * 12)
    expect(heading(other, "Builds")).to_be_visible()


def test_the_first_password_without_a_reload(start_site, page):
    site = start_site(lambda accounts: accounts.create_default_admin())
    page.goto(site.url)
    page.get_by_label("Name").fill(" Admin ")  # as a phone may write it
    page.get_by_label("Password").fill("localmason")
    page.keyboard.press("Enter")
    expect(page.get_by_label("New password", exact=True)).to_be_focused()
    page.keyboard.type(NEW)
    page.keyboard.press("Tab")
    page.keyboard.type(NEW)
    page.keyboard.press("Enter")
    expect(heading(page, "Builds")).to_be_visible()


def test_the_first_password_is_answered_after_signing_out(start_site, page, watch, hold):
    site = start_site(lambda accounts: accounts.create_default_admin())
    page.goto(site.url)
    sign_in(page, "admin", "localmason")
    held = hold(page, f"{SESSION}/password")
    page.get_by_label("New password", exact=True).fill(NEW)
    page.get_by_label("New password again").fill(NEW)
    page.get_by_role("button", name="Save the password").click()
    held.wait()
    watch.expect(401, SESSION)
    page.get_by_role("button", name="Sign out").click()
    expect(heading(page, "Sign in")).to_be_visible()
    held.release()
    until(lambda: not site.store.accounts._db.rows("SELECT * FROM sessions"))
    assert stored(page) == [None, None]
    expect(heading(page, "Sign in")).to_be_visible()


def test_the_focus_after_signing_in(start_site, page):
    site = start_site(lambda accounts: accounts.create_user("dora", Role.ADMIN, password="first"))
    page.goto(site.url)
    sign_in(page, "dora", "first")
    page.get_by_label("New password", exact=True).fill(NEW)
    page.get_by_label("New password again").fill(NEW)
    page.keyboard.press("Enter")
    expect(heading(page, "Builds")).to_be_focused()
    page.get_by_role("link", name="Account").click()
    page.get_by_role("button", name="Sign out").click()
    expect(heading(page, "Sign in")).to_be_visible()
    sign_in(page, "dora", NEW)
    expect(heading(page, "Builds")).to_be_focused()


def test_a_wrong_password(site, page, watch):
    page.goto(site.url)
    watch.expect(401, SESSION)
    sign_in(page, "anna", "wrong")
    expect(page.get_by_role("alert")).to_have_text(WRONG)
    expect(page.get_by_label("Name")).to_have_value("anna")
    expect(page.get_by_label("Password")).to_have_value("")
    expect(page.get_by_label("Name")).to_have_attribute("spellcheck", "false")
    expect(page.get_by_label("Password")).to_be_focused()


def test_nothing_is_sent_without_a_name_and_a_password(site, page):
    sent = []
    page.on("request", lambda request: sent.append(request.url))
    page.goto(site.url)
    button = page.get_by_role("button", name="Sign in")
    button.click()
    expect(page.get_by_label("Name")).to_be_focused()
    expect(page.get_by_text("Type your name.")).to_be_visible()
    page.get_by_label("Name").fill("anna")
    button.click()
    expect(page.get_by_label("Password")).to_be_focused()
    expect(page.get_by_text("Type your name.")).to_be_hidden()
    assert not [url for url in sent if "/api/" in url]


def test_too_many_wrong_passwords(site, page, watch, monkeypatch):
    monkeypatch.setattr(signin, "FREE_TRIES", 0)  # so the first wrong one means 2 seconds
    page.goto(site.url)
    watch.expect(401, SESSION)
    watch.expect(429, SESSION)
    sign_in(page, "anna", "wrong")
    expect(page.get_by_role("alert")).to_have_text(WRONG)
    sign_in(page, "anna")
    expect(page.get_by_role("alert")).to_contain_text("too many wrong passwords: try again in")
    button = page.get_by_role("button")
    expect(button).to_have_text(re.compile(r"Sign in \(wait \d+ s\)"))
    expect(button).to_be_disabled()
    expect(button).to_have_text("Sign in")
    expect(button).to_be_enabled()
    expect(page.get_by_role("alert")).to_have_count(0)
    button.click()  # the password is still there
    expect(heading(page, "Builds")).to_be_visible()


def test_remember(site, new_page):
    for remember in (False, True):
        first = new_page()
        first.goto(site.url)
        sign_in(first, "anna", remember=remember)
        expect(heading(first, "Builds")).to_be_visible()
        first.reload()
        expect(heading(first, "Builds")).to_be_visible()

        second = new_page(storage_state=first.context.storage_state())
        second.goto(site.url)
        expect(heading(second, "Builds" if remember else "Sign in")).to_be_visible()


def test_sign_out(site, page):
    page.goto(f"{site.url}/#/account")
    sign_in(page, "anna", remember=True)
    expect(heading(page, "Account")).to_be_visible()
    token = stored(page)[1]
    assert site.store.accounts.identify(token).user == "anna"
    page.get_by_role("button", name="Sign out").click()
    expect(heading(page, "Sign in")).to_be_visible()
    assert stored(page) == [None, None]
    until(lambda: site.store.accounts.identify(token) is None)  # the form does not wait for it
    expect(page.get_by_text("You were signed out.")).to_be_hidden()
    sign_in(page, "admin")  # who may be somebody else, so not where the other one was
    expect(heading(page, "Builds")).to_be_visible()


def test_sign_out_while_the_server_is_away(signed_in):
    page = signed_in("anna", "#/account")
    page.route("**/api/**", lambda route: route.fulfill(status=200, body="{"))
    page.get_by_role("button", name="Sign out").click()
    expect(heading(page, "Sign in")).to_be_visible()
    expect(page.get_by_text("The server did not confirm it")).to_be_visible()
    assert stored(page) == [None, None]


@pytest.mark.parametrize("next_one", [None, "admin"])
def test_sign_out_is_shown_at_once(signed_in, watch, hold, next_one):
    page = signed_in("anna", "#/account")
    held = hold(page, SESSION, "DELETE")
    watch.expect(0, SESSION)
    page.get_by_role("button", name="Sign out").click()
    name = page.get_by_label("Name")
    name.fill("adm")  # which the warning must not undo
    held.wait()
    if next_one:
        sign_in(page, next_one)
        expect(heading(page, "Builds")).to_be_visible()
    held.lose()
    if next_one:
        expect(heading(page, "Builds")).to_be_visible()
        expect(page.get_by_text("The server did not confirm it")).to_have_count(0)
    else:
        expect(page.get_by_role("alert")).to_contain_text("The server did not confirm it")
        expect(name).to_have_value("adm")


def test_a_refresh_that_is_answered_after_signing_out(signed_in, hold):
    page = signed_in("admin", "#/account")
    expect(heading(page, "Account")).to_be_visible()
    held = hold(page, SESSION, "GET")
    page.evaluate("() => { import('/page/app.js').then(app => app.refresh()).catch(() => 0) }")
    held.wait()
    page.get_by_role("button", name="Sign out").click()
    expect(heading(page, "Sign in")).to_be_visible()
    sign_in(page, "anna")
    expect(heading(page, "Builds")).to_be_visible()
    held.release()
    expect(page.get_by_role("navigation").get_by_role("link")).to_have_text(["Builds", "Account"])


@pytest.mark.parametrize("how", ["request", "reload"])
def test_a_sign_in_that_ends(site, signed_in, watch, how):
    page = signed_in("anna", "#/builds/1")
    for status in (404, 401):  # there is no such build, and it is asked for on its own as well
        watch.expect(status, "/api/v1/builds/1")
    expect(heading(page, "Build 1")).to_be_visible()
    watch.expect(401, SESSION)
    accounts = site.store.accounts
    accounts.sign_out(accounts.identify(stored(page)[0]))
    page.reload() if how == "reload" else ask(page)
    expect(heading(page, "Sign in")).to_be_visible()
    expect(page.get_by_role("alert")).to_have_text(SIGNED_OUT)
    assert page.url.endswith("#/builds/1")
    sign_in(page, "anna")
    expect(heading(page, "Build 1")).to_be_visible()
    assert page.url.endswith("#/builds/1")


def test_the_page_says_that_it_is_not_encrypted(site, page):
    page.goto(site.url)
    expect(page.get_by_text("not encrypted")).to_contain_text("use nowhere else")


def test_the_server_is_away_at_the_start(site, signed_in):
    page = signed_in("anna", "#/account")
    page.route(f"**{SESSION}", lambda route: route.fulfill(status=200, body="{"))
    page.reload()
    expect(page.get_by_text("The server does not answer. Trying again…")).to_be_visible()
    page.unroute(f"**{SESSION}")
    expect(heading(page, "Account")).to_be_visible()


def test_the_start_waits_as_long_as_the_server_wants(signed_in, watch):
    page = signed_in("anna", "#/account")
    expect(heading(page, "Account")).to_be_visible()
    watch.expect(503, SESSION)
    asked = []

    def refuse(route):
        asked.append(route)
        headers = {"Retry-After": "7"}
        route.fulfill(status=503, json={"error": "the server is stopping"}, headers=headers)

    page.clock.install()
    page.route(f"**{SESSION}", refuse)
    page.reload()
    expect(page.get_by_text("the server is stopping. Trying again…")).to_be_visible()
    page.clock.run_for(6000)
    assert len(asked) == 1
    page.unroute(f"**{SESSION}")
    page.clock.run_for(2000)
    expect(heading(page, "Account")).to_be_visible()


def test_addresses_and_menu(signed_in):
    page = signed_in("anna", "#/nowhere")
    expect(heading(page, "Builds")).to_be_visible()
    assert page.url.endswith("#/")
    menu = page.get_by_role("navigation").get_by_role("link")
    expect(menu).to_have_text(["Builds", "Account"])
    for address in ("#/users", "#/users/anna", "#/builds/x", "#/%"):
        page.goto(page.url.partition("#")[0] + address)
        expect(heading(page, "Builds")).to_be_visible()
        assert page.url.endswith("#/")
    menu.get_by_text("Account").click()
    expect(heading(page, "Account")).to_be_focused()
    expect(page).to_have_title("Account – LocalMason")
    expect(page.get_by_role("link", name="Account")).to_have_attribute("aria-current", "page")

    admin = signed_in("admin", "#/users/anna")
    expect(heading(admin, "anna")).to_be_visible()
    expect(admin.get_by_role("navigation").get_by_role("link")).to_have_text(
        ["Builds", "Users", "Account"]
    )


def test_problems_in_a_page_are_seen(signed_in, watch):
    """What the other tests rely on."""
    page = signed_in("anna")
    expect(heading(page, "Builds")).to_be_visible()
    assert watch.problems == []
    page.evaluate("document.body.setAttribute('style', 'color: red')")
    page.evaluate("setTimeout(() => { throw new Error('broken') })")
    page.evaluate("fetch('/nothing')")
    page.evaluate("0")
    policy, broken, missing = watch.problems
    watch.problems.clear()
    assert "Content Security Policy" in policy
    assert "broken" in broken
    assert "401" in missing

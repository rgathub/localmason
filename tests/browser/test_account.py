"""The Account page: one's password and keys."""

import re

import pytest
from conftest import PASSWORDS, SESSION, TOKEN
from playwright.sync_api import expect
from test_engine import until
from test_page_signin import NEW, SIGNED_OUT, WRONG, ask, heading, sign_in, stored

pytestmark = pytest.mark.browser

CHANGE = f"{SESSION}/password"
CHANGED = "The password is changed."


def change(page, old, new, again=None):
    page.get_by_label("Old password").fill(old)
    page.get_by_label("New password", exact=True).fill(new)
    page.get_by_label("New password again").fill(new if again is None else again)
    page.get_by_role("button", name="Change the password").click()


def test_change_the_password(site, signed_in, new_page, watch):
    page, other = signed_in("anna", "#/account"), signed_in("anna")
    expect(heading(other, "Builds")).to_be_visible()
    change(page, PASSWORDS["anna"], NEW)
    expect(page.get_by_role("status")).to_contain_text(CHANGED)
    expect(page.get_by_label("Old password")).to_have_value("")
    page.reload()
    expect(heading(page, "Account")).to_be_visible()

    watch.expect(401, SESSION)
    watch.expect(401, "/api/v1/queue")  # which the list of builds asks for by itself
    ask(other)
    expect(other.get_by_text("You were signed out.")).to_be_visible()
    sign_in(other, "anna", PASSWORDS["anna"])
    expect(other.get_by_role("alert")).to_have_text([SIGNED_OUT, WRONG])
    sign_in(other, "anna", NEW)
    expect(heading(other, "Builds")).to_be_visible()


def sessions(site):
    return site.store.accounts._db.rows("SELECT * FROM sessions")


@pytest.mark.parametrize("next_one", [None, "admin"])
def test_a_change_that_is_answered_after_signing_out(site, signed_in, watch, hold, next_one):
    page = signed_in("anna", "#/account")
    held = hold(page, CHANGE)
    change(page, PASSWORDS["anna"], NEW)
    held.wait()
    watch.expect(401, SESSION)  # the change has ended the sign-in
    page.get_by_role("button", name="Sign out").click()
    expect(heading(page, "Sign in")).to_be_visible()
    if next_one:
        sign_in(page, next_one)
        expect(heading(page, "Builds")).to_be_visible()
    before = stored(page)
    held.release()
    until(lambda: len(sessions(site)) == (1 if next_one else 0))  # the late one is ended
    assert stored(page) == before
    expect(heading(page, "Builds" if next_one else "Sign in")).to_be_visible()
    assert page.get_by_role("status").inner_text() == ""  # a message would go by itself later
    page.reload()
    expect(heading(page, "Builds" if next_one else "Sign in")).to_be_visible()


def test_a_change_whose_answer_is_lost(signed_in, watch, hold):
    page = signed_in("anna", "#/account")
    held = hold(page, CHANGE)
    watch.expect(0, CHANGE)
    watch.expect(401, CHANGE)
    watch.expect(401, SESSION)
    change(page, PASSWORDS["anna"], NEW)
    held.lose()
    maybe = re.compile("does not answer. Your password may have been changed.*with the new one")
    expect(page.get_by_role("alert")).to_have_text(maybe)
    page.get_by_role("button", name="Change the password").click()
    expect(heading(page, "Sign in")).to_be_visible()
    expect(page.get_by_role("alert")).to_have_text(maybe)
    sign_in(page, "anna")
    expect(page.get_by_role("alert")).to_have_text([maybe, WRONG])
    sign_in(page, "anna", NEW)
    expect(heading(page, "Account")).to_be_visible()


def test_a_lost_answer_is_forgotten_once_the_sign_in_still_works(site, signed_in, watch):
    page = signed_in("anna", "#/account")
    watch.expect(0, CHANGE)
    page.route(f"**{CHANGE}", lambda route: route.abort())  # it never reached the server
    change(page, PASSWORDS["anna"], NEW)
    expect(page.get_by_role("alert")).to_contain_text("may have been changed")
    with page.expect_response(f"**{SESSION}"):
        ask(page)
    watch.expect(401, SESSION)
    site.store.accounts.reset_password("anna")
    ask(page)
    expect(heading(page, "Sign in")).to_be_visible()
    expect(page.get_by_role("alert")).to_have_text(SIGNED_OUT)


def test_a_change_does_not_undo_the_sign_out_of_another_tab(site, page, watch, hold):
    page.goto(f"{site.url}/#/account")
    sign_in(page, "anna", remember=True)
    expect(heading(page, "Account")).to_be_visible()
    other = page.context.new_page()
    watch.follow(other)
    other.goto(f"{site.url}/#/account")
    expect(heading(other, "Account")).to_be_visible()
    held = hold(page, CHANGE)
    change(page, PASSWORDS["anna"], NEW)
    held.wait()
    watch.expect(401, SESSION)  # the change has ended the sign-in that is signed out
    other.get_by_role("button", name="Sign out").click()
    expect(heading(other, "Sign in")).to_be_visible()
    held.release()
    expect(heading(page, "Sign in")).to_be_visible()
    expect(page.get_by_role("alert")).to_have_text(SIGNED_OUT)
    assert stored(page) == [None, None]
    until(lambda: not sessions(site))


def test_signing_out_ends_the_other_tabs_as_well(site, page, signed_in, watch):
    page.goto(f"{site.url}/#/account")
    sign_in(page, "anna", remember=True)
    expect(heading(page, "Account")).to_be_visible()
    other = page.context.new_page()
    watch.follow(other)
    other.goto(f"{site.url}/#/account")
    expect(heading(other, "Account")).to_be_visible()
    alone = page.context.new_page()  # with a sign-in of its own, which is not remembered
    watch.follow(alone)
    token, _ = site.store.accounts.sign_in("admin", PASSWORDS["admin"], False)
    alone.add_init_script(f"sessionStorage.setItem('{TOKEN}', '{token}')")
    alone.goto(f"{site.url}/#/account")
    expect(heading(alone, "Account")).to_be_visible()
    page.get_by_role("button", name="Sign out").click()
    expect(heading(page, "Sign in")).to_be_visible()
    expect(heading(other, "Sign in")).to_be_visible()
    expect(other.get_by_role("alert")).to_have_text(SIGNED_OUT)
    expect(heading(alone, "Account")).to_be_visible()


@pytest.mark.parametrize("encrypted", [False, True])
def test_a_new_key_with_https(site, page, encrypted):
    """As behind a proxy, which the test stands in for."""
    address = "https://build.test" if encrypted else site.url

    def forward(route):
        path = route.request.url.removeprefix(address)
        route.fulfill(response=route.fetch(url=site.url + path))

    page.route("https://build.test/**", forward)
    page.goto(f"{address}/#/account")
    sign_in(page, "anna")
    page.get_by_label("Name of the new key").fill("laptop")
    page.get_by_role("button", name="Make the key").click()
    dialog = page.get_by_role("dialog")
    expect(dialog.get_by_label("PowerShell lines")).to_have_value(re.compile(address))
    note = dialog.get_by_text("has to be the http address of the server")
    expect(note).to_have_count(1 if encrypted else 0)


def test_a_message_goes_with_the_sign_in(signed_in):
    page = signed_in("anna", "#/account")
    change(page, PASSWORDS["anna"], NEW)
    expect(page.get_by_role("status")).to_contain_text(CHANGED)
    page.get_by_role("button", name="Sign out").click()
    expect(heading(page, "Sign in")).to_be_visible()
    expect(page.get_by_role("status")).to_have_text("")


def test_the_keys_cannot_be_loaded(signed_in):
    page = signed_in("anna", "#/")
    expect(heading(page, "Builds")).to_be_visible()
    page.route("**/api/v1/keys", lambda route: route.fulfill(status=200, body="{"))
    page.get_by_role("link", name="Account").click()
    again = page.get_by_role("button", name="Load the keys again")
    expect(again).to_be_visible()
    page.unroute("**/api/v1/keys")
    again.click()
    expect(page.get_by_text("You have no keys yet.")).to_be_visible()
    expect(heading(page, "Keys")).to_be_focused()


def test_a_request_during_the_change_does_not_sign_out(signed_in, watch):
    """It is sent with the old sign-in, and answered after that has ended."""
    page = signed_in("anna", "#/account")
    expect(heading(page, "Account")).to_be_visible()
    watch.expect(401, "/api/v1/queue")
    held = []
    page.route("**/api/v1/queue", lambda route: route.continue_() if held else held.append(route))
    page.evaluate(
        "() => { import('/page/api.js').then(api => api.call('GET', '/queue'))"
        ".then(queue => { document.title = JSON.stringify(queue) }) }"
    )
    with page.expect_response(f"**{CHANGE}"):
        change(page, PASSWORDS["anna"], NEW)
    expect(page.get_by_role("status")).to_contain_text(CHANGED)
    held[0].continue_()
    expect(page).to_have_title(re.compile("running"))
    expect(heading(page, "Account")).to_be_visible()


def test_a_new_password_that_does_not_fit(site, signed_in, watch):
    page = signed_in("anna", "#/account")
    sent = []
    page.on("request", lambda request: sent.append(request.url))
    new = page.get_by_label("New password", exact=True)
    again = page.get_by_label("New password again")

    change(page, PASSWORDS["anna"], "x" * 11)
    expect(new).to_be_focused()
    expect(new).to_have_accessible_description(re.compile("At least 12 characters"))
    expect(new).to_have_attribute("aria-invalid", "true")
    change(page, PASSWORDS["anna"], NEW, NEW + "x")
    expect(new).not_to_have_attribute("aria-invalid", "true")
    expect(again).to_be_focused()
    expect(again).to_have_accessible_description("This is not the same as above.")
    assert not [url for url in sent if url.endswith(CHANGE)]

    watch.expect(401, CHANGE)
    change(page, "wrong", NEW)
    expect(page.get_by_role("alert").filter(has_text=WRONG)).to_be_visible()
    expect(page.get_by_label("Old password")).to_be_focused()
    page.reload()
    expect(heading(page, "Account")).to_be_visible()


def test_the_sign_in_ends_while_the_form_is_open(site, signed_in, watch):
    page = signed_in("anna", "#/account")
    expect(heading(page, "Account")).to_be_visible()
    site.store.accounts.reset_password("anna")
    watch.expect(401, CHANGE)
    change(page, PASSWORDS["anna"], NEW)
    expect(heading(page, "Sign in")).to_be_visible()
    expect(page.get_by_text("You were signed out.")).to_be_visible()


def test_make_and_revoke_a_key(site, signed_in):
    page = signed_in("anna", "#/account")
    expect(page.get_by_text("You have no keys yet.")).to_be_visible()
    page.get_by_label("Name of the new key").fill("main-pc")
    page.get_by_role("button", name="Make the key").click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_be_visible()
    key = dialog.get_by_label("Key", exact=True).input_value()
    assert site.store.accounts.identify(key).user == "anna"
    lines = dialog.get_by_label("PowerShell lines").input_value()
    assert lines.splitlines() == [
        f'[Environment]::SetEnvironmentVariable("LOCALMASON_URL", "{site.url}", "User")',
        f'[Environment]::SetEnvironmentVariable("LOCALMASON_KEY", "{key}", "User")',
    ]
    expect(dialog.get_by_label("Key", exact=True)).to_be_focused()
    assert page.evaluate("document.activeElement.selectionEnd") == len(key)
    buttons = dialog.locator(".copied button")
    expect(buttons).to_have_text(["Copy", "Copy"])
    for button in buttons.all():
        button.click()
        expect(button).to_have_text("Copied")
    dialog.get_by_role("button", name="Close").click()
    expect(page.locator("dialog")).to_have_count(0)
    assert key not in page.content()
    assert not page.evaluate(
        "key => [...document.querySelectorAll('input, textarea')]"
        ".some(field => field.value.includes(key))",
        key,
    )

    row = page.get_by_role("row").filter(has_text="main-pc")
    expect(row.get_by_role("cell").nth(2)).to_have_text("never")
    revoke = row.get_by_role("button", name="Revoke main-pc")
    revoke.click()
    expect(page.get_by_role("dialog")).to_contain_text("main-pc")
    page.get_by_role("dialog").get_by_role("button", name="No").click()
    expect(revoke).to_be_focused()
    assert len(site.store.accounts.keys("anna")) == 1
    revoke.click()
    page.get_by_role("dialog").get_by_role("button", name="Revoke").click()
    expect(row).to_have_count(0)
    expect(page.get_by_text("You have no keys yet.")).to_be_visible()
    expect(page.get_by_role("status")).to_contain_text("The key main-pc is revoked.")
    assert site.store.accounts.identify(key) is None


def make_key(page, name):
    page.get_by_label("Name of the new key").fill(name)
    page.get_by_role("button", name="Make the key").click()


@pytest.mark.parametrize("next_one", [None, "admin", "anna"])
def test_a_key_that_is_answered_after_signing_out(signed_in, hold, next_one):
    page = signed_in("anna", "#/account")
    held = hold(page, "/api/v1/keys")
    make_key(page, "main-pc")
    held.wait()
    page.get_by_role("button", name="Sign out").click()
    expect(heading(page, "Sign in")).to_be_visible()
    if next_one:
        sign_in(page, next_one)
        expect(heading(page, "Builds")).to_be_visible()
    held.release()
    expect(page.locator("dialog")).to_have_count(0)
    expect(heading(page, "Builds" if next_one else "Sign in")).to_be_visible()


def test_a_key_whose_answer_is_lost(signed_in, watch, hold):
    page = signed_in("anna", "#/account")
    expect(page.get_by_text("You have no keys yet.")).to_be_visible()
    held = hold(page, "/api/v1/keys")
    watch.expect(0, "/api/v1/keys")
    make_key(page, "main-pc")
    held.lose()
    expect(page.get_by_role("alert")).to_contain_text("The key may have been made")
    expect(page.get_by_role("button", name="Revoke main-pc")).to_be_visible()


def test_an_older_list_does_not_replace_a_newer_one(signed_in, hold):
    page = signed_in("anna", "#/account")
    expect(page.get_by_text("You have no keys yet.")).to_be_visible()
    held = hold(page, "/api/v1/keys", "GET")
    make_key(page, "one")
    held.wait()
    page.get_by_role("dialog").get_by_role("button", name="Close").click()
    make_key(page, "two")
    page.get_by_role("dialog").get_by_role("button", name="Close").click()
    expect(page.get_by_role("row")).to_have_count(3)
    held.release()
    expect(page.get_by_role("row")).to_have_count(3)


def test_a_key_that_the_server_refuses(signed_in, watch):
    page = signed_in("anna", "#/account")
    watch.expect(422, "/api/v1/keys")
    page.get_by_label("Name of the new key").fill("<b>mine</b>")
    page.get_by_role("button", name="Make the key").click()
    expect(page.get_by_role("alert").filter(has_text="a key name is up to 64")).to_be_visible()
    expect(page.get_by_role("dialog")).to_have_count(0)


def test_a_key_that_is_already_gone(site, signed_in, watch):
    accounts = site.store.accounts
    accounts.create_key("old", "anna")
    page = signed_in("anna", "#/account")
    page.get_by_role("button", name="Revoke old").click()
    [key] = accounts.keys("anna")
    accounts.revoke_key(key.id, "anna")
    watch.expect(404, f"/api/v1/keys/{key.id}")
    page.get_by_role("dialog").get_by_role("button", name="Revoke").click()
    expect(page.get_by_role("status")).to_contain_text("there is no such key")
    expect(page.get_by_text("You have no keys yet.")).to_be_visible()


def test_the_sign_in_ends_while_a_question_is_open(site, signed_in, watch):
    accounts = site.store.accounts
    accounts.create_key("old", "anna")
    page = signed_in("anna", "#/account")
    page.get_by_role("button", name="Revoke old").click()
    watch.expect(401, SESSION)
    accounts.reset_password("anna")
    ask(page)
    expect(page.get_by_role("dialog")).to_have_count(0)
    expect(page.get_by_label("Name")).to_be_focused()


def test_keyboard_only(site, page):
    def tab_to(target):
        for _ in range(20):
            if target.evaluate("element => element === document.activeElement"):
                return
            page.keyboard.press("Tab")
        raise AssertionError(f"Tab does not lead to {target}")

    page.goto(site.url)
    tab_to(page.get_by_label("Name"))
    page.keyboard.type("anna")
    tab_to(page.get_by_label("Password"))
    page.keyboard.type(PASSWORDS["anna"])
    page.keyboard.press("Enter")
    expect(heading(page, "Builds")).to_be_visible()
    tab_to(page.get_by_role("link", name="Account"))
    page.keyboard.press("Enter")
    expect(heading(page, "Account")).to_be_focused()
    for label, text in (
        ("Old password", PASSWORDS["anna"]),
        ("New password", NEW),
        ("New password again", NEW),
    ):
        tab_to(page.get_by_label(label, exact=True))
        page.keyboard.type(text)
    tab_to(page.get_by_role("button", name="Change the password"))
    page.keyboard.press("Enter")
    expect(page.get_by_role("status")).to_contain_text(CHANGED)


@pytest.mark.parametrize("width", [375, 1280])
def test_the_account_page_fits(site, signed_in, width):
    site.store.accounts.create_key("k" * 64, "anna")
    page = signed_in("anna", "#/account", viewport={"width": width, "height": 800})
    expect(page.get_by_role("row")).to_have_count(2)
    expect(page.get_by_role("cell")).to_have_count(4)
    assert page.evaluate("document.documentElement.scrollWidth") <= width

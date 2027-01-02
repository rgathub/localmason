"""The Storage page: package caches and images, and what an admin may clear or delete there."""

import re
from dataclasses import replace

import pytest
from conftest import account_is_shown, two_accounts
from playwright.sync_api import expect
from test_builds import fits, look, sent
from test_engine import until
from test_page_signin import heading
from test_storage import image, package_of, store_of

from localmason.server.accounts import Role
from localmason.server.config import GIB

pytestmark = pytest.mark.browser

STORAGE = "/api/v1/storage"
NASTY = "<img src=x onerror=alert(1)>"
OWN = image(1, "server", names=("localmason:2",), created=5)
FREE = replace(image(2, names=("localmason-old:1",), created=1), size=3 * GIB // 2)
NAMELESS = replace(image(3, names=(), created=2), size=300 * 1024**2)
SHARED = "the package cache that all projects share"


def full(server):
    """Something of each kind."""
    server.limits(packages_limit=50 * GIB)
    package_of(server)
    package_of(server, "gone")
    store_of(server)
    images(server, OWN, NAMELESS, FREE)


def images(server, *found, **fields):
    server.runner.image_list = replace(server.runner.image_list, images=found, own=OWN.id, **fields)


@pytest.fixture
def site(start_site):
    return start_site(two_accounts, full)


@pytest.fixture
def measured(site):
    """The server, once it knows how large the caches are."""
    until(lambda: site.engine.packages().size)
    until(lambda: all(cache.size for cache in site.engine.caches()))
    return site


def line(page, name):
    """The row of a cache or an image."""
    return page.get_by_role("row").filter(has_text=name)


def press(page, name):
    page.get_by_role("button", name=name, exact=True).click()


def answer(page, question, button):
    """Answer a question that has to contain all these texts."""
    dialog = page.get_by_role("dialog")
    for text in question:
        expect(dialog).to_contain_text(text)
    dialog.get_by_role("button", name=button, exact=True).click()
    expect(dialog).to_have_count(0)


def message(page, text):
    expect(page.get_by_role("status")).to_contain_text(text)


def test_what_there_is(measured, signed_in):
    page = signed_in("admin", timezone_id="UTC")
    page.get_by_role("link", name="Storage").click()
    expect(heading(page, "Storage")).to_be_focused()
    expect(page.get_by_role("link", name="Storage")).to_have_attribute("aria-current", "page")
    expect(line(page, "example")).to_contain_text(re.compile(r"\d KB"))
    expect(line(page, "example")).not_to_contain_text("configuration", use_inner_text=True)
    expect(line(page, "gone")).to_contain_text("no longer in the configuration")
    expect(page.get_by_text(re.compile(r"\d KB of at most 50 GB"))).to_be_visible()
    table = page.get_by_role("table", name="Images")
    expect(table.get_by_role("row")).to_have_count(4)
    expect(line(page, "localmason:2")).to_contain_text("kept: the server runs it")
    expect(line(page, "localmason:2").get_by_role("button")).to_have_count(0)
    expect(line(page, "localmason-old:1")).to_contain_text("1.5 GB")
    expect(line(page, "localmason-old:1")).to_contain_text("2 Jan 2027")
    expect(line(page, "localmason-old:1")).to_contain_text("can be deleted")
    expect(line(page, "no name")).to_contain_text(NAMELESS.id[7:19])


def test_the_page_warns(signed_in):
    page = signed_in("admin", "#/storage")
    for text in (
        "just built",
        "older configuration",
        "without a name",
        "orphan",
        "Nothing else of Docker is touched",
    ):
        expect(page.get_by_text(re.compile(text))).to_be_visible()


def test_a_user_sees_no_storage(signed_in):
    page = signed_in("anna", "#/account")
    asked = sent(page, "GET")
    expect(page.get_by_role("link", name="Storage")).to_have_count(0)
    page.evaluate("location.hash = '#/storage'")
    expect(heading(page, "Builds")).to_be_visible()
    assert page.url.endswith("#/")
    expect(page.get_by_text("No build has ended yet.")).to_be_visible()
    assert STORAGE not in asked


def test_an_admin_who_became_a_user(site, signed_in, watch):
    site.store.accounts.create_user("boss", Role.ADMIN)
    page = signed_in("admin", "#/storage")
    expect(line(page, "example")).to_be_visible()
    site.store.accounts.change_user("admin", role=Role.USER, projects=["example"])
    watch.expect(403, STORAGE)
    look(page)
    expect(heading(page, "Builds")).to_be_visible()
    expect(page.get_by_role("link", name="Storage")).to_have_count(0)


def test_clear_the_cache_of_a_project(measured, signed_in):
    page = signed_in("admin", "#/storage")
    expect(line(page, "example")).to_contain_text("KB")
    asked = sent(page, "DELETE")
    button = "Clear the package cache of example"
    press(page, button)
    answer(page, ["the package cache of example", "KB"], "No")
    expect(page.get_by_role("button", name=button)).to_be_focused()
    assert asked == []
    press(page, button)
    answer(page, ["the package cache of example"], "Clear it")
    message(page, "The package cache of example is cleared")
    expect(line(page, "example")).to_have_count(0)
    expect(heading(page, "Package caches of projects")).to_be_focused()
    expect(line(page, "gone")).to_be_visible()
    assert asked == [f"{STORAGE}/caches/example"]
    assert not (measured.server.data / "cache" / "example").exists()
    press(page, "Clear the package cache of gone")
    answer(page, ["no longer in the configuration"], "Clear it")
    expect(page.get_by_text("No project has a package cache.")).to_be_visible()


def test_a_cache_that_a_build_uses(measured, builds, signed_in):
    build_id = builds.start()
    builds.until_started(build_id)
    page = signed_in("admin", "#/storage")
    button = page.get_by_role("button", name="Clear the package cache of example")
    button.click()
    answer(page, ["Builds that run go on"], "Clear it")
    expect(line(page, "example")).to_contain_text("is cleared once no build uses it")
    expect(button).to_be_hidden()
    assert (measured.server.data / "cache" / "example" / "package").exists()
    builds.end(build_id)
    expect(line(page, "example")).to_have_count(0)


def test_clear_the_shared_cache(measured, signed_in):
    page = signed_in("admin", "#/storage")
    asked = sent(page, "DELETE")
    expect(page.get_by_text("of at most 50 GB")).to_be_visible()
    press(page, f"Clear {SHARED}")
    answer(page, [SHARED, "KB"], "No")
    assert asked == []
    press(page, f"Clear {SHARED}")
    answer(page, [SHARED], "Clear it")
    message(page, "The package cache that all projects share is cleared")
    until(lambda: not (measured.server.data / "packages" / "package").exists())
    assert asked == [f"{STORAGE}/packages"]
    expect(page.get_by_role("button", name=f"Clear {SHARED}")).to_be_visible()


def test_delete_an_image(site, signed_in):
    page = signed_in("admin", "#/storage")
    asked = sent(page, "DELETE")
    press(page, "Delete localmason-old:1")
    answer(page, ["localmason-old:1", "1.5 GB"], "No")
    expect(page.get_by_role("button", name="Delete localmason-old:1")).to_be_focused()
    assert asked == []
    press(page, "Delete localmason-old:1")
    answer(page, ["localmason-old:1", "1.5 GB"], "Delete it")
    message(page, "localmason-old:1 is deleted.")
    expect(line(page, "localmason-old:1")).to_have_count(0)
    expect(heading(page, "Images")).to_be_focused()
    short = f"the image {NAMELESS.id[7:19]} without a name"
    press(page, f"Delete {short}")
    answer(page, [short, "300 MB"], "Delete it")
    expect(line(page, "no name")).to_have_count(0)
    assert asked == [f"{STORAGE}/images/{each.id}" for each in (FREE, NAMELESS)]
    assert site.runner.image_list.images == (OWN,)


def test_deleting_takes_a_while(site, signed_in):
    page = signed_in("admin", "#/storage")
    asked = sent(page, "DELETE")
    site.runner.may_delete.clear()
    button = page.get_by_role("button", name="Delete localmason-old:1")
    button.click()
    answer(page, [], "Delete it")
    expect(button).to_have_text("Deleting…")
    button.dispatch_event("click")  # as click() waits until it can be used
    expect(page.get_by_role("dialog")).to_have_count(0)
    site.runner.may_delete.set()
    expect(button).to_have_count(0)
    assert len(asked) == 1


def test_a_refusal_is_shown(site, signed_in, watch):
    site.runner.kept[FREE.id] = f"Docker refuses to delete it: {NASTY}"
    path = f"{STORAGE}/images/{FREE.id}"
    watch.expect(409, path)
    page = signed_in("admin", "#/storage")
    button = page.get_by_role("button", name="Delete localmason-old:1")
    button.click()
    answer(page, [], "Delete it")
    alert = page.get_by_role("alert").filter(has_text="was not deleted")
    expect(alert).to_have_text(
        f"localmason-old:1 was not deleted: Docker refuses to delete it: {NASTY}"
    )
    expect(page.locator("main img")).to_have_count(0)
    expect(button).to_have_text("Delete")
    site.runner.kept.clear()
    site.runner.failing.add("delete_image")
    watch.expect(503, path)
    button.click()
    answer(page, [], "Delete it")
    expect(
        page.get_by_role("alert").filter(has_text="It is not known whether localmason-old:1 was")
    ).to_contain_text("told to fail")


def test_a_lost_answer(site, signed_in, watch, hold):
    path = f"{STORAGE}/images/{FREE.id}"
    watch.expect(0, path)
    page = signed_in("admin", "#/storage")
    held = hold(page, path, "DELETE")
    press(page, "Delete localmason-old:1")
    answer(page, [], "Delete it")
    held.lose()
    expect(
        page.get_by_role("alert").filter(has_text="It is not known whether localmason-old:1 was")
    ).to_be_visible()
    expect(line(page, "localmason-old:1")).to_have_count(0)


def test_a_proxy_that_does_not_wait(site, signed_in, watch):
    path = f"{STORAGE}/images/{FREE.id}"
    watch.expect(504, path)
    page = signed_in("admin", "#/storage")
    page.route(f"**{path}", lambda route: route.fulfill(status=504, body="too slow"))
    page.get_by_role("button", name="Delete localmason-old:1").click()
    answer(page, [], "Delete it")
    expect(
        page.get_by_role("alert").filter(has_text="It is not known whether localmason-old:1 was")
    ).to_be_visible()


def test_an_answer_after_the_page_was_left(site, signed_in, hold):
    page = signed_in("admin", "#/storage")
    held = hold(page, f"{STORAGE}/images/{FREE.id}", "DELETE")
    press(page, "Delete localmason-old:1")
    answer(page, [], "Delete it")
    held.wait()
    page.get_by_role("link", name="Account").click()
    account_is_shown(page)
    held.release()
    expect(page.get_by_role("status")).to_be_empty()
    expect(heading(page, "Account")).to_be_visible()


def test_docker_does_not_answer(site, signed_in):
    site.runner.failing.add("images")
    page = signed_in("admin", "#/storage")
    expect(page.get_by_text("The images are not known: the fake was told to fail")).to_be_visible()
    expect(line(page, "example")).to_be_visible()
    expect(page.get_by_role("table", name="Images")).to_be_hidden()
    site.runner.failing.clear()
    look(page)
    expect(line(page, "localmason-old:1")).to_be_visible()
    expect(page.get_by_text("The images are not known")).to_be_hidden()


def test_another_server(site, signed_in):
    images(site.server, OWN, FREE, other_server=True)
    page = signed_in("admin", "#/storage")
    expect(line(page, "localmason-old:1")).to_contain_text(
        "kept: another LocalMason server runs here"
    )
    expect(page.get_by_text("neither server knows the projects of the other")).to_be_visible()
    expect(page.get_by_role("button", name=re.compile("^Delete"))).to_have_count(0)


def test_an_image_that_is_needed_meanwhile(site, signed_in):
    page = signed_in("admin", "#/storage")
    button = page.get_by_role("button", name="Delete localmason-old:1")
    button.click()
    images(site.server, OWN, replace(FREE, used=True))
    look(page)
    expect(line(page, "localmason-old:1")).to_contain_text("kept: a container uses it")
    answer(page, [], "No")
    expect(heading(page, "Images")).to_be_focused()
    expect(button).to_be_hidden()


def test_nothing_there(site, signed_in):
    """A server with nothing of its own, as one that has just been set up in a test."""
    for cache in list(site.engine.caches()):
        site.engine.clear_cache(cache.project, lambda: None)
    until(lambda: not site.engine.caches())
    images(site.server)
    page = signed_in("admin", "#/storage")
    expect(page.get_by_text("No project has a package cache.")).to_be_visible()
    expect(page.get_by_text("There are no images of LocalMason.")).to_be_visible()


@pytest.mark.parametrize("width", [375, 620, 820, 1280])
def test_the_storage_page_fits(site, signed_in, width):
    long = "localmason-" + "very-long-name" * 12 + ":1"
    images(
        site.server,
        replace(OWN, used=True),
        NAMELESS,
        replace(FREE, names=(long, NASTY)),
        image(7, names=("localmason-x:1",), used=True),
    )
    page = signed_in("admin", "#/storage", viewport={"width": width, "height": 800})
    expect(line(page, long)).to_contain_text(NASTY)
    expect(page.locator("main img")).to_have_count(0)
    assert fits(page)
    for button in page.locator("main").get_by_role("button").all():
        box = button.bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= width
    press(page, f"Delete {long} and {NASTY}")
    expect(page.get_by_role("dialog")).to_contain_text(long)
    assert fits(page)
    assert page.get_by_role("dialog").evaluate("box => box.scrollWidth <= box.clientWidth")


class TestSwitchedOff:
    @pytest.fixture
    def site(self, start_site):
        return start_site(two_accounts)

    def test_without_a_shared_cache(self, signed_in):
        page = signed_in("admin", "#/storage")
        expect(page.get_by_text("It is switched off.")).to_be_visible()
        expect(page.get_by_role("button", name=f"Clear {SHARED}")).to_be_hidden()

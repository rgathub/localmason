"""The list of builds, and one build with its log."""

import re
from datetime import UTC, datetime, timedelta

import pytest
from playwright.sync_api import expect
from test_engine import until
from test_page_signin import heading

from localmason.protocol import State
from localmason.server.accounts import Role
from localmason.server.database import utc

pytestmark = pytest.mark.browser

QUEUE = "/api/v1/queue"
BUILDS = "/api/v1/builds"
PAUSED = "the queue is paused"


def part(page, name):
    """One of the lists of the page."""
    return page.get_by_role("region", name=name, exact=True)


def row(page, name, build_id):
    return (
        part(page, name)
        .get_by_role("row")
        .filter(has=page.get_by_role("link", name=f"Build {build_id}", exact=True))
    )


def order(page, name):
    return [
        int(text.rsplit(" ", 1)[1])
        for text in part(page, name)
        .get_by_role("link")
        .evaluate_all("links => links.map(link => link.getAttribute('aria-label'))")
    ]


def look(page):
    """The page asks at once, as when its tab is shown again."""
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")


def press(page, name):
    page.get_by_role("button", name=name, exact=True).click()


def answer(page, name):
    page.get_by_role("dialog").get_by_role("button", name=name, exact=True).click()


def sent(page, method="POST"):
    """The paths that the page asks for from now on."""
    paths = []

    def note(request):
        if request.method == method:
            paths.append("/" + request.url.split("/", 3)[3])

    page.on("request", note)
    return paths


def fits(page):
    width = page.viewport_size["width"]
    return page.evaluate("document.documentElement.scrollWidth") <= width


def test_the_list_follows_the_builds(site, builds, signed_in):
    first, second = builds.start(), builds.start()
    third = builds.start(command=("python", "-c", "print('a b')"))
    builds.until_started(second)
    page = signed_in("anna")
    expect(row(page, "Running", first)).to_contain_text("running")
    waiting = row(page, "Queue", third)
    expect(waiting).to_contain_text("queued")
    expect(waiting).to_contain_text("waiting for 1 build ahead or free CPU and memory")
    expect(waiting).not_to_contain_text("place")
    expect(waiting).to_contain_text("""python -c "print('a b')\"""")
    expect(part(page, "Recent")).to_contain_text("No build has ended yet.")
    page.evaluate("window.same = true")

    cancel = waiting.get_by_role("button", name=f"Cancel build {third}")
    cancel.focus()
    builds.end(first)
    builds.until_started(third)
    expect(row(page, "Running", third)).to_contain_text("running")
    expect(page.get_by_role("button", name=f"Cancel build {third}")).to_be_focused()
    expect(row(page, "Recent", first)).to_contain_text("passed")
    expect(part(page, "Queue")).to_contain_text("Nothing waits.")

    builds.end(third)
    builds.end(second)
    expect(row(page, "Recent", third)).to_contain_text("passed")
    expect(part(page, "Running")).to_contain_text("Nothing runs.")
    assert order(page, "Recent") == [third, second, first]
    expect(heading(page, "Running")).to_be_focused()  # as the button is gone
    assert page.evaluate("window.same")


def test_results_and_times_in_words(site, builds, signed_in):
    failed = builds.finished(exit_code=3)
    passed = builds.finished()
    lost = builds.finished()
    now = datetime.now(UTC)
    builds.set(
        failed,
        started_at=utc(now - timedelta(minutes=10)),
        finished_at=utc(now - timedelta(minutes=5, seconds=38)),
    )
    builds.set(lost, state="error", reason="the server's disk broke")
    builds.set(passed, state="timed_out")
    page = signed_in("anna")
    line = row(page, "Recent", failed)
    expect(line).to_contain_text("failed")
    expect(line).to_contain_text("exit code 3")
    expect(line).to_contain_text("4 min 22 s")
    time = line.locator("time")
    expect(time).to_have_text("5 min ago")
    expect(time).to_have_attribute("title", re.compile(r"\d{4}.*\d\d:\d\d:\d\d"))
    expect(row(page, "Recent", passed)).to_contain_text("timed out")
    expect(row(page, "Recent", lost)).to_contain_text("error")
    expect(row(page, "Recent", lost)).to_contain_text("the server's disk broke")


def test_what_a_user_sees(site, builds, signed_in):
    mine = builds.start("anna")
    other = builds.start("admin")
    builds.until_started(other)
    waiting = builds.start("anna")
    site.server.until_waiting(waiting)
    page = signed_in("anna")
    expect(row(page, "Running", mine)).to_be_visible()
    expect(row(page, "Queue", waiting)).to_be_visible()
    assert order(page, "Running") == [mine]
    expect(page.get_by_text("CPUs")).to_have_count(0)
    expect(page.get_by_role("button", name="Pause queue")).to_have_count(0)
    expect(page.get_by_role("button", name=re.compile("to the front"))).to_have_count(0)
    expect(page.get_by_label("User")).to_have_count(0)

    admin = signed_in("admin")
    expect(row(admin, "Running", other)).to_contain_text("admin")
    expect(row(admin, "Running", mine)).to_contain_text("anna")
    expect(admin.get_by_text("13 of 13 CPUs")).to_be_visible()
    expect(admin.get_by_text("30 of 30 GB memory")).to_be_visible()
    expect(admin.get_by_text("100 GB free")).to_be_visible()
    expect(admin.get_by_role("button", name="Pause queue")).to_be_visible()
    expect(admin.get_by_role("button", name=f"Move build {waiting} to the front")).to_be_visible()


def test_cancel(site, builds, signed_in):
    running, second = builds.start(), builds.start()
    builds.until_started(second)
    queued = builds.start()
    page = signed_in("anna")
    posts = sent(page)
    press(page, f"Cancel build {queued}")
    expect(page.get_by_role("dialog")).to_contain_text(f"build {queued}")
    answer(page, "No")
    expect(page.get_by_role("dialog")).to_have_count(0)
    expect(page.get_by_role("button", name=f"Cancel build {queued}")).to_be_focused()
    assert posts == []
    for build_id in (queued, running):
        press(page, f"Cancel build {build_id}")
        answer(page, "Cancel the build")
        expect(row(page, "Recent", build_id)).to_contain_text("cancelled")
    assert site.server.finished(running).state == State.CANCELLED
    assert posts == [f"{BUILDS}/{queued}/cancel", f"{BUILDS}/{running}/cancel"]


@pytest.mark.parametrize("where", ["list", "build"])
def test_the_focus_if_a_build_ends_during_the_question(builds, signed_in, where):
    build_id = builds.start()
    page = signed_in("anna", "#/" if where == "list" else f"#/builds/{build_id}")
    press(page, f"Cancel build {build_id}")
    expect(page.get_by_role("dialog")).to_be_visible()
    builds.end(build_id)
    expect(page.locator("main [data-state=passed]")).to_have_count(1)
    answer(page, "No")
    expect(heading(page, "Running" if where == "list" else "Log")).to_be_focused()


@pytest.mark.parametrize("seen", [False, True], ids=["before the list", "during the list"])
def test_an_admin_who_became_a_user(site, builds, signed_in, watch, seen):
    site.store.accounts.create_user("boss", Role.ADMIN)
    build_id = builds.start("admin", project="example")
    site.store.accounts.change_user("admin", projects=["example"])
    page = signed_in("admin", "#/" if seen else "#/account")
    users = page.get_by_role("link", name="Users")
    expect(users).to_be_visible()
    if seen:
        expect(row(page, "Running", build_id)).to_be_visible()
    site.store.accounts.change_user("admin", role=Role.USER, projects=["example"])
    watch.expect(403, "/api/v1/users")
    if seen:
        look(page)
    else:
        page.get_by_role("link", name="Builds").click()
    expect(users).to_have_count(0)
    expect(row(page, "Running", build_id)).to_be_visible()
    expect(page.get_by_label("User", exact=True)).to_have_count(0)
    expect(page.get_by_text("only an admin")).to_have_count(0)
    expect(page.get_by_role("button", name="Pause queue")).to_be_hidden()


def test_nothing_is_said_before_it_is_known(signed_in, hold):
    page = signed_in("anna", "#/account")
    expect(heading(page, "Account")).to_be_visible()
    held = hold(page, QUEUE, "GET")
    page.get_by_role("link", name="Builds").click()
    held.wait()
    for name in ("Running", "Queue", "Recent"):
        expect(part(page, name).locator("p", has_text="Loading…")).to_be_visible()
    held.release()
    expect(part(page, "Running")).to_contain_text("Nothing runs.")
    expect(part(page, "Queue")).to_contain_text("Nothing waits.")


def test_cancel_what_has_ended(site, builds, signed_in, watch):
    build_id = builds.start()
    page = signed_in("anna")
    press(page, f"Cancel build {build_id}")
    builds.end(build_id)
    watch.expect(409, f"{BUILDS}/{build_id}/cancel")
    answer(page, "Cancel the build")
    expect(page.get_by_role("status")).to_contain_text("has already finished: passed")
    expect(row(page, "Recent", build_id)).to_contain_text("passed")


def test_a_lost_answer_to_cancel(site, builds, signed_in, watch, hold):
    build_id = builds.start()
    page = signed_in("anna")
    path = f"{BUILDS}/{build_id}/cancel"
    watch.expect(0, path)
    held = hold(page, path)
    press(page, f"Cancel build {build_id}")
    answer(page, "Cancel the build")
    held.lose()
    expect(page.get_by_role("status")).to_contain_text("It may be cancelled all the same")
    expect(row(page, "Recent", build_id)).to_contain_text("cancelled")


def test_a_late_answer_shows_nothing(site, builds, signed_in, hold):
    """In the next view. That it does not in the next sign-in is a matter of call()."""
    build_id = builds.start()
    page = signed_in("anna")
    held = hold(page, f"{BUILDS}/{build_id}/cancel")
    press(page, f"Cancel build {build_id}")
    answer(page, "Cancel the build")
    held.wait()
    page.get_by_role("link", name="Account").click()
    held.release()
    expect(page.get_by_role("status")).to_have_text("")
    expect(heading(page, "Account")).to_be_visible()


def test_an_older_answer_does_not_win(site, builds, signed_in):
    """The answer for a choice that is no longer the one on the page."""
    failed = builds.finished(exit_code=1)
    passed = builds.finished()
    page = signed_in("anna")
    expect(part(page, "Recent").get_by_role("link")).to_have_count(2)
    held = []
    page.route("**/builds?*state=failed*", held.append)
    result = page.get_by_label("Result", exact=True)
    result.select_option("failed")
    until(lambda: page.evaluate("0") == 0 and held)
    result.select_option("passed")
    page.evaluate(
        "box => { window.seen = []; new MutationObserver(() => window.seen.push(box.textContent))"
        ".observe(box, { childList: true, subtree: true }) }",
        part(page, "Recent").locator("tbody").element_handle(),
    )
    held[0].continue_()
    expect(row(page, "Recent", failed)).to_have_count(0)
    assert order(page, "Recent") == [passed]
    assert not [text for text in page.evaluate("window.seen") if f"#{passed}" not in text]


def test_pause_and_resume(site, builds, signed_in):
    page = signed_in("admin")
    press(page, "Pause queue")
    expect(page.get_by_text("admin paused the queue")).to_be_visible()
    expect(
        page.get_by_role("paragraph").filter(has_text="admin paused").locator("time")
    ).to_have_attribute("title", re.compile(r"\d\d:\d\d:\d\d"))
    expect(page.get_by_role("button", name="Resume queue")).to_be_focused()
    waiting = builds.start()
    site.server.until_waiting(waiting, PAUSED)
    look(page)
    expect(row(page, "Queue", waiting)).to_contain_text(PAUSED)

    user = signed_in("anna")
    expect(row(user, "Queue", waiting)).to_contain_text(PAUSED)
    expect(user.get_by_text("The queue is paused. Builds")).to_be_visible()
    expect(user.get_by_text("admin paused")).to_have_count(0)

    press(page, "Resume queue")
    expect(page.get_by_text("paused the queue")).to_be_hidden()
    expect(row(page, "Running", waiting)).to_be_visible()


def test_move_to_front(site, builds, signed_in):
    site.engine.pause("admin", lambda: None)
    first, second, third = (builds.start() for _ in range(3))
    page = signed_in("admin")
    expect(row(page, "Queue", third)).to_be_visible()
    assert order(page, "Queue") == [first, second, third]
    button = page.get_by_role("button", name=f"Move build {third} to the front")
    button.click()
    expect(part(page, "Queue").get_by_role("link").first).to_have_text(f"#{third}")
    assert order(page, "Queue") == [third, first, second]
    expect(button).to_be_focused()
    assert [view.id for view in site.store.queued()] == [third, first, second]


def test_the_focus_after_the_moved_build_starts(site, builds, signed_in):
    first, second = builds.start(), builds.start()
    builds.until_started(second)
    builds.start()
    last = builds.start()
    page = signed_in("admin")
    button = page.get_by_role("button", name=f"Move build {last} to the front")
    button.click()
    expect(part(page, "Queue").get_by_role("link").first).to_have_text(f"#{last}")
    expect(button).to_be_focused()
    builds.end(first)
    expect(row(page, "Running", last)).to_be_visible()
    expect(page.get_by_role("button", name=f"Cancel build {last}")).to_be_focused()


def test_move_to_front_pressed_twice(site, builds, signed_in, hold):
    site.engine.pause("admin", lambda: None)
    builds.start()
    last = builds.start()
    page = signed_in("admin")
    posts = sent(page)
    button = page.get_by_role("button", name=f"Move build {last} to the front")
    held = hold(page, f"{BUILDS}/{last}/first")
    button.dblclick()
    held.wait()
    look(page)
    expect(button).to_have_attribute("aria-disabled", "true")
    button.click(force=True)
    held.release()
    expect(page.get_by_role("status")).to_contain_text("is the next one")
    assert posts == [f"{BUILDS}/{last}/first"]


def test_the_list_asks_nothing_more_once_it_is_left(builds, signed_in, hold):
    builds.start()
    page = signed_in("anna")
    expect(part(page, "Running").get_by_role("link")).to_have_count(1)
    held = hold(page, QUEUE, "GET")
    look(page)
    held.wait()
    page.get_by_role("link", name="Account").click()
    expect(heading(page, "Account")).to_be_visible()
    asked = sent(page, "GET")
    held.release()
    assert [path for path in asked if path.startswith(BUILDS)] == []


def test_times_are_by_the_clock_of_the_server(builds, signed_in):
    build_id = builds.finished()
    page = signed_in("anna", "#/account")
    page.add_init_script(
        "const real = Date.now.bind(Date); Date.now = () => real() + 3 * 3600 * 1000"
    )
    page.goto(page.url.replace("#/account", "#/"))
    page.reload()
    expect(row(page, "Recent", build_id).locator("time")).to_have_text(
        re.compile(r"^\d+ (s|min) ago$")
    )


def test_filters_and_show_more(site, builds, signed_in):
    site.store.accounts.create_user("all", Role.USER)  # a name like any other
    failed = builds.finished("admin", exit_code=1)
    other = builds.finished("admin", project="other")
    mine = builds.finished("anna")
    page = signed_in("admin")
    expect(part(page, "Recent").get_by_role("link")).to_have_count(3)
    for label, choice, left in (
        ("Project", "other", [other]),
        ("Result", "failed", [failed]),
        ("User", "anna", [mine]),
        ("User", "all", []),
    ):
        box = page.get_by_label(label, exact=True)
        box.select_option(choice)
        expect(part(page, "Recent").get_by_role("link")).to_have_count(len(left))
        assert order(page, "Recent") == left
        box.select_option("")
        expect(part(page, "Recent").get_by_role("link")).to_have_count(3)
    page.get_by_label("Project", exact=True).select_option("local")
    expect(part(page, "Recent")).to_contain_text("No build fits this choice.")
    page.get_by_label("Project", exact=True).select_option("")

    db = site.store.db
    names = [r["name"] for r in db.rows("SELECT name FROM pragma_table_info('builds')")]
    copied = [name for name in names if name not in ("id", "request_id")]
    columns = ", ".join(f'"{name}"' for name in copied)
    db.execute(
        f"WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 210) "
        f"INSERT INTO builds (request_id, {columns}) "
        f"SELECT 'copy-' || i, {columns} FROM builds, n WHERE id = ?",
        (mine,),
    )
    look(page)
    expect(part(page, "Recent").get_by_role("link")).to_have_count(50)
    press(page, "Show more")
    expect(part(page, "Recent").get_by_role("link")).to_have_count(200)
    expect(page.get_by_role("button", name="Show more")).to_be_hidden()
    expect(page.get_by_text("These are the last 200.")).to_be_visible()


def log(page):
    return page.get_by_role("region", name="Log")


def at_end(page):
    return log(page).evaluate("box => box.scrollHeight - box.scrollTop - box.clientHeight < 5")


def fact(page, name):
    return page.get_by_role("term").filter(has_text=re.compile(f"^{name}$")).locator("+ dd")


def write(site, build_id, text):
    """More output of a build that runs."""
    run = site.engine._runs[build_id]
    site.engine._write(run, text.encode())


def test_a_build_and_its_log(site, builds, signed_in):
    lines = "".join(f"line {i}\n" for i in range(200))
    build_id = builds.start(command=("python", "a b.py"), output=[lines.encode()], exit_code=3)
    builds.until_started(build_id)
    page = signed_in("anna", f"#/builds/{build_id}")
    expect(heading(page, f"Build {build_id}")).to_be_visible()
    expect(log(page)).to_contain_text("line 199")
    expect(fact(page, "State")).to_contain_text("running")
    expect(fact(page, "Project")).to_have_text("example")
    expect(fact(page, "Command")).to_have_text("python 'a b.py'")
    expect(fact(page, "Source")).to_contain_text("uploaded files, with uncommitted changes")
    expect(fact(page, "Sent")).to_contain_text("anna-pc")
    expect(fact(page, "Step")).to_have_text("the command")
    assert at_end(page)

    write(site, build_id, "more\n##progress 40 half way\n")
    expect(log(page)).to_contain_text("more")
    expect(fact(page, "State")).to_contain_text("40% half way")
    assert at_end(page)
    log(page).evaluate("box => { box.scrollTop = 100 }")
    write(site, build_id, "and more\n")
    expect(log(page)).to_contain_text("and more")
    assert log(page).evaluate("box => box.scrollTop") == 100

    builds.end(build_id)
    started = datetime.now(UTC) - timedelta(minutes=10)
    builds.set(
        build_id,
        started_at=utc(started),
        finished_at=utc(started + timedelta(minutes=4, seconds=22)),
    )
    page.reload()
    expect(fact(page, "State")).to_contain_text("failed")
    expect(fact(page, "State")).to_contain_text("exit code 3")
    expect(fact(page, "Took")).to_have_text("4 min 22 s")
    expect(log(page)).to_contain_text("and more")
    asked = sent(page, "GET")
    look(page)
    page.evaluate("0")
    assert asked == []  # as nothing of it can change any more
    expect(page.get_by_role("link", name="Start again")).to_have_count(0)


def test_a_build_ends_while_it_is_open(site, builds, signed_in):
    build_id = builds.start(output=[b"begun\n"])
    page = signed_in("anna", f"#/builds/{build_id}")
    expect(log(page)).to_contain_text("begun")
    write(site, build_id, "the end")
    builds.end(build_id)
    expect(fact(page, "State")).to_contain_text("passed")
    expect(log(page)).to_contain_text("the end")
    expect(page.get_by_role("button", name=f"Cancel build {build_id}")).to_have_count(0)


def test_cancel_an_open_build(site, builds, signed_in):
    build_id = builds.start()
    page = signed_in("anna", f"#/builds/{build_id}")
    press(page, f"Cancel build {build_id}")
    answer(page, "Cancel the build")
    expect(fact(page, "State")).to_contain_text("cancelled")
    assert site.server.finished(build_id).state == State.CANCELLED


def test_output_is_only_text(site, builds, signed_in):
    nasty = '<img src=x onerror="window.hacked = 1"><script>window.hacked = 1</script>'
    output = f"{nasty}\n\x1b[31mred\x1b[0m \x1b]0;title\x07end\r\n{'x' * 10_000}\n10%\r20%\n"
    build_id = builds.start(command=("echo", nasty), output=[output.encode()])
    page = signed_in("anna", f"#/builds/{build_id}", viewport={"width": 375, "height": 800})
    expect(log(page)).to_contain_text("20%")
    text = log(page).inner_text()
    assert text.rstrip("\n") == f"{nasty}\nred end\n{'x' * 10_000}\n10%\n20%"
    assert "\x1b" not in page.content()
    expect(log(page).locator("img, script")).to_have_count(0)
    expect(fact(page, "Command")).to_contain_text(nasty)
    assert page.evaluate("window.hacked") is None
    assert fits(page)
    # What a build says of its progress is not only in the log.
    for text in ("##progress 40 \x1b[31mred\x1b[0m \x07 \u202eabc\u2066 end\n",):
        write(site, build_id, text)
    expect(fact(page, "State")).to_have_text("running 40% red abc end")
    # A code that is cut by the end of a part.
    write(site, build_id, "blue \x1b[3")
    expect(log(page)).to_contain_text("blue")
    write(site, build_id, "4msky\n")
    expect(log(page)).to_contain_text("blue sky")

    page.goto(f"{site.url}/#/")
    expect(row(page, "Running", build_id)).to_contain_text(nasty)
    expect(row(page, "Running", build_id)).to_contain_text("40% red abc end")
    assert "\x1b" not in page.content()
    assert page.evaluate("window.hacked") is None
    assert fits(page)


def test_a_long_log(site, builds, signed_in):
    text = "".join(f"{i:06} grüße, größe, \x1b[32mübung\x1b[0m\n" for i in range(32_000))
    data = text.encode()
    assert len(data) > 1024**2
    build_id = builds.finished(output=[data])
    page = signed_in("anna", f"#/builds/{build_id}")
    expect(log(page)).to_contain_text("031999")
    shown = log(page).inner_text().rstrip("\n").split("\n")
    assert re.fullmatch(r"\d{6} grüße, größe, übung", shown[0])
    count = len(shown)
    whole = [f"{i:06} grüße, größe, übung" for i in range(32_000 - count, 32_000)]
    assert shown == whole
    assert 255 * 1024 < count * len(data) // 32_000 <= 256 * 1024
    assert at_end(page)
    expect(page.get_by_text("Older output is left out here")).to_be_visible()
    with page.expect_download() as download:
        press(page, "Download whole log")
    assert download.value.suggested_filename == f"localmason-build-{build_id}.txt"
    assert download.value.path().read_bytes() == data


def test_a_log_of_one_long_line(site, builds, signed_in):
    build_id = builds.finished(output=[b"z" * 1_000_000 + b"!\n"])
    page = signed_in("anna", f"#/builds/{build_id}")
    expect(log(page)).to_contain_text("zzz!")
    assert 200_000 < len(log(page).text_content()) <= 256 * 1024 + 1


def test_only_so_much_of_a_log_is_kept(site, builds, signed_in):
    build_id = builds.start(output=[b"the first line\n"])
    page = signed_in("anna", f"#/builds/{build_id}")
    expect(log(page)).to_contain_text("the first line")
    note = page.get_by_text("Older output is left out here")
    expect(note).to_be_hidden()
    for i in range(4):
        write(site, build_id, f"{'y' * 99}\n" * 9_000 + f"part {i}\n")
        look(page)
        expect(log(page)).to_contain_text(f"part {i}")
    expect(note).to_be_visible()
    assert len(log(page).text_content()) <= 3_000_000
    expect(log(page)).not_to_contain_text("the first line")
    write(site, build_id, "z" * 4_000_000 + "!\n")  # one line
    look(page)
    expect(log(page)).to_contain_text("!")
    assert len(log(page).text_content()) <= 3_000_000


def test_a_reason_is_one_clean_line(site, builds, signed_in):
    build_id = builds.finished(exit_code=1)
    builds.set(build_id, state="error", reason="it \x1b[31mbroke\x1b[0m\n\u202ehere")
    page = signed_in("anna", f"#/builds/{build_id}")
    expect(fact(page, "State")).to_have_text("error no result of the command: it broke here")
    page.goto(f"{site.url}/#/")
    expect(row(page, "Recent", build_id)).to_contain_text("it broke here")


def test_a_log_whose_stored_size_lags_behind(site, builds, signed_in, monkeypatch):
    """As while the server measures a large workspace."""
    monkeypatch.setattr(site.engine, "_store_log_state", lambda run: None)
    build_id = builds.start(output=[b"some output\n" * 20])
    page = signed_in("anna", f"#/builds/{build_id}")
    expect(log(page)).to_contain_text("some output")
    page.evaluate("document.querySelector('.log div').id = 'same'")
    for _ in range(3):
        with page.expect_response(f"**{BUILDS}/{build_id}/logs?*"):
            pass
    write(site, build_id, "more\n")
    expect(log(page)).to_contain_text("more")
    expect(page.locator(".log #same")).to_have_count(1)


def test_a_log_that_begins_anew(site, builds, signed_in):
    """As when the server was restarted while it fetched the source."""
    build_id = builds.start(output=[b"the old output\n" * 20])
    page = signed_in("anna", f"#/builds/{build_id}")
    expect(log(page)).to_contain_text("the old output")
    site.engine._runs[build_id].log.rewind(0)
    write(site, build_id, "the new one\n")
    expect(log(page)).to_have_text("the new one\n")


def test_a_log_that_began_anew_before_its_size_was_stored(site, builds, signed_in, monkeypatch):
    with monkeypatch.context() as lagging:
        lagging.setattr(site.engine, "_store_log_state", lambda run: None)
        build_id = builds.start(output=[b"the old output\n" * 20])
        page = signed_in("anna", f"#/builds/{build_id}")
        expect(log(page)).to_contain_text("the old output")
        site.engine._runs[build_id].log.rewind(0)
        write(site, build_id, "the new one\n")
    builds.end(build_id)
    expect(fact(page, "State")).to_contain_text("passed")
    expect(log(page)).to_have_text("the new one\n")


def test_a_long_line_is_not_cut_inside_a_character(site, builds, signed_in):
    build_id = builds.start(output=[b"a"])
    page = signed_in("anna", f"#/builds/{build_id}")
    expect(log(page)).to_contain_text("a")
    write(site, build_id, "b" + "\U0001f600" * 150_000 + "end")
    expect(log(page)).to_contain_text("end")
    texts = (
        log(page)
        .locator("div")
        .evaluate_all("blocks => blocks.map(block => block.textContent.isWellFormed())")
    )
    assert all(texts)


def test_an_unknown_build(signed_in, watch):
    watch.expect(404, f"{BUILDS}/999")
    page = signed_in("anna", "#/builds/999")
    expect(heading(page, "Build 999")).to_be_visible()
    expect(page.get_by_text("there is no build 999")).to_be_visible()


def test_the_server_is_away(site, builds, signed_in, watch):
    first, second = builds.start(), builds.start()
    builds.until_started(second)
    page = signed_in("anna")
    expect(row(page, "Running", first)).to_be_visible()
    for path in (QUEUE, BUILDS):
        watch.expect(0, path)
    site.stop()
    away = page.get_by_text("The server does not answer. Trying again…")
    expect(away).to_be_visible()
    expect(row(page, "Running", first)).to_be_visible()
    builds.end(first)
    site.start_again()
    expect(away).to_be_hidden()
    expect(row(page, "Recent", first)).to_contain_text("passed")
    expect(row(page, "Running", second)).to_be_visible()


@pytest.mark.parametrize("where", ["list", "build"])
def test_a_hidden_tab_asks_nothing(site, builds, signed_in, where):
    build_id = builds.start(output=[b"begun\n"])
    page = signed_in("anna", "#/" if where == "list" else f"#/builds/{build_id}")
    expect(page.locator(".state")).to_have_text("running")
    asked = sent(page, "GET")
    page.clock.install()
    look(page)
    until_asked(page, asked)
    page.evaluate(
        "Object.defineProperty(document, 'hidden', { configurable: true, get: () => window.away })"
    )
    page.evaluate("window.away = true")
    look(page)
    page.wait_for_load_state("networkidle")
    asked.clear()
    page.clock.run_for(60_000)
    page.evaluate("fetch('/')")  # what was asked for before it would have been seen by now
    assert [path for path in asked if path != "/"] == []
    builds.end(build_id)
    page.evaluate("window.away = false")
    look(page)  # the clock stands still
    expect(page.locator(".state")).to_have_text("passed")


def until_asked(page, asked):
    until(lambda: page.evaluate("0") == 0 and asked)


def test_one_request_at_a_time(site, builds, signed_in):
    builds.start()
    page = signed_in("anna")
    expect(part(page, "Running").get_by_role("link")).to_have_count(1)
    held = []
    page.route(f"**{QUEUE}", held.append)
    for _ in range(5):
        look(page)
    until(lambda: page.evaluate("0") == 0 and held)
    look(page)
    page.evaluate("0")
    assert len(held) == 1
    held[0].continue_()
    until(lambda: page.evaluate("0") == 0 and len(held) == 2)  # once for all that came meanwhile
    held[1].continue_()


def test_the_menu_and_going_back(site, builds, signed_in):
    build_id = builds.finished()
    page = signed_in("anna")
    page.get_by_role("link", name=f"Build {build_id}", exact=True).click()
    expect(heading(page, f"Build {build_id}")).to_be_focused()
    expect(page.get_by_role("link", name="Builds")).to_have_attribute("aria-current", "page")
    page.go_back()
    expect(row(page, "Recent", build_id)).to_be_visible()
    page.get_by_role("link", name="New build").click()
    expect(heading(page, "New build")).to_be_focused()
    expect(page.get_by_role("link", name="Builds")).to_have_attribute("aria-current", "page")


@pytest.mark.parametrize("width", [620, 1280])
def test_the_list_fits(site, builds, signed_in, width):
    builds.finished(command=("python", "x" * 300), exit_code=1)
    for _ in range(3):
        last = builds.start(command=("python", "x" * 300))
    page = signed_in("admin", viewport={"width": width, "height": 800})
    expect(row(page, "Queue", last)).to_be_visible()
    assert fits(page)


def test_phone(site, builds, signed_in):
    command = ("python", "tools/" + "very-long-name" * 20, "x y")
    builds.finished(exit_code=1, command=command)
    first = builds.start(command=command, output=[b"z" * 5000])
    builds.start()
    waiting = builds.start(command=command)
    page = signed_in("admin", viewport={"width": 375, "height": 800})
    expect(row(page, "Queue", waiting)).to_be_visible()
    expect(row(page, "Recent", 1)).to_be_visible()
    assert fits(page)
    for button in page.get_by_role("button").all():
        box = button.bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= 375
    page.get_by_role("link", name=f"Build {first}", exact=True).click()
    expect(log(page)).to_contain_text("zzz")
    assert fits(page)
    page.goto(f"{site.url}/#/new")
    page.get_by_label("Project").select_option("local")
    page.get_by_label("Command", exact=True).fill(" ".join(command))
    expect(page.get_by_label("Command to copy")).to_be_visible()
    assert fits(page)
    page.get_by_label("Project").select_option("example")
    expect(page.get_by_role("button", name="Start the build")).to_be_visible()
    assert fits(page)

"""The files of a build on the page: what there is, downloading them, and asking for them."""

import re
import threading

import pytest
from conftest import two_accounts
from playwright.sync_api import expect
from test_builds import BUILDS, fact, fits, log, look, press, row, sent
from test_engine import PATIENCE
from test_new_build import fill, stored
from test_page_signin import heading

from localmason.protocol import State
from localmason.server import artifact_api, artifacts
from localmason.server.artifact_api import FULL
from localmason.server.http import unavailable

pytestmark = pytest.mark.browser

NASTY = "<img src=x onerror=alert(1)>"
DOWNLOAD = "Download the files"


@pytest.fixture
def site(start_site, tmp_path, monkeypatch):
    """A server that keeps files."""
    folder = tmp_path / "artifacts"
    folder.mkdir()
    monkeypatch.setattr(artifacts, "is_mounted", lambda path: True)
    return start_site(two_accounts, lambda server: server.limits(artifacts_dir=folder))


@pytest.fixture
def slow_folder(monkeypatch):
    """Files are collected only once this is set."""
    go_on = threading.Event()
    collect = artifacts.collect

    def wait(*args, **options):
        assert go_on.wait(PATIENCE)
        return collect(*args, **options)

    monkeypatch.setattr(artifacts, "collect", wait)
    yield go_on
    go_on.set()


def files(page):
    return page.get_by_role("region", name="Files", exact=True)


def link_of(build_id):
    return f"{BUILDS}/{build_id}/artifacts/link"


def download(page):
    """Press the button, and return the download once it has ended. Edge can crash if its page is
    closed before that, and with it all tests that follow."""
    with page.expect_download() as started:
        press(page, DOWNLOAD)
    started.value.failure()  # which waits for the end
    return started.value


def test_download(site, builds, signed_in):
    build_id = builds.finished(artifacts=["docs", "run.py"])
    kept = site.store.zip_of(build_id)
    data = (site.server.config.artifacts_dir / kept.name).read_bytes()
    page = signed_in("anna", f"#/builds/{build_id}", timezone_id="UTC")
    expect(files(page)).to_contain_text(re.compile(r"2 files, \d+ B, kept until 8 Jan 2027"))
    expect(files(page)).to_contain_text("docs")
    expect(files(page)).to_contain_text("run.py")
    expect(files(page)).not_to_contain_text("left out")
    posts = sent(page)
    for _ in range(2):  # as an address works only once
        got = download(page)
        assert got.suggested_filename == f"localmason-example-{build_id}.zip"
        assert got.path().read_bytes() == data
    assert posts == [link_of(build_id)] * 2
    expect(heading(page, f"Build {build_id}")).to_be_visible()
    assert "/downloads/" not in page.content()


def test_links_that_were_left_out(builds, signed_in):
    build_id = builds.finished(artifacts=["run.py"])
    builds.set(build_id, artifact_skipped=1, artifact_size=5 * 1024**2)
    page = signed_in("anna", f"#/builds/{build_id}")
    expect(files(page)).to_contain_text("1 file, 5 MB")
    expect(files(page)).to_contain_text("1 link or special file was left out")
    builds.set(build_id, artifact_skipped=3)
    page.reload()
    expect(files(page)).to_contain_text("3 links or special files were left out")


def test_why_there_are_no_files(builds, signed_in):
    missing = builds.finished(artifacts=[NASTY])
    failed = builds.finished(artifacts=["docs"], exit_code=1)
    never = builds.finished()
    page = signed_in("anna", f"#/builds/{missing}")
    expect(files(page)).to_contain_text(f"There are no files: '{NASTY}' ")
    expect(page.locator("main img")).to_have_count(0)
    expect(page.get_by_role("button", name=DOWNLOAD)).to_be_hidden()
    page.evaluate("address => { location.hash = address }", f"#/builds/{failed}")
    expect(files(page)).to_contain_text("There are no files: the build did not pass")
    page.evaluate("address => { location.hash = address }", f"#/builds/{never}")
    expect(heading(page, f"Build {never}")).to_be_visible()
    expect(fact(page, "State")).to_contain_text("passed")
    expect(files(page)).to_have_count(0)


def test_while_files_are_collected(site, builds, signed_in, slow_folder):
    build_id = builds.start(artifacts=["docs"])
    builds.until_started(build_id)
    page = signed_in("anna", f"#/builds/{build_id}")
    expect(files(page)).to_contain_text("If the build passes, the server keeps them")
    site.runner.release(build_id, 1)
    expect(fact(page, "State")).to_have_text("running collecting files")
    expect(files(page)).to_contain_text("The server is collecting them")
    expect(page.get_by_role("button", name=DOWNLOAD)).to_be_hidden()
    other = signed_in("anna")
    expect(row(other, "Running", build_id)).to_contain_text("collecting files")
    slow_folder.set()
    expect(files(page)).to_contain_text("1 file")
    assert download(page).failure() is None


def test_cancel_while_files_are_collected(site, builds, signed_in, slow_folder):
    build_id = builds.start(artifacts=["docs"])
    page = signed_in("anna", f"#/builds/{build_id}")
    builds.until_started(build_id)
    site.runner.release(build_id, 1)
    expect(fact(page, "State")).to_contain_text("collecting files")
    press(page, f"Cancel build {build_id}")
    press(page, "Cancel the build")
    expect(files(page)).to_contain_text("There are no files: collecting the files was cancelled")
    expect(fact(page, "State")).to_have_text("passed")
    assert site.server.finished(build_id).state == State.PASSED


def test_files_that_were_deleted_meanwhile(site, builds, signed_in, watch):
    build_id = builds.finished(artifacts=["docs"])
    page = signed_in("anna", f"#/builds/{build_id}")
    expect(page.get_by_role("button", name=DOWNLOAD)).to_be_visible()
    site.store.db.execute(
        "UPDATE builds SET artifacts_reason = ? WHERE id = ?", ("they made room", build_id)
    )
    watch.expect(410, link_of(build_id))
    press(page, DOWNLOAD)
    alert = files(page).get_by_role("alert")
    expect(alert).to_have_text("The files could not be downloaded: they made room")
    expect(log(page).or_(page.get_by_text("It has no output."))).to_be_visible()


def test_the_page_stays_if_the_server_sends_too_many_files(
    site, builds, signed_in, watch, monkeypatch
):
    build_id = builds.finished(artifacts=["docs"])
    page = signed_in("anna", f"#/builds/{build_id}")

    def refuse(downloads):
        raise unavailable(FULL, 5)

    with monkeypatch.context() as full:
        full.setattr(artifact_api.Downloads, "check", refuse)
        assert download(page).failure()
    assert download(page).failure() is None
    expect(heading(page, f"Build {build_id}")).to_be_visible()


def test_the_list_marks_builds_with_files(site, builds, signed_in):
    with_files = builds.finished(artifacts=["docs"])
    without = builds.finished(artifacts=["nothing"])
    page = signed_in("anna")
    expect(row(page, "Recent", with_files)).to_contain_text("has files")
    expect(row(page, "Recent", without)).to_contain_text("passed")
    expect(row(page, "Recent", without)).not_to_contain_text("has files", use_inner_text=True)
    site.store.db.execute("UPDATE builds SET artifacts_reason = 'they made room'")
    look(page)
    expect(row(page, "Recent", with_files).get_by_text("has files")).to_be_hidden()


def test_ask_for_files(site, signed_in):
    page = signed_in("anna", "#/new")
    fill(page)
    page.get_by_label("Files to keep").fill(" dist/my app \n\ndocs\n")
    press(page, "Start the build")
    expect(heading(page, "Build 1")).to_be_visible()
    assert stored(site, 1)["artifacts"] == ["dist/my app", "docs"]
    site.server.finished(1)
    page.get_by_role("link", name="Start again").click()
    expect(page.get_by_label("Files to keep")).to_have_value("dist/my app\ndocs")
    page.get_by_label("Files to keep").fill("")
    press(page, "Start the build")
    expect(heading(page, "Build 2")).to_be_visible()
    assert "artifacts" not in stored(site, 2)


def test_a_path_that_the_server_refuses(site, signed_in, watch):
    watch.expect(422, BUILDS)
    page = signed_in("anna", "#/new")
    fill(page)
    page.get_by_label("Files to keep").fill("../secret")
    press(page, "Start the build")
    expect(page.get_by_role("alert")).to_contain_text("'../secret' is not a path of files to keep")
    assert site.store.get(1) is None


def test_paths_that_the_form_cannot_keep(builds, signed_in):
    build_id = builds.finished(github=True, artifacts=["a\nb"])
    page = signed_in("anna", f"#/new/{build_id}")
    expect(
        page.get_by_text(f"The files to keep are not exactly those of build {build_id}")
    ).to_be_visible()


def test_the_command_to_copy_gets_the_files(signed_in):
    page = signed_in("anna", "#/new")
    page.get_by_label("Project").select_option("local")
    page.get_by_label("Command", exact=True).fill("python a.py")
    page.get_by_label("Files to keep").fill("dist/app.js\n-x\nmy app")
    expect(page.get_by_label("Command to copy")).to_have_value(
        "localmason run --project local --files . --get dist/app.js --get=-x --get 'my app' "
        "-- python a.py"
    )
    page.get_by_label("Files to keep").fill("it's")
    expect(page.get_by_label("For PowerShell")).to_have_value(re.compile("--get"))
    expect(page.get_by_label("For Git Bash, Linux and macOS")).to_have_value(re.compile("--get"))


@pytest.mark.parametrize("width", [375, 1280])
def test_files_fit(builds, signed_in, width):
    name = "a-very-long-name" * 20
    long = builds.finished(artifacts=[name])
    build_id = builds.finished(artifacts=["docs"])
    page = signed_in("anna", viewport={"width": width, "height": 800})
    expect(row(page, "Recent", build_id)).to_contain_text("has files")
    assert fits(page)
    for number in (long, build_id):
        page.evaluate("address => { location.hash = address }", f"#/builds/{number}")
        expect(heading(page, f"Build {number}")).to_be_visible()
        expect(files(page)).to_be_visible()
        assert fits(page)
    box = page.get_by_role("button", name=DOWNLOAD).bounding_box()
    assert box["x"] >= 0 and box["x"] + box["width"] <= width

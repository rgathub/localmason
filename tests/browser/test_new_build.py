"""Starting a build from GitHub, and asking whether one has passed."""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import account_is_shown
from playwright.sync_api import expect
from test_builds import BUILDS, sent
from test_page_signin import heading, sign_in

from localmason.server.github import NOT_FOUND

pytestmark = pytest.mark.browser

PASSES = "/api/v1/passes"
NO_PASS = "no build of these files passed with this command"
COMMIT = "c" * 40


def fill(page, project="example", ref="main", command="test"):
    page.get_by_label("Project").select_option(project)
    page.get_by_label("Branch, tag or commit").fill(ref)
    page.get_by_label("Command", exact=True).fill(command)


def press(page, name="Start the build"):
    page.get_by_role("button", name=name, exact=True).click()


def arguments(page):
    return page.get_by_role("list", name="Arguments").get_by_role("listitem").all_text_contents()


def stored(site, build_id):
    return site.store.request(build_id)


def test_start_a_build(site, signed_in):
    page = signed_in("anna", "#/new")
    expect(page.get_by_label("Project").locator("option")).to_have_text(
        ["Choose a project", "example", "local"]
    )
    fill(page, command="""python -c "print('a b')" '' a\\b""")
    shown = arguments(page)
    assert shown == ["python", "-c", "print('a b')", "", "a\\b"]
    press(page)
    expect(heading(page, "Build 1")).to_be_visible()
    assert page.url.endswith("#/builds/1")
    request = stored(site, 1)
    assert request["command"] == shown
    assert request["project"] == "example"
    assert request["source"] == {"kind": "github", "repo": "owner/name", "ref": "main"}
    assert site.store.get(1).user == "anna"


def test_what_is_missing(signed_in):
    page = signed_in("anna", "#/new")
    posts = sent(page)
    press(page)
    expect(page.get_by_label("Project")).to_be_focused()
    fill(page, ref="", command="")
    press(page)
    expect(page.get_by_label("Branch, tag or commit")).to_be_focused()
    fill(page, command='say "a')
    press(page)
    command = page.get_by_label("Command", exact=True)
    expect(command).to_be_focused()
    expect(command).to_have_accessible_description(re.compile("quote"))
    press(page, "Has it passed?")
    expect(command).to_be_focused()
    assert posts == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("""python -c "print('a b')\"""", ["python", "-c", "print('a b')"]),
        ("a\\b", ["a\\b"]),
        ('"" x', ["", "x"]),
        ("  a \t b\n", ["a", "b"]),
        ("", []),
        ("""a"b c"'d e'f""", ["ab cd ef"]),
        (r'"a\"b\\c\d"', [r"a\"b\c\d".replace('\\"', '"', 1)]),
        (r"'a\'", ["a\\"]),
        (r"\" x ", None),
        ('"a', None),
        ("'a", None),
        ('"a\\"', None),
    ],
)
def test_split(signed_in, text, expected):
    page = signed_in("anna")
    found = page.evaluate(
        "text => import('/page/newbuild.js')"
        ".then(({ split }) => { try { return split(text) } catch { return null } })",
        text,
    )
    assert found == expected


def test_join_is_undone_by_split(signed_in):
    page = signed_in("anna")
    command = ["a", "", "b c", "it's", 'say "x"', 'it\'s "x"', "a\\", "a b\\", "'\\\"", "x\ny", "ü"]
    assert command == page.evaluate(
        "command => import('/page/newbuild.js').then(({ split, join }) => split(join(command)))",
        command,
    )


def test_start_pressed_twice(site, signed_in, watch, hold):
    page = signed_in("anna", "#/new")
    watch.expect(0, BUILDS)
    held = hold(page, BUILDS)
    fill(page)
    press(page)
    held.lose()
    expect(page.get_by_role("alert")).to_contain_text("The server does not answer.")
    expect(page.get_by_role("alert")).to_contain_text("may have been started")
    assert site.store.get(1)
    press(page)
    expect(heading(page, "Build 1")).to_be_visible()
    assert site.store.get(2) is None

    page.goto(f"{site.url}/#/new")  # the same once more is another build
    fill(page)
    press(page)
    expect(heading(page, "Build 2")).to_be_visible()


@pytest.mark.parametrize("next_one", [None, "admin"])
def test_an_answer_after_the_form_was_left(signed_in, hold, next_one):
    page = signed_in("anna", "#/new")
    held = hold(page, BUILDS)
    fill(page)
    press(page)
    held.wait()
    page.get_by_role("link", name="Account").click()
    account_is_shown(page)
    if next_one:
        page.get_by_role("button", name="Sign out").click()
        sign_in(page, next_one)
    expected = "Builds" if next_one else "Account"
    expect(heading(page, expected)).to_be_visible()
    held.release()
    expect(heading(page, expected)).to_be_visible()
    assert "builds/" not in page.url


def test_something_else_after_a_lost_answer(site, signed_in, watch, hold):
    page = signed_in("anna", "#/new")
    watch.expect(0, BUILDS)
    held = hold(page, BUILDS)
    fill(page)
    press(page)
    held.lose()
    expect(page.get_by_role("alert")).to_contain_text("The server does not answer.")
    page.get_by_label("Command", exact=True).fill("other")
    press(page)
    expect(heading(page, "Build 2")).to_be_visible()
    assert stored(site, 2)["command"] == ["other"]


def test_a_double_click(site, signed_in):
    page = signed_in("anna", "#/new")
    posts = sent(page)
    fill(page)
    page.get_by_role("button", name="Start the build").dblclick()
    expect(heading(page, "Build 1")).to_be_visible()
    assert posts == [BUILDS]


def test_start_again(site, builds, signed_in):
    build_id = builds.finished(github=True, command=("python", "a b.py"))
    page = signed_in("anna", f"#/builds/{build_id}")
    page.get_by_role("link", name="Start again").click()
    expect(heading(page, "New build")).to_be_visible()
    expect(page.get_by_label("Project")).to_have_value("example")
    expect(page.get_by_label("Branch, tag or commit")).to_have_value(COMMIT)
    expect(page.get_by_label("Command", exact=True)).to_have_value("python 'a b.py'")
    assert arguments(page) == ["python", "a b.py"]
    press(page)
    expect(heading(page, f"Build {build_id + 1}")).to_be_visible()
    assert stored(site, build_id + 1)["source"]["ref"] == COMMIT


def test_has_it_passed(site, builds, signed_in, watch):
    build_id = builds.finished()
    page = signed_in("anna", "#/new")
    watch.expect(404, PASSES)
    fill(page)
    press(page, "Has it passed?")
    expect(page.get_by_text(f"Yes, build {build_id} passed")).to_be_visible()
    page.get_by_label("Command", exact=True).fill("other")
    expect(page.get_by_text("Yes, build")).to_be_hidden()
    press(page, "Has it passed?")
    expect(page.get_by_text(NO_PASS)).to_be_visible()
    page.get_by_label("Command", exact=True).fill("test")
    press(page, "Has it passed?")
    page.get_by_role("link", name=f"build {build_id}").click()
    expect(heading(page, f"Build {build_id}")).to_be_visible()


def test_a_server_that_is_busy(signed_in, watch):
    page = signed_in("anna", "#/new")
    asked = []

    def busy(route):
        asked.append(route.request.url)
        route.fulfill(
            status=503, headers={"Retry-After": "1"}, json={"error": "the server is stopping"}
        )

    page.route(f"**{PASSES}?*", busy)
    page.route(f"**{BUILDS}", busy)
    watch.expect(503, PASSES)
    watch.expect(503, BUILDS)
    fill(page)
    press(page, "Has it passed?")
    expect(page.get_by_text("the server is stopping: try again shortly")).to_be_visible()
    press(page)
    alert = page.get_by_role("alert")
    expect(alert).to_contain_text("the server is stopping: try again shortly")
    button = page.get_by_role("button", name=re.compile("Start the build"))
    expect(button).to_have_text("Start the build (wait 1 s)")
    expect(button).to_have_text("Start the build")
    assert len(asked) == 2  # each once


def test_a_ref_that_github_does_not_know(site, signed_in, watch):
    """The client's advice to use --files is of no use here."""
    site.server.github.failure = NOT_FOUND.format(what="owner/name@main")
    page = signed_in("anna", "#/new")
    watch.expect(422, BUILDS)
    watch.expect(422, PASSES)
    fill(page)
    press(page)
    alert = page.get_by_role("alert")
    expect(alert).to_contain_text("owner/name@main was not found on GitHub: push it first (GitHub")
    expect(alert).not_to_contain_text("--files")
    press(page, "Has it passed?")
    expect(page.get_by_text("was not found on GitHub: push it first (")).to_have_count(2)
    expect(page.get_by_text("--files")).to_have_count(0)


def test_a_project_without_github(signed_in):
    page = signed_in("anna", "#/new")
    page.get_by_label("Project").select_option("local")
    expect(page.get_by_text("has no GitHub repository")).to_be_visible()
    expect(page.get_by_role("button", name="Start the build")).to_be_hidden()
    expect(page.get_by_role("button", name="Has it passed?")).to_be_hidden()
    expect(page.get_by_label("Branch, tag or commit")).to_be_hidden()
    command = page.get_by_label("Command", exact=True)
    line = page.get_by_label("Command to copy")
    expect(line).to_have_count(0)
    command.fill("python a.py")
    expect(line).to_have_value("localmason run --project local --files . -- python a.py")
    expect(command).to_be_focused()
    command.fill("a && echo $HOME")
    expect(line).to_have_value("localmason run --project local --files . -- a '&&' echo '$HOME'")
    command.fill('a "b')
    expect(page.locator(".secret")).to_have_count(0)
    command.fill("""a "it's\"""")
    expect(page.get_by_label("For PowerShell")).to_be_visible()
    expect(page.get_by_label("For Git Bash, Linux and macOS")).to_be_visible()
    expect(line).to_have_count(0)
    expect(page.get_by_text("not for the Command Prompt")).to_be_visible()
    command.fill("""a 'b\\"'""")
    expect(page.get_by_label("For PowerShell")).to_have_count(0)
    expect(page.get_by_text("PowerShell cannot pass this command on")).to_be_visible()
    page.get_by_label("Project").select_option("example")
    expect(page.locator(".secret")).to_have_count(0)
    expect(page.get_by_role("button", name="Start the build")).to_be_visible()


COMMANDS = [
    ["a", "&&", "echo", "$HOME", "$(x)", "`x`", "*", "a\\b", "x;y|z>w", "%PATH%", "#a", "~", "@a"],
    ["python", "-c", "-a.b", "--x:y", "a,b", "1.50", "{1}", "(2)", "a b", "!x", "ü"],
    [
        "a",
        "",
        "it's",
        'say "x"',
        'it\'s "x" \\',
        'x" y z',
        '" ',
        ' "" b "c" d',
        '{"a b": "c"}',
        '"',
    ],
    ["a b\\", "\\\\", "", "--", "a\\b c"],
    ["a", "", "it's", 'say "x"', 'it\'s "x" \\', 'a\\"b c\\', "a b\\", "\\\\", "", "--"],
    ["a", 'x" y z', '" ', ' "" b "c" d\\\\" e', '{"a b": "c"}', '"'],
    ["python", "-c", "print('a')\nprint(\"$b\")\n"],
    ["--%", "a b", "%PATH%", "a | echo X"],
    ["=a", "a=b"],
    ["a", "\u2018x\u2019 b", "/work/venv/bin/python", "--a=/b c"],
]


def shells():
    """[name, program, whether it is PowerShell] of those that are on this computer."""
    found = [(name, shutil.which(name), True) for name in ("powershell", "pwsh")]
    if os.name == "nt":  # where "bash" may be that of another system
        git = shutil.which("git")
        bash = Path(git).parents[1] / "bin" / "bash.exe" if git else None
        found.append(("bash", bash if bash and bash.exists() else None, False))
    else:
        found.append(("sh", shutil.which("sh"), False))
    return [shell for shell in found if shell[1]]


@pytest.mark.parametrize("command", COMMANDS, ids=range(len(COMMANDS)))
def test_shells_read_the_line_as_it_is_meant(signed_in, tmp_path, command):
    page = signed_in("anna")
    lines = dict(
        page.evaluate(
            "command => import('/page/newbuild.js').then(({ toCopy }) => toCopy('local', command))",
            command,
        )
    )
    tell = tmp_path / "tell.py"
    tell.write_text(
        "import json, pathlib, sys\n"
        "pathlib.Path(__file__).with_name('told').write_text(json.dumps(sys.argv[1:]))\n"
    )
    assert shells()
    for name, program, is_powershell in shells():
        if is_powershell and any('\\"' in argument for argument in command):
            assert list(lines) == ["For Git Bash, Linux and macOS"]
            continue
        line = (
            lines.get("Command to copy")
            or lines["For PowerShell" if is_powershell else "For Git Bash, Linux and macOS"]
        )
        assert line.count("localmason run ") == 1
        call = f"'{Path(sys.executable).as_posix()}' '{tell.as_posix()}' run "
        line = line.replace("localmason run ", f"& {call}" if is_powershell else call)
        script = tmp_path / ("line.ps1" if is_powershell else "line.sh")
        script.write_bytes(line.encode("utf-8-sig" if is_powershell else "utf-8"))
        before = ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File"] if is_powershell else []
        subprocess.run([program, *before, str(script)], check=True, timeout=60, cwd=tmp_path)
        told = json.loads((tmp_path / "told").read_text())
        assert told == ["run", "--project", "local", "--files", ".", "--", *command], (name, line)
        (tmp_path / "told").unlink()


def test_a_command_that_cannot_be_kept(site, builds, signed_in):
    build_id = builds.finished(github=True, command=("echo", "a\r\nb"))
    page = signed_in("anna", f"#/new/{build_id}")
    note = page.get_by_text(f"not exactly the one of build {build_id}")
    expect(note).to_be_visible()
    other = builds.finished(github=True, command=("echo", "a\nb"))
    page.goto(f"{site.url}/#/new/{other}")
    expect(page.get_by_label("Command", exact=True)).to_have_value("echo 'a\nb'")
    expect(note).to_have_count(0)


def test_the_projects_cannot_be_loaded(signed_in, watch):
    watch.expect(503, "/api/v1/projects")
    page = signed_in("anna", "#/account")
    page.route(
        "**/api/v1/projects", lambda route: route.fulfill(status=503, json={"error": "not now"})
    )
    page.goto(page.url.replace("#/account", "#/new"))
    expect(heading(page, "New build")).to_be_visible()
    expect(page.get_by_text("not now")).to_be_visible()
    again = page.get_by_role("button", name="Load the form again")
    expect(again).to_be_visible()
    page.unroute("**/api/v1/projects")
    again.click()
    expect(page.get_by_label("Project").locator("option")).to_have_count(3)
    expect(heading(page, "New build")).to_be_focused()

"""The queue over the API: who sees what of it, and who manages it."""

# ruff: noqa: F811 - the fixtures are imported
import logging
from datetime import UTC, datetime
from importlib.metadata import version

import pytest
from test_account_api import STOPS, Api, api, change_after_the_check  # noqa: F401
from test_app import WRONG, error_of, people, server  # noqa: F401
from test_engine import GIB, files_request

from localmason.protocol import State
from localmason.server import queue_api
from localmason.server.accounts import Role

NO_KEY_FOR_THIS = "sign in on the page for this: a key cannot do it"
ONLY_ADMINS = "only an admin can do this"
CHANGES = ("/queue/pause", "/queue/resume", "/builds/2/first")


@pytest.fixture
def annas_key(api):
    return api.server.store.accounts.create_key("laptop2", "anna")


@pytest.fixture
def busy(api):
    """Build 1 of bob runs. Waiting: 2 of carl, 3 of bob and 4 of carl."""
    server = api.server
    server.limits(max_running=1)
    server.restart()
    api.__init__(server, api.keys)
    server.runner.script(1, 1, block=True)
    for name in ("bob", "carl", "bob", "carl"):
        caller = server.store.accounts.identify(api.keys[name])
        server.engine.submit(files_request(), caller, server.zip())
    server.until_started(1)
    return api


def seen(response):
    """The running and the queued builds, these with their positions."""
    assert response.status_code == 200, response.text
    answer = response.json()
    queued = [(build["id"], build["position"]) for build in answer["queued"]]
    return [build["id"] for build in answer["running"]], queued


def test_the_queue_for_a_user(busy, annas_key):
    answer = busy("GET", "/queue", "bob")
    assert seen(answer) == ([1], [(3, 2)])
    assert answer.json()["paused"] is False and answer.json()["server"] is None
    assert answer.json()["version"] == version("localmason")
    busy.server.engine.pause("anna", lambda: None)
    answer = busy("GET", "/queue", "carl")
    assert seen(answer) == ([], [(2, 1), (4, 3)])
    assert answer.json()["paused"] is True and answer.json()["server"] is None
    assert "anna" not in answer.text
    answer = busy("GET", "/queue", annas_key)
    assert seen(answer) == ([], [])
    assert answer.json()["paused"] is True and answer.json()["server"] is None


def test_the_queue_for_an_admin(busy):
    config, project = busy.server.config, busy.server.config.projects["example"]
    answer = busy("GET", "/queue", "anna")
    assert seen(answer) == ([1], [(2, 1), (3, 2), (4, 3)])
    assert answer.json()["server"] == {
        "paused_by": None,
        "paused_since": None,
        "cpus": project.cpus,
        "all_cpus": config.build_cpus,
        "memory": project.memory,
        "all_memory": config.build_memory,
        "free_disk": 100 * GIB,
    }
    before = datetime.now(UTC)
    busy.server.engine.pause("eve", lambda: None)
    busy.server.free = OSError("stale file handle")
    answer = busy("GET", "/queue", "anna").json()
    assert answer["paused"] is True
    assert (answer["server"]["paused_by"], answer["server"]["free_disk"]) == ("eve", None)
    since = datetime.fromisoformat(answer["server"]["paused_since"])
    assert before <= since <= datetime.now(UTC)


def test_an_admin_manages_the_queue(busy, caplog):
    caplog.set_level(logging.INFO)

    def logged():
        lines = [r.getMessage() for r in caplog.records if r.name == queue_api.__name__]
        caplog.clear()
        return lines

    for _ in range(2):
        answer = busy("POST", "/queue/pause", "anna")
        assert seen(answer) == ([1], [(2, 1), (3, 2), (4, 3)])
        assert answer.json()["paused"] and answer.json()["server"]["paused_by"] == "anna"
    assert logged() == ["anna paused the queue"]  # the second time changed nothing
    moved = busy("POST", "/builds/4/first", "anna")
    assert moved.status_code == 200
    assert (moved.json()["id"], moved.json()["position"]) == (4, 1)
    assert logged() == ["anna moved build 4 to the front"]
    assert seen(busy("GET", "/queue", "anna")) == ([1], [(4, 1), (2, 2), (3, 3)])
    for _ in range(2):
        answer = busy("POST", "/queue/resume", "anna")
        assert answer.json()["paused"] is False
        assert answer.json()["server"]["paused_since"] is None
    assert logged() == ["anna resumed the queue"]
    busy.server.runner.release(1, 1)
    for build_id in (2, 3, 4):
        busy.server.finished(build_id)
    assert [s.build_id for s in busy.server.runner.started] == [1, 4, 2, 3]


@pytest.mark.parametrize("path", CHANGES)
def test_only_a_signed_in_admin_manages_the_queue(busy, annas_key, path):
    bob = busy.signed_in("dora", projects=["example"])
    for key in (None, WRONG):
        assert busy("POST", path, key).status_code == 401
    for key in ("bob", annas_key):
        assert error_of(busy("POST", path, key), 403) == NO_KEY_FOR_THIS
    assert error_of(busy("POST", path, bob), 403) == ONLY_ADMINS
    assert busy.server.store.paused() is None
    assert [view.id for view in busy.server.store.queued()] == [2, 3, 4]


@pytest.mark.parametrize(("stop", "status"), [("disabled", 401), ("demoted", 403)])
@pytest.mark.parametrize("path", CHANGES)
def test_an_admin_who_was_just_disabled_cannot_pause(busy, monkeypatch, caplog, path, stop, status):
    """Nor do anything else to the queue."""
    caplog.set_level(logging.INFO)
    store = busy.server.store
    store.accounts.create_user("eve", Role.ADMIN)  # as the last admin has to stay one
    if path == "/queue/resume":
        store.pause("eve")
    paused = store.paused()
    change_after_the_check(busy, monkeypatch, STOPS[stop])
    assert error_of(busy("POST", path, "anna"), status)
    assert store.paused() == paused
    assert [view.id for view in store.queued()] == [2, 3, 4]
    assert not [r for r in caplog.records if r.name == queue_api.__name__]


def test_moving_what_is_not_queued(busy):
    refused = busy("POST", "/builds/1/first", "anna")
    assert error_of(refused, 409) == "build 1 is not queued any more: running"
    assert error_of(busy("POST", "/builds/99/first", "anna"), 404) == "there is no build 99"


def test_projects_are_those_one_may_use(api):
    api.server.project("other", github=None)
    api.app = Api(api.server, api.keys).app
    example, other = (
        {"name": "example", "github": "owner/name"},
        {"name": "other", "github": None},
    )
    assert api("GET", "/projects", "bob").json() == [example]
    assert api("GET", "/projects", "carl").json() == [example, other]
    assert api("GET", "/projects", "anna").json() == [example, other]
    assert api("GET", "/projects").status_code == 401


def test_finished_builds_only(busy):
    def ids(key, query=""):
        response = busy("GET", f"/builds?finished=true{query}", key)
        assert response.status_code == 200, response.text
        return [build["id"] for build in response.json()]

    for build_id in (2, 3):
        busy.server.engine.cancel(build_id, busy.server.store.accounts.identify(busy.keys["anna"]))
    assert busy.server.view(1).state == State.RUNNING
    assert ids("anna") == [3, 2]
    assert ids("anna", "&user=carl") == [2]
    assert ids("anna", "&user=nobody") == []
    assert ids("bob") == ids("bob", "&user=bob") == [3]
    assert ids("bob", "&user=carl") == []
    unfiltered = busy("GET", "/builds?user=carl", "anna").json()
    assert [build["id"] for build in unfiltered] == [4, 2]


def test_regular_requests_of_the_page_are_not_logged(api, caplog):
    caplog.set_level(logging.DEBUG)
    server = api.server
    build_id = server.engine.submit(
        files_request(), server.store.accounts.identify(api.keys["bob"]), server.zip()
    )[0].id
    server.finished(build_id)

    def level(path, key, method="GET"):
        caplog.clear()
        api(method, path, key)
        [record] = [r for r in caplog.records if r.name == "localmason.server.http"]
        return record.levelno

    build = f"/builds/{build_id}"
    for path in ("/queue", "/builds", "/builds?finished=true", build, f"{build}/logs"):
        assert level(path, "anna") == logging.DEBUG
        assert level(path, "bob") == logging.INFO  # a key
        assert level(path, WRONG) == logging.INFO
    assert level("/storage", "anna") == logging.DEBUG
    for path in ("/builds/99", "/builds/99/logs", "/builds?limit=0", "/projects", "/users"):
        assert level(path, "anna") == logging.INFO
    assert level("/queue/pause", "anna", "POST") == logging.INFO

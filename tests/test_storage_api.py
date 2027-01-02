"""Package caches and images over the API."""

# ruff: noqa: F811 - the fixtures are imported
import errno
import logging
import os
import threading
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest
from test_account_api import STOPS, api, change_after_the_check  # noqa: F401
from test_app import WRONG, error_of, people, server  # noqa: F401
from test_engine import GIB, PATIENCE, until
from test_storage import image, package_of, store_of

from localmason.server import storage_api
from localmason.server.accounts import Role

NO_KEY_FOR_THIS = "sign in on the page for this: a key cannot do it"
ONLY_ADMINS = "only an admin can do this"
OLD, NEW = image(1, created=1), image(2, names=("localmason:2",), kind="server", created=5)
CHANGES = ("/storage/caches/example", "/storage/packages", f"/storage/images/{OLD.id}")


@pytest.fixture
def full(api):
    """A server with something of each kind."""
    server = api.server
    server.limits(packages_limit=50 * GIB)
    package_of(server)
    package_of(server, "gone")
    store_of(server)
    server.restart()
    server.runner.image_list = replace(server.runner.image_list, images=(OLD, NEW), own=NEW.id)
    api.__init__(server, api.keys)
    return api


@pytest.fixture
def annas_key(api):
    return api.server.store.accounts.create_key("laptop2", "anna")


def look(api):
    response = api("GET", "/storage", "anna")
    assert response.status_code == 200, response.text
    return response.json()


def logged(caplog):
    lines = [r.getMessage() for r in caplog.records if r.name == storage_api.__name__]
    caplog.clear()
    return lines


def test_what_there_is(full):
    until(lambda: full.server.engine.packages().size)
    until(lambda: all(cache.size for cache in full.server.engine.caches()))
    found = look(full)
    example, gone = found["caches"]
    assert example.keys() == {"project", "size", "last_used", "configured", "clearing"}
    assert (example["project"], example["configured"], example["clearing"]) == (
        "example",
        True,
        False,
    )
    assert example["size"] >= 5000
    assert datetime.fromisoformat(example["last_used"]) == full.server.now
    assert (gone["project"], gone["configured"]) == ("gone", False)
    size = found["packages"].pop("size")
    assert size >= 5000 and found["packages"] == {"limit": 50 * GIB, "clearing": False}
    assert found["images"] == [
        {
            "id": NEW.id,
            "names": ["localmason:2"],
            "size": 1000,
            "created_at": "2027-01-06T00:00:00Z",
            "kind": "server",
            "kept": "the server runs it",
        },
        {
            "id": OLD.id,
            "names": ["localmason-x:1"],
            "size": 1000,
            "created_at": "2027-01-02T00:00:00Z",
            "kind": "build",
            "kept": None,
        },
    ]
    assert found["other_server"] is False and found["images_error"] is None


def test_without_docker_the_caches_are_still_shown(full, monkeypatch):
    full.server.runner.failing.add("images")
    found = look(full)
    assert found["images"] == [] and "told to fail: images" in found["images_error"]
    assert [cache["project"] for cache in found["caches"]] == ["example", "gone"]
    over = threading.Event()
    monkeypatch.setattr(storage_api, "PATIENCE", 0.05)
    monkeypatch.setattr(full.server.runner, "images", lambda: over.wait(PATIENCE))
    try:
        found = look(full)
    finally:
        over.set()
    assert found["images_error"] == "Docker does not answer" and len(found["caches"]) == 2


def test_another_server(full):
    runner = full.server.runner
    runner.image_list = replace(runner.image_list, other_server=True)
    found = look(full)
    assert found["other_server"] is True
    assert {i["kept"] for i in found["images"]} == {"another LocalMason server runs here"}


def test_without_a_package_cache(api):
    assert look(api)["packages"] is None
    refused = api("DELETE", "/storage/packages", "anna")
    assert "switched off" in error_of(refused, 409)


def test_an_admin_cleans_up(full, caplog):
    caplog.set_level(logging.INFO)
    data = full.server.data
    for path in CHANGES:
        response = full("DELETE", path, "anna")
        assert (response.status_code, response.content) == (204, b""), response.text
    assert logged(caplog) == [
        "anna asked to clear the package cache of project example",
        "anna asked to clear the package cache of all projects",
        f"anna deleted the image {OLD.id}",
    ]
    until(lambda: not (data / "cache" / "example").exists())
    until(lambda: not (data / "packages" / "package").exists())
    assert (data / "cache" / "gone" / "package").exists()
    assert [each["id"] for each in look(full)["images"]] == [NEW.id]


def test_a_cache_that_is_being_cleared(full, caplog):
    caplog.set_level(logging.INFO)
    full.server.runner.script(1, 1, block=True)
    full.server.submit()
    full.server.until_started(1)
    for _ in range(2):
        assert full("DELETE", CHANGES[0], "anna").status_code == 204
    assert len(logged(caplog)) == 1  # the second time changed nothing
    assert [cache["clearing"] for cache in look(full)["caches"]] == [True, False]
    full.server.runner.release(1, 1)
    until(lambda: not look(full)["caches"][0]["clearing"])


@pytest.mark.parametrize("path", CHANGES)
def test_only_a_signed_in_admin_cleans_up(full, annas_key, path):
    dora = full.signed_in("dora", projects=["example"])
    for method, where in (("DELETE", path), ("GET", "/storage")):
        for key in (None, WRONG):
            assert full(method, where, key).status_code == 401
        for key in ("bob", annas_key):
            assert error_of(full(method, where, key), 403) == NO_KEY_FOR_THIS
        assert error_of(full(method, where, dora), 403) == ONLY_ADMINS
    assert full.server.store.cleanups() == set()
    assert full.server.runner.image_list.images == (OLD, NEW)


@pytest.mark.parametrize(("stop", "status"), [("disabled", 401), ("demoted", 403)])
@pytest.mark.parametrize("path", CHANGES)
def test_an_admin_who_was_just_disabled_cleans_up_nothing(
    full, monkeypatch, caplog, path, stop, status
):
    caplog.set_level(logging.INFO)
    full.server.store.accounts.create_user("eve", Role.ADMIN)  # as the last admin has to stay one
    change_after_the_check(full, monkeypatch, STOPS[stop])
    assert error_of(full("DELETE", path, "anna"), status)
    assert full.server.store.cleanups() == set() and logged(caplog) == []
    assert full.server.runner.image_list.images == (OLD, NEW)


def test_a_cache_that_can_never_be_cleared(full, monkeypatch):
    """The second time, the answer says why."""

    def fail(path, target):
        raise OSError(errno.EBUSY, os.strerror(errno.EBUSY))

    monkeypatch.setattr(type(Path()), "rename", fail)
    assert full("DELETE", "/storage/caches/example", "anna").status_code == 204
    until(lambda: full.server.store.cleanups() == set())
    again = full("DELETE", "/storage/caches/example", "anna")
    assert os.strerror(errno.EBUSY) in error_of(again, 409)
    assert not any(cache["clearing"] for cache in look(full)["caches"])


def test_what_cannot_be_deleted(full, caplog):
    caplog.set_level(logging.INFO)
    full.server.runner.kept[NEW.id] = "the server runs it"
    kept = full("DELETE", f"/storage/images/{NEW.id}", "anna")
    assert error_of(kept, 409) == "the server runs it"
    unknown = full("DELETE", f"/storage/images/{image(9).id}", "anna")
    assert error_of(unknown, 404) == "LocalMason has no such image"
    for name in ("localmason:2", OLD.id[:20], OLD.id[7:]):
        assert error_of(full("DELETE", f"/storage/images/{name}", "anna"), 422)
    missing = full("DELETE", "/storage/caches/nobody", "anna")
    assert error_of(missing, 404) == "there is no package cache of 'nobody'"
    full.server.runner.failing.add("delete_image")
    response = full("DELETE", f"/storage/images/{OLD.id}", "anna")
    assert "told to fail" in error_of(response, 503)
    assert "Retry-After" not in response.headers  # which means that nothing was done
    assert logged(caplog) == [] and len(full.server.runner.image_list.images) == 2

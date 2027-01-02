"""What may be cleaned up, and that the engine does it without harm to a build."""

# ruff: noqa: F811 - the fixtures are imported
import errno
import logging
import os
import threading
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_engine import (  # noqa: F401
    FAST,
    GIB,
    NEVER_AGAIN,
    PATIENCE,
    PROJECT,
    WITHOUT,
    caching,
    idle,
    owner,
    server,
    told_of_cache,
    until,
    used,
    write_large,
)

from localmason.protocol import State
from localmason.server import engine as engine_module
from localmason.server import storage
from localmason.server.engine import ConflictError
from localmason.server.runner import RunnerError
from localmason.server.storage import (
    PACKAGES,
    Cache,
    Image,
    ImageList,
    cache_names,
    cache_target,
    kept_because,
    project_of,
)
from localmason.server.store import Store

ASKED = "waiting until the project's package cache is cleared, as an admin asked"
CANNOT = "the server cannot clear the project's package cache, as an admin asked"
DELETING = "waiting until an image is deleted"
DAY = timedelta(days=1)


def allowed():
    """The check of the caller, which passes."""


# Which images are kept


def image(number, kind="build", names=("localmason-x:1",), used=False, created=0):
    when = datetime(2027, 1, 1, tzinfo=UTC) + created * DAY
    return Image(f"sha256:{number:064x}", names, 1000, when, kind, used)


def test_the_reasons_come_in_their_order():
    own = image(1, "server", used=True, created=3)
    back = image(2, "server", used=True, created=2)
    build = image(3, used=True)
    foreign = image(4, used=True)
    free, older = image(5), image(6, "server", created=1)
    images = (older, back, own, build, foreign, free)
    projects = {
        "b": replace(PROJECT, image=build.id),
        "a": replace(PROJECT, image=build.id),
        "c": replace(PROJECT, image=back.id),
        "d": replace(PROJECT, image=own.id),
    }

    def reasons(**settings):
        found = ImageList(images, **{"other_server": False, "own": own.id, **settings})
        return list(kept_because(found, projects).values())

    assert reasons() == [
        None,
        "the way back to the version before",
        "the server runs it",
        "project a uses it",
        "a container uses it",
        None,
    ]
    assert reasons(own=None) == [storage.UNKNOWN_SERVER] * 6
    assert reasons(own=None, other_server=True) == ["another LocalMason server runs here"] * 6


def test_two_ways_back_of_the_same_moment_are_both_kept():
    images = (image(1, "server", created=3), image(2, "server"), image(3, "server"))
    kept = kept_because(ImageList(images, False, images[0].id), {})
    assert list(kept.values()) == [storage.SERVER_RUNS_IT, storage.WAY_BACK, storage.WAY_BACK]


def test_what_the_running_server_has_loaded_is_kept():
    """Which may be another configuration than the one that is looked at."""
    own, named, loaded, used = (
        image(1, "server"),
        image(2),
        image(3, used=True),
        image(4, used=True),
    )
    free = image(5)
    found = ImageList((own, named, loaded, used, free), False, own.id)
    projects = {"a": replace(PROJECT, image=named.id)}
    first = ["the server runs it", "project a uses it"]
    kept = kept_because(found, projects, [named.id, loaded.id])
    assert list(kept.values()) == [
        *first,
        "the running server uses it until it is restarted",
        "a container uses it",
        None,
    ]
    unknown = list(kept_because(found, projects, None).values())
    assert unknown == [*first, *["a container uses it"] * 2, storage.NEVER_STARTED]


def test_a_server_stores_the_images_that_it_has_loaded(idle):
    idle.project("other", image=image(7).id)
    idle.limits(server_image=image(8).id)
    idle.start()
    assert idle.store.loaded_images() == {PROJECT.image, image(7).id, image(8).id}
    idle.close()
    idle.project("other", image=image(9).id)
    idle.limits(server_image=None)
    idle.start()
    assert idle.store.loaded_images() == {PROJECT.image, image(9).id}


def test_the_targets_of_cleanups():
    for name in ("example", "packages", "a.b-c_d"):
        assert project_of(cache_target(name)) == name and cache_target(name) != PACKAGES
    assert project_of(PACKAGES) is None


def test_only_folders_with_the_name_of_a_project_are_caches(tmp_path):
    for name in ("b", "a", ".hidden", "with space"):
        (tmp_path / name).mkdir()
    (tmp_path / "file").write_bytes(b"")
    assert cache_names(tmp_path) == ["a", "b"]


# Clearing the cache of a project


def package_of(server, project="example"):
    """A file in the cache of a project."""
    package = server.data / "cache" / project / "package"
    package.parent.mkdir(parents=True, exist_ok=True)
    package.write_bytes(b"x" * 5000)
    return package


def clear(server, project="example"):
    return server.engine.clear_cache(project, allowed)


def cache_of(server, project="example") -> Cache:
    [found] = [cache for cache in server.engine.caches() if cache.project == project]
    return found


def test_a_running_build_outlives_the_clearing_of_its_cache(idle):
    idle.runner.script(1, 1, block=True)
    idle.start().submit()
    idle.until_started(1)
    package = package_of(idle)
    assert clear(idle) and not clear(idle)  # the second time it was asked already
    idle.submit()
    idle.until_waiting(2, ASKED)
    looks = idle.looks
    until(lambda: idle.looks > looks + 20)  # the cache thread and others had their turns
    assert package.exists() and cache_of(idle).clearing
    assert idle.view(1).state == State.RUNNING and idle.runner.find(1, 1) == "running"
    idle.runner.release(1, 1)
    assert idle.result(1) == (State.PASSED, 0, None)
    assert idle.finished(2).state == State.PASSED
    assert not package.exists() and not cache_of(idle).clearing
    until(lambda: idle.files_left() == [])


def test_other_projects_pass_a_cache_that_is_cleared(idle):
    idle.project("other")
    idle.runner.script(1, 1, block=True)
    idle.start().submit()
    idle.until_started(1)
    clear(idle)
    for project in ("example", "other", "example"):
        idle.submit(project)
    assert idle.finished(3).state == State.PASSED
    for build_id in (2, 4):
        idle.until_waiting(build_id, ASKED)
        assert idle.started(build_id) == []
    idle.runner.release(1, 1)
    for build_id in (2, 4):
        assert idle.finished(build_id).state == State.PASSED


def test_builds_ahead_do_not_count_those_that_wait_for_a_cache(idle):
    idle.project("large", cpus=13, memory=30 * GIB)
    idle.runner.script(1, 1, block=True)
    idle.start().submit()
    idle.until_started(1)
    clear(idle)
    idle.submit()
    idle.submit("large")
    idle.until_waiting(2, ASKED)
    idle.until_waiting(3)
    idle.engine.pause("anna", allowed)
    idle.until_waiting(2, "the queue is paused")
    idle.engine.resume(allowed)
    idle.until_waiting(2, ASKED)
    idle.runner.release(1, 1)
    for build_id in (2, 3):
        assert idle.finished(build_id).state == State.PASSED


def test_a_cleanup_outlives_a_restart(idle):
    idle.runner.script(1, 1, block=True)
    idle.start().submit()
    idle.until_started(1)
    package = package_of(idle)
    clear(idle)
    idle.submit()
    idle.restart()
    idle.until_waiting(2, ASKED)
    assert package.exists() and cache_of(idle).clearing
    idle.runner.release(1, 1)
    assert idle.result(1) == (State.PASSED, 0, None)
    assert idle.finished(2).state == State.PASSED and not package.exists()


def test_a_cleanup_that_another_process_asks_for(server):
    """As localmason-admin does."""
    package = package_of(server)
    with closing(Store(server.data / "localmason.db")) as other:
        other.ask_cleanup(cache_target("example"))
    until(lambda: not package.exists())
    until(lambda: server.store.cleanups() == set())


def test_no_cache_goes_before_the_containers_are_known(idle):
    """One that the last server left may still be using it."""
    idle.runner.failing.add("labelled")
    idle.start()
    package = package_of(idle)
    clear(idle)
    idle.submit()
    idle.until_waiting(1, "waiting for Docker to answer")
    assert package.exists()
    idle.runner.failing.clear()
    until(lambda: not package.exists())
    assert idle.finished(1).state == State.PASSED


def test_a_cache_that_cannot_be_cleared_is_tried_again(server, monkeypatch, caplog):
    package, path = package_of(server), type(server.data)
    other = package_of(server, "other")
    rename, tries = path.rename, []

    def fail(self, target):
        if self.name != "example":
            return rename(self, target)
        tries.append(self)
        raise PermissionError("held by something")

    monkeypatch.setattr(path, "rename", fail)
    clear(server)
    clear(server, "other")
    until(lambda: len(tries) > 3 and not other.exists())
    assert package.exists() and caplog.text.count("held by something") == 1
    server.submit()
    server.until_waiting(1, CANNOT)
    monkeypatch.setattr(path, "rename", rename)
    assert server.finished(1).state == State.PASSED and not package.exists()


@pytest.fixture
def mounted(monkeypatch):
    """Makes it impossible to move folders of a name away, as if a disk were mounted there."""
    path, names = type(Path()), {}
    rename = path.rename

    def fail(self, target):
        if code := names.get(self.name):
            raise OSError(code, os.strerror(code))
        return rename(self, target)

    monkeypatch.setattr(path, "rename", fail)
    return names


@pytest.mark.parametrize("code", [errno.EBUSY, errno.EXDEV])
def test_builds_do_not_wait_for_a_cache_that_can_never_be_cleared(idle, mounted, caplog, code):
    idle.runner.script(1, 1, block=True)
    idle.start().submit()
    idle.until_started(1)
    package = package_of(idle)
    mounted["example"] = code
    clear(idle)
    idle.submit()
    idle.until_waiting(2, ASKED)
    idle.runner.release(1, 1)
    assert idle.finished(2).state == State.PASSED
    assert package.exists() and idle.store.cleanups() == set()
    assert not cache_of(idle).clearing
    [said] = [text for text in caplog.messages if os.strerror(code) in text]
    assert "project example" in said
    idle.restart()
    idle.submit()
    assert idle.finished(3).state == State.PASSED


def test_who_asks_again_is_told_why_a_cache_cannot_be_cleared(server, mounted):
    package = package_of(server)
    mounted["example"] = errno.EBUSY
    clear(server)
    until(lambda: server.store.cleanups() == set())
    for _ in range(2):
        with pytest.raises(ConflictError, match=os.strerror(errno.EBUSY)):
            clear(server)
    assert server.store.cleanups() == set() and package.exists()
    mounted.clear()  # the disk was taken away
    assert clear(server)
    assert not package.exists() and server.store.cleanups() == set()


def test_who_asks_again_while_a_build_uses_the_cache(idle, mounted):
    """It cannot be told at once then, and is asked for as the first time."""
    idle.runner.script(1, 1, block=True)
    package = package_of(idle)
    mounted["example"] = errno.EBUSY
    idle.start()
    clear(idle)
    until(lambda: idle.store.cleanups() == set())
    idle.submit()
    idle.until_started(1)
    assert clear(idle) and not clear(idle) and cache_of(idle).clearing
    mounted.clear()
    idle.runner.release(1, 1)
    until(lambda: not package.exists())


@pytest.mark.parametrize("name", ["..", ".", "", "nobody", "../cache/example"])
def test_what_is_not_a_cache_is_not_cleared(server, name):
    package = package_of(server)
    with pytest.raises(KeyError):
        clear(server, name)
    assert server.store.cleanups() == set() and package.exists()
    server.store.ask_cleanup(cache_target(name))  # whoever wrote that
    until(lambda: server.store.cleanups() == set())
    assert package.exists() and (server.data / "localmason.db").exists()


def test_the_caller_is_checked_before_a_cache_goes(server):
    def refuse():
        raise PermissionError

    package_of(server)
    for change in (
        lambda: server.engine.clear_cache("example", refuse),
        lambda: server.engine.delete_image(image(1).id, refuse),
    ):
        with pytest.raises(PermissionError):
            change()
    assert server.store.cleanups() == set() and not server.runner.deleting.is_set()


# What is not used for long


def test_a_cache_goes_after_sixty_days_and_not_before(server, caplog):
    caplog.set_level(logging.INFO)
    assert server.finished(server.submit()).state == State.PASSED
    package = package_of(server)
    assert cache_of(server).last_used == server.now
    server.now += 60 * DAY - timedelta(seconds=1)
    looks = server.looks
    until(lambda: server.looks > looks + 20)
    assert package.exists()
    server.now += timedelta(seconds=1)
    until(lambda: "the package cache of project example was not used for 60 days" in caplog.text)
    assert server.engine.caches() == [] and server.store.cache_uses() == {}


def test_an_unused_cache_that_cannot_be_moved_does_not_keep_the_others(server, monkeypatch, caplog):
    stuck, others = package_of(server, "b"), [package_of(server, name) for name in ("a", "c")]
    path = type(server.data)
    rename, tries = path.rename, []

    def fail(self, target):
        if self.name != "b":
            return rename(self, target)
        tries.append(self)
        raise PermissionError("held by something")

    monkeypatch.setattr(path, "rename", fail)
    for name in ("a", "b", "c"):
        server.store.note_cache_use(name, server.now)
    server.now += 60 * DAY
    until(lambda: len(tries) > 3 and not any(other.exists() for other in others))
    assert stuck.exists() and caplog.text.count("held by something") == 1
    monkeypatch.setattr(path, "rename", rename)
    until(lambda: not stuck.exists())


def test_how_long_a_cache_is_kept_can_be_set(idle):
    idle.limits(cache_keep_days=2)
    package = package_of(idle, "no-longer-configured")
    idle.start()
    assert not cache_of(idle, "no-longer-configured").configured
    idle.now += 2 * DAY
    until(lambda: not package.exists())


def test_a_cache_in_use_is_not_too_old(idle):
    package = package_of(idle)
    idle.project(timeout=10**9)
    idle.limits(keep_days=1000)  # or the record of the build goes
    idle.runner.script(1, 1, block=True)
    idle.start().submit()
    idle.until_started(1)
    idle.now += 100 * DAY
    looks = idle.looks
    until(lambda: idle.looks > looks + 20)
    assert package.exists()
    idle.runner.release(1, 1)
    assert idle.finished(1).state == State.PASSED
    assert package.exists() and cache_of(idle).last_used == idle.now


def test_an_upgrade_counts_from_now(idle):
    package = package_of(idle)
    idle.start()
    first = idle.now
    assert cache_of(idle).last_used == first
    idle.now += 59 * DAY
    idle.restart()
    assert cache_of(idle).last_used == first  # a later start changes nothing
    assert package.exists()
    idle.now += DAY
    until(lambda: not package.exists())


# Sizes


def test_sizes_are_unknown_until_they_are_measured(idle, monkeypatch):
    package_of(idle)
    measure, go = engine_module.over_limit, threading.Event()

    def slow(*args):
        assert go.wait(PATIENCE)
        return measure(*args)

    monkeypatch.setattr(engine_module, "over_limit", slow)
    try:
        idle.start()
        assert cache_of(idle) == Cache("example", None, idle.now, True, False)
    finally:
        go.set()
    size = until(lambda: cache_of(idle).size)
    assert 5000 <= size < 50_000
    clear(idle)
    until(lambda: idle.engine.caches() == [])


# The package cache of all projects


def store_of(server):
    """A file in there."""
    package = server.data / "packages" / "package"
    package.parent.mkdir(parents=True, exist_ok=True)
    package.write_bytes(b"x" * 5000)
    return package


def test_the_package_cache_is_cleared(caching):
    package = store_of(caching)
    caching.start()
    size = until(lambda: caching.engine.packages().size)
    assert 5000 <= size < 50_000 and caching.engine.packages().limit == 50 * GIB
    looks = caching.runner.cache_looks
    assert caching.engine.clear_packages(allowed)
    until(lambda: not package.exists() and not caching.engine.packages().clearing)
    until(lambda: caching.runner.cache_looks > looks)  # it is started again
    assert caching.runner.cache_stops == 1 and package.parent.is_dir()
    until(lambda: caching.engine.packages().size in range(5000))
    caching.submit()
    caching.until_started(1)
    assert used(caching) == [True]


def test_a_build_that_uses_the_package_cache_goes_on(caching):
    """Others run without it at once meanwhile, so that it can be cleared at last."""
    caching.timing = replace(FAST, packages=NEVER_AGAIN)
    caching.runner.script(2, 1, block=True)
    package = store_of(caching)
    caching.start().submit()
    caching.until_started(1)
    caching.engine.clear_packages(allowed)
    caching.submit()
    caching.until_started(2)
    assert used(caching, 2) == [False] and WITHOUT in caching.text(2)
    assert package.exists() and caching.runner.cache_stops == 0
    assert caching.engine.packages().clearing and told_of_cache(caching)
    caching.restart()
    assert package.exists() and caching.runner.cache_stops == 0
    caching.runner.release(1, 1)
    assert caching.result(1) == (State.PASSED, 0, None) and used(caching) == [True, True]
    until(lambda: not package.exists())
    caching.runner.release(2, 1)
    assert caching.result(2) == (State.PASSED, 0, None)


def test_a_package_cache_that_does_not_stop_is_not_cleared(caching, caplog):
    package = store_of(caching)
    caching.runner.failing.add("stop_packages")
    caching.start()
    caching.engine.clear_packages(allowed)
    until(lambda: "told to fail: stop_packages" in caplog.text)
    assert package.exists() and caching.engine.packages().clearing
    caching.runner.failing.clear()
    until(lambda: not package.exists())


def test_a_package_cache_that_can_never_be_cleared_is_used_again(caching, mounted, caplog):
    package = store_of(caching)
    mounted["packages"] = errno.EBUSY
    caching.start()
    caching.engine.clear_packages(allowed)
    until(lambda: caching.store.cleanups() == set())
    assert package.exists() and not caching.engine.packages().clearing
    [said] = [text for text in caplog.messages if os.strerror(errno.EBUSY) in text]
    assert "all projects" in said
    caching.submit()
    caching.until_started(1)
    assert used(caching) == [True]


def test_a_package_cache_that_is_switched_off_and_can_never_be_cleared(caching, mounted):
    package = store_of(caching)
    mounted["packages"] = errno.EXDEV
    caching.store = None
    with closing(Store(caching.data / "localmason.db")) as store:
        store.ask_cleanup(PACKAGES)
    caching.limits(packages_limit=None)
    caching.start()
    until(lambda: caching.store.cleanups() == set())
    assert package.exists()


def test_a_package_cache_that_is_switched_off(caching):
    caching.runner.failing.add("stop_packages")
    package = store_of(caching)
    caching.start()
    caching.engine.clear_packages(allowed)
    caching.close()
    caching.limits(packages_limit=None)
    caching.runner.failing.clear()
    caching.start()
    until(lambda: not package.exists())  # as was still to be done
    assert caching.engine.packages() is None
    with pytest.raises(ConflictError, match="switched off"):
        caching.engine.clear_packages(allowed)


def test_a_project_can_be_named_packages(caching):
    package, store = package_of(caching, "packages"), store_of(caching)
    caching.start()
    clear(caching, "packages")
    until(lambda: not package.exists() and caching.store.cleanups() == set())
    assert store.exists() and caching.runner.cache_stops == 0


# Deleting an image


@pytest.fixture
def deleting(server):
    """A server that is about to delete an image, and waits for Docker."""
    runner, ends = server.runner, []
    runner.image_list = replace(runner.image_list, images=(image(1), image(2)))
    runner.may_delete.clear()

    def delete():
        try:
            server.engine.delete_image(image(1).id, allowed)
            ends.append(None)
        except Exception as error:
            ends.append(error)

    thread = threading.Thread(target=delete, daemon=True)
    server.ends = ends
    thread.start()
    assert runner.deleting.wait(PATIENCE)
    yield server
    runner.may_delete.set()
    thread.join(PATIENCE)


def test_no_build_starts_while_its_image_goes(deleting):
    deleting.submit()
    deleting.submit()
    deleting.until_waiting(1, DELETING)
    deleting.until_waiting(2, DELETING)
    with pytest.raises(ConflictError, match="^another image is being deleted$"):
        deleting.engine.delete_image(image(2).id, allowed)
    assert deleting.started(1) == []
    deleting.runner.may_delete.set()
    for build_id in (1, 2):
        assert deleting.finished(build_id).state == State.PASSED
    assert deleting.ends == [None]
    assert [each.id for each in deleting.engine.images().images] == [image(2).id]


@pytest.mark.parametrize("trouble", ["kept", "docker", "gone"])
def test_builds_start_again_after_a_fault(deleting, trouble):
    if trouble == "kept":
        deleting.runner.kept[image(1).id] = "a container uses it"
    elif trouble == "docker":
        deleting.runner.failing.add("delete_image")
    else:
        deleting.runner.image_list = replace(deleting.runner.image_list, images=())
    deleting.submit()
    deleting.until_waiting(1, DELETING)
    deleting.runner.may_delete.set()
    assert deleting.finished(1).state == State.PASSED
    [error] = deleting.ends
    kinds = {"kept": ConflictError, "docker": RunnerError, "gone": KeyError}
    assert type(error) is kinds[trouble]
    if trouble == "kept":
        assert str(error) == "a container uses it"


def test_builds_start_again_if_docker_hangs(idle):
    idle.timing = replace(FAST, image=0.1)
    idle.runner.image_list = replace(idle.runner.image_list, images=(image(1),))
    idle.runner.may_delete.clear()
    idle.start()
    thread = threading.Thread(
        target=idle.engine.delete_image, args=(image(1).id, allowed), daemon=True
    )
    thread.start()
    try:
        assert idle.runner.deleting.wait(PATIENCE)
        assert idle.finished(idle.submit()).state == State.PASSED
        assert thread.is_alive()
        with pytest.raises(ConflictError, match="another image is being deleted"):
            idle.engine.delete_image(image(1).id, allowed)
    finally:
        idle.runner.may_delete.set()
        thread.join(PATIENCE)

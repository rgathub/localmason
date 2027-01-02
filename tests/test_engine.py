import asyncio
import json
import logging
import os
import random
import threading
import time
import zipfile
from collections import Counter
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fakes import FakeGitHub, FakeRunner
from test_runner import PROJECT, config
from test_store import caller_of

from localmason import source
from localmason.protocol import COMMAND_BYTES, FINAL, Artifacts, BuildRequest, State
from localmason.server import artifacts, passwords, workspace
from localmason.server import engine as engine_module
from localmason.server.accounts import Role
from localmason.server.config import GIB, MIB
from localmason.server.engine import (
    ConflictError,
    Engine,
    Gone,
    RequestError,
    Timing,
    Usage,
)
from localmason.server.runner import BuildNetwork, RunnerError
from localmason.server.store import QueueFull, Store
from localmason.source import Entry

PATIENCE = 20  # seconds: only a test that fails waits this long
FILES = [Entry("run.py", "100755", b"print()\n"), Entry("docs/a.txt", "100644", b"a\n")]
TREE = source.tree_id(FILES)
LOW_DISK = "low disk space on the server"
WAITING = "waiting for 1 build ahead or free CPU and memory"
NO_DOCKER = "waiting for Docker to answer"
FAST = Timing(
    poll=0.02, tick=0.02, disk=0.02, cache=0.02, retry=0.02, sweep=0.05, settle=0, close=5
)
NEVER_AGAIN = 10 * PATIENCE  # an interval that lets something happen once


def until(condition):
    deadline = time.monotonic() + PATIENCE
    while not (value := condition()):
        assert time.monotonic() < deadline, "it did not happen in time"
        time.sleep(0.005)
    return value


class _Closing:
    """The times of an engine that is about to be closed.

    Whether a step holds its worker is found out when the engine asks how long to wait for its
    threads. It has begun to close then, so no other step can begin. One that was already stored
    as begun still gets its container.
    """

    def __init__(self, server):
        self._server = server
        self._timing = server.engine._timing
        self.held = None  # not asked yet

    def __getattr__(self, name):
        return getattr(self._timing, name)

    @property
    def close(self):
        runner, engine = self._server.runner, self._server.engine
        assert engine.closing

        def starting():
            working = {thread.name for thread in engine._threads if thread.is_alive()}
            return any(
                run.step and (run.id, run.step) not in runner._containers
                for run in list(engine._runs.values())
                if f"build {run.id}" in working
            )

        until(lambda: not starting())
        self.held = any(runner.find(s.build_id, s.step) == "running" for s in runner.started)
        return 0.2 if self.held else PATIENCE


class Server:
    """An engine with stand-ins around it, which can be restarted."""

    def __init__(self, data):
        self.data = data
        self.runner = FakeRunner()
        self.github = FakeGitHub(FILES)
        self.free = 100 * GIB
        self.now = datetime(2027, 1, 1, tzinfo=UTC)
        self.looks = 0  # at the clock
        self.boot = None  # when the machine started, by its clock
        self.boot_id = None  # of this run of the machine, as if it had no such file
        self.timing = FAST
        self.config = replace(
            config(), data_dir=data, host_data_dir="/mnt/pool/localmason", projects={}
        )
        self.project()
        self.store = self.engine = self.key = self.caller = None

    def free_disk(self):
        if isinstance(self.free, Exception):
            raise self.free
        return self.free

    def look(self):
        self.looks += 1
        return self.now

    def project(self, name="example", version="v", **settings):
        values = {"github": "owner/name", "env": {}, "version": version, **settings}
        project = replace(PROJECT, name=name, **values)
        self.config = replace(self.config, projects=self.config.projects | {name: project})

    def limits(self, **settings):
        self.config = replace(self.config, **settings)

    def revoke(self, name):
        [key_id] = [key.id for key in self.store.accounts.keys() if key.name == name]
        assert self.store.accounts.revoke_key(key_id)

    def start(self):
        self.store = Store(self.data / "localmason.db")
        if self.key is None:
            self.key = self.store.accounts.create_key("laptop")
            self.caller = self.store.accounts.identify(self.key)
        self.runner.clock = lambda: self.now
        self.engine = Engine(
            self.config,
            self.store,
            self.runner,
            self.github,
            self.free_disk,
            now=self.look,
            boot_time=lambda: self.boot,
            boot_id=lambda: self.boot_id,
            timing=self.timing,
        )
        asyncio.run(self.engine.start())
        return self

    def close(self):
        """As when the server is stopped. A worker held by a blocked step is given up."""
        if self.engine:
            timing = self.engine._timing = _Closing(self)
            asyncio.run(self.engine.close())
            assert timing.held or not any(t.is_alive() for t in self.engine._threads)
            self.store.close()
            self.engine = None

    def restart(self):
        self.close()
        self.start()

    def zip(self, files=FILES):
        path = self.data / "uploads" / f"incoming-{uuid4()}"
        path.parent.mkdir(exist_ok=True)
        source.write_zip(files, path)
        return path

    def submit(self, project="example", command=("test",), tree=TREE, upload=None, artifacts=None):
        request = files_request(project=project, command=command, tree=tree, artifacts=artifacts)
        return self.engine.submit(request, self.caller, upload or self.zip())[0].id

    def submit_github(self, **fields):
        return self.engine.submit(github_request(**fields), self.caller, None)[0].id

    def view(self, build_id):
        return self.store.get(build_id)

    def started(self, build_id):
        return [s.step for s in list(self.runner.started) if s.build_id == build_id]

    def until_started(self, build_id, step=1):
        until(lambda: step in self.started(build_id))

    def until_state(self, build_id, state):
        until(lambda: self.view(build_id).state == state)

    def until_waiting(self, build_id, reason=WAITING):
        until(lambda: self.view(build_id).waiting_reason == reason)

    def finished(self, build_id):
        """The build once it has ended and has been cleaned up."""
        until(lambda: self.view(build_id).state in FINAL)
        name = f"build {build_id}"
        until(lambda: not any(t.name == name and t.is_alive() for t in self.engine._threads))
        with self.engine._lock:  # which is held while a queued build is ended
            return self.view(build_id)

    def result(self, build_id):
        view = self.finished(build_id)
        return view.state, view.exit_code, view.reason

    def text(self, build_id):
        return self.engine.log(build_id).read(0)[0]

    def files_left(self):
        """Everything of builds in the data folder, besides logs and caches."""
        folders = ("workspaces", "scratch", "uploads", "trash")
        return [p.name for name in folders for p in (self.data / name).iterdir()]


def files_request(
    request_id=None, project="example", command=("test",), tree=TREE, artifacts=None, **fields
):
    values = {"kind": "files", "tree": tree, "head": None, "dirty": True, **fields}
    return BuildRequest(
        request_id=request_id or uuid4(),
        project=project,
        command=list(command),
        source=values,
        artifacts=artifacts,
    )


def github_request(request_id=None, project="example", repo="owner/name", ref="main"):
    return BuildRequest(
        request_id=request_id or uuid4(),
        project=project,
        command=["test"],
        source={"kind": "github", "repo": repo, "ref": ref},
    )


@pytest.fixture(autouse=True)
def owner(monkeypatch):
    if os.name != "nt" and os.geteuid() != 0:  # only root may give files away
        monkeypatch.setattr(workspace, "_give", lambda path, owner=None: None)


@pytest.fixture
def idle(tmp_path):
    """A server that is yet to be started."""
    data = tmp_path / "data"
    data.mkdir()
    server = Server(data)
    yield server
    server.close()
    for build_id in server.runner.labelled():  # ends the threads that were given up
        server.runner.remove(build_id)


@pytest.fixture
def server(idle):
    return idle.start()


# Scheduling


def test_two_run_third_waits(server):
    for build_id in (1, 2):
        server.runner.script(build_id, 1, block=True)
    ids = [server.submit() for _ in range(4)]
    assert ids == [1, 2, 3, 4]
    server.until_started(1)
    server.until_started(2)
    server.until_waiting(3)
    server.until_waiting(4, "waiting for 2 builds ahead or free CPU and memory")
    assert server.started(3) == server.started(4) == []
    server.runner.script(3, 1, block=True)
    server.runner.release(1, 1)
    server.until_started(3)
    server.until_waiting(4)  # the reason follows what happens
    assert server.view(3).waiting_reason is None
    server.runner.release(2, 1)
    assert server.finished(4).state == State.PASSED


def test_large_build_is_not_overtaken(server_with_large):
    server = server_with_large
    server.runner.script(1, 1, block=True)
    server.submit()
    server.until_started(1)
    server.submit("large")
    server.submit()
    server.until_waiting(2)
    server.until_waiting(3, "waiting for 2 builds ahead or free CPU and memory")
    assert server.started(2) == server.started(3) == []
    server.runner.release(1, 1)
    for build_id in (2, 3):
        assert server.finished(build_id).state == State.PASSED
    assert [s.build_id for s in server.runner.started] == [1, 2, 3]


@pytest.fixture
def server_with_large(idle):
    idle.project("large", cpus=13, memory=30 * GIB)
    idle.project("large-too", cpus=13, memory=30 * GIB)
    return idle.start()


def test_two_projects_that_may_each_take_everything_run_alone(server_with_large):
    server = server_with_large
    server.runner.script(1, 1, block=True)
    server.submit("large")
    server.until_started(1)
    server.submit("large-too")
    server.until_waiting(2)
    assert server.started(2) == []
    server.runner.release(1, 1)
    assert server.finished(2).state == State.PASSED


class CountingRunner(FakeRunner):
    """Keeps the largest total that its containers were ever allowed together."""

    def __init__(self):
        super().__init__()
        self.most = Counter()
        self._counting = threading.Lock()
        self._given = {}

    def start(self, build_id, step, project, command, **options):
        with self._counting:
            self._given[build_id] = project
            given = self._given.values()
            totals = {
                "builds": len(given),
                "cpus": sum(p.cpus for p in given),
                "memory": sum(p.memory for p in given),
            }
            self.most |= Counter(totals)
        super().start(build_id, step, project, command, **options)

    def remove(self, build_id):
        super().remove(build_id)
        with self._counting:
            self._given.pop(build_id, None)


@pytest.mark.parametrize("max_running", [2, 50])
def test_limits_never_exceeded(idle, max_running):
    rng = random.Random(7)
    idle.runner = CountingRunner()
    idle.limits(max_running=max_running)
    for n in range(8):
        idle.project(
            f"p{n}", cpus=rng.choice([0.1, 1, 3.3, 6.5, 13]), memory=rng.randrange(1, 31) * GIB,
            setup=(("install",),),
        )  # fmt: skip
    idle.start()
    for _ in range(30):
        idle.submit(f"p{rng.randrange(8)}")
    for build_id in range(1, 31):
        assert idle.finished(build_id).state == State.PASSED
    most = idle.runner.most
    assert most["builds"] <= max_running
    assert most["cpus"] <= 13 + 1e-6 and most["memory"] <= 30 * GIB
    assert most["builds"] > 1


def test_low_disk_waits_then_starts(server):
    server.free = 50 * GIB - 1
    server.submit()
    server.submit()
    server.until_waiting(1, LOW_DISK)
    server.until_waiting(2, LOW_DISK)
    assert server.runner.started == []
    server.free = 50 * GIB
    assert server.finished(1).state == server.finished(2).state == State.PASSED


def test_a_build_that_waits_for_disk_can_be_cancelled(server):
    server.free = 0
    server.submit()
    server.until_waiting(1, LOW_DISK)
    view = server.engine.cancel(1, server.caller)
    assert view.state == State.CANCELLED and view.waiting_reason is None
    assert server.files_left() == []


@pytest.mark.parametrize("trouble", ["remove", "labelled"])
def test_the_share_stays_reserved_until_the_containers_are_gone(server_with_large, trouble):
    server = server_with_large
    server.runner.script(1, 1, block=True)
    server.submit("large")
    server.until_started(1)
    server.submit()
    server.runner.failing.add(trouble)
    server.runner.release(1, 1)
    server.until_state(1, State.PASSED)
    server.until_waiting(2)
    assert server.started(2) == [] and (server.data / "workspaces" / "1").exists()
    server.runner.failing.clear()
    assert server.finished(2).state == State.PASSED
    assert server.runner.labelled() == set()


def test_the_share_stays_reserved_after_a_docker_error(server_with_large):
    server = server_with_large
    server.runner.script(1, 1, broken_output=True)
    server.runner.failing.add("remove")
    server.submit("large")
    server.until_state(1, State.ERROR)
    server.submit()
    server.until_waiting(2)
    assert server.started(2) == []
    server.runner.failing.clear()
    assert server.finished(2).state == State.PASSED


def test_containers_that_are_still_listed_keep_the_share(server_with_large, monkeypatch):
    """Docker answers a removal that is in progress as if it were done."""
    server = server_with_large
    remove, busy = server.runner.remove, [True]
    monkeypatch.setattr(server.runner, "remove", lambda build: None if busy else remove(build))
    server.submit("large")
    server.until_state(1, State.PASSED)
    server.submit()
    server.until_waiting(2)
    assert server.started(2) == []
    busy.clear()
    assert server.finished(2).state == State.PASSED


@pytest.mark.parametrize("change", ["settings", "removed"])
def test_a_queued_build_whose_project_changed_is_an_error(idle, change):
    idle.free = 0
    idle.start()
    build_id = idle.submit()
    idle.until_waiting(build_id, LOW_DISK)
    idle.close()
    if change == "settings":
        idle.project(version="v2")
    else:
        idle.limits(projects={})
    idle.start()  # still without free disk: it need not be able to run
    state, code, reason = idle.result(build_id)
    assert (state, code) == (State.ERROR, None) and "submit" in reason and "again" in reason
    assert idle.runner.started == [] and idle.files_left() == []


def test_the_scheduler_survives_trouble(server, monkeypatch, caplog):
    queued, failures = server.store.queued, [1, 1]

    def fail_twice():
        if failures:
            failures.pop()
            raise OSError("disk trouble")
        return queued()

    monkeypatch.setattr(server.store, "queued", fail_twice)
    build_id = server.submit()
    assert server.finished(build_id).state == State.PASSED
    assert "disk trouble" in caplog.text


# Moving builds to the front, and pausing


PAUSED = "the queue is paused"


def allow():
    pass


class Refused(Exception):
    pass


def refuse():
    raise Refused


def test_the_moved_build_starts_next(idle, caplog):
    caplog.set_level(logging.INFO)
    idle.limits(max_running=1)
    idle.start()
    idle.runner.script(1, 1, block=True)
    for _ in range(3):
        idle.submit()
    idle.until_started(1)
    assert idle.engine.move_first(3, allow).position == 1
    idle.until_waiting(3)
    idle.until_waiting(2, "waiting for 2 builds ahead or free CPU and memory")
    idle.runner.release(1, 1)
    for build_id in (2, 3):
        assert idle.finished(build_id).state == State.PASSED
    assert [s.build_id for s in idle.runner.started] == [1, 3, 2]
    starts = [message for message in caplog.messages if message.endswith("starts")]
    assert starts == [f"build {n} of laptop starts" for n in (1, 3, 2)]  # the key, without a user


def test_only_a_queued_build_can_be_moved(server):
    server.runner.script(1, 1, block=True)
    server.submit()
    server.until_started(1)
    with pytest.raises(ConflictError, match="build 1 is not queued any more: running"):
        server.engine.move_first(1, allow)
    with pytest.raises(KeyError):
        server.engine.move_first(9, allow)
    server.runner.release(1, 1)
    server.finished(1)
    with pytest.raises(ConflictError, match="passed"):
        server.engine.move_first(1, allow)


def test_a_paused_queue_starts_nothing(idle):
    idle.limits(max_running=1)
    idle.start()
    idle.runner.script(1, 1, block=True)
    idle.submit()
    idle.submit()
    idle.until_started(1)
    assert idle.engine.pause("anna", allow) is True
    assert idle.engine.pause("eve", allow) is False
    idle.until_waiting(2, PAUSED)
    idle.runner.release(1, 1)
    assert idle.finished(1).state == State.PASSED
    idle.submit()
    idle.until_waiting(3, PAUSED)
    idle.until_waiting(2, PAUSED)
    assert idle.started(2) == idle.started(3) == []
    assert idle.engine.resume(allow) is True
    assert idle.engine.resume(allow) is False
    for build_id in (2, 3):
        assert idle.finished(build_id).state == State.PASSED
    assert [s.build_id for s in idle.runner.started] == [1, 2, 3]


def test_a_pause_survives_a_restart(server):
    server.engine.pause("anna", allow)
    server.submit()
    server.restart()
    server.until_waiting(1, PAUSED)
    server.submit()
    server.until_waiting(2, PAUSED)
    assert server.runner.started == [] and server.store.paused().user == "anna"
    server.engine.resume(allow)
    assert server.finished(2).state == State.PASSED


def test_the_pause_comes_before_other_reasons_to_wait(idle):
    idle.free = 0
    idle.runner.failing.add("labelled")
    idle.start()
    idle.submit()
    idle.until_waiting(1, LOW_DISK)
    idle.engine.pause("anna", allow)
    idle.until_waiting(1, PAUSED)
    idle.free = 100 * GIB
    idle.engine.resume(allow)
    idle.until_waiting(1, NO_DOCKER)
    idle.engine.pause("anna", allow)
    idle.until_waiting(1, PAUSED)
    idle.runner.failing.clear()


def test_a_paused_queue_still_drops_builds(idle, people):
    idle.engine.pause("anna", allow)
    view, _ = idle.engine.submit(files_request(), people["bob"], idle.zip())
    idle.until_waiting(view.id, PAUSED)
    idle.store.accounts.change_user("bob", disabled=True)
    state, _, reason = idle.result(view.id)
    assert (state, reason) == (State.CANCELLED, "the account bob is disabled")


def test_a_refused_change_of_the_queue_changes_nothing(server):
    server.engine.pause("anna", allow)
    server.submit()
    server.submit()
    with pytest.raises(Refused):
        server.engine.move_first(2, refuse)
    with pytest.raises(Refused):
        server.engine.move_first(9, refuse)  # nor is it told that there is none
    with pytest.raises(Refused):
        server.engine.resume(refuse)
    assert [view.id for view in server.store.queued()] == [1, 2]
    assert server.store.paused().user == "anna"
    server.engine.resume(allow)
    with pytest.raises(Refused):
        server.engine.pause("anna", refuse)
    assert server.store.paused() is None


def test_closing_waits_for_what_begins_meanwhile(server):
    """As when a worker that is about to end still has the containers of old steps removed."""
    engine, ended = server.engine, threading.Event()

    def late():
        time.sleep(0.1)
        ended.set()

    def worker():
        assert engine._closed.wait(PATIENCE)
        time.sleep(0.1)
        engine._spawn("late", late)

    engine._spawn("worker", worker)
    server.close()
    assert ended.is_set()


def test_what_the_running_builds_use(server):
    config, project = server.config, server.config.projects["example"]
    server.runner.script(1, 1, block=True)
    server.submit()
    server.until_started(1)
    used = Usage(project.cpus, config.build_cpus, project.memory, config.build_memory, 100 * GIB)
    assert server.engine.usage() == used
    server.free = OSError("stale file handle")
    assert server.engine.usage() == replace(used, free_disk=None)
    server.runner.release(1, 1)
    server.finished(1)
    assert server.engine.usage() == replace(used, cpus=0, memory=0, free_disk=None)


# Submitting


def test_a_submitted_build(server):
    upload = server.zip()
    server.free = 0
    request = files_request(command=("a", "b c"))
    view, is_new = server.engine.submit(request, server.caller, upload)
    assert is_new
    assert (view.id, view.state, view.position) == (1, State.QUEUED, 1)
    assert (view.command, view.client, view.tree) == (["a", "b c"], "laptop", TREE)
    assert view.config_version == "v"
    assert not upload.exists()  # it is the engine's now
    server.free = 100 * GIB
    assert server.finished(1).state == State.PASSED
    [started] = server.runner.started
    assert started.command == ("a", "b c")


def test_a_github_ref_is_resolved_once_at_submission(server):
    server.free = 0
    build_id = server.submit_github()
    assert server.github.resolved == [("owner/name", "main")]
    view = server.view(build_id)
    assert (view.repo, view.commit, view.tree) == ("owner/name", "c" * 40, None)
    server.github.commit = "d" * 40  # the branch moves on
    server.free = 100 * GIB
    view = server.finished(build_id)
    assert (view.state, view.commit, view.tree) == (State.PASSED, "c" * 40, TREE)
    assert len(server.github.resolved) == 1


def test_the_same_request_twice_is_one_build(server):
    request, github = files_request(), github_request()
    first, _ = server.engine.submit(request, server.caller, server.zip())
    by_ref, _ = server.engine.submit(github, server.caller, None)
    server.finished(1)
    again = server.zip()
    view, is_new = server.engine.submit(request, server.caller, again)
    assert (view.id, is_new) == (first.id, False)
    assert not again.exists()
    server.github.failure = "GitHub could not be reached"  # it is not asked again
    assert server.engine.submit(github, server.caller, None)[0].id == by_ref.id
    assert len(server.store.list(server.caller)) == 2


@pytest.mark.parametrize(
    "different",
    [
        {"command": ("other",)},
        {"project": "other"},
        {"tree": "0" * 40},
        {"head": "a" * 40},
        {"dirty": False},
    ],
)
def test_a_request_id_used_for_something_else_is_a_conflict(server, different):
    request = files_request()
    server.engine.submit(request, server.caller, server.zip())
    upload = server.zip()
    with pytest.raises(ConflictError):
        server.engine.submit(files_request(request.request_id, **different), server.caller, upload)
    assert not upload.exists()


def test_a_request_id_used_for_another_ref_is_a_conflict(server):
    request = github_request(ref="main")
    server.engine.submit(request, server.caller, None)
    with pytest.raises(ConflictError):  # though it is the same commit
        server.engine.submit(github_request(request.request_id, ref="v1"), server.caller, None)
    assert len(server.github.resolved) == 1


def test_the_same_request_at_once_is_one_build(server):
    server.free = 0
    request, uploads = files_request(), [server.zip() for _ in range(4)]
    barrier, ids = threading.Barrier(4), []

    def submit(upload):
        barrier.wait(PATIENCE)
        view, is_new = server.engine.submit(request, server.caller, upload)
        ids.append((view.id, is_new))

    threads = [threading.Thread(target=submit, args=(upload,)) for upload in uploads]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(ids) == [(1, False)] * 3 + [(1, True)]
    assert len(server.files_left()) == 1
    server.free = 100 * GIB
    assert server.finished(1).state == State.PASSED


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"project": "nope"}, "nope"),
        ({"command": ()}, "command"),
        ({"command": ("", "x")}, "command"),
    ],
)
def test_a_bad_request_is_refused(server, fields, message):
    upload = server.zip()
    with pytest.raises(RequestError, match=message):
        server.engine.submit(files_request(**fields), server.caller, upload)
    assert not upload.exists() and server.store.list(server.caller) == []


def test_a_repository_that_is_not_the_projects_is_refused(idle):
    idle.project("local", github=None)
    idle.start()
    for fields in ({"repo": "owner/other"}, {"project": "local"}):
        with pytest.raises(RequestError, match="repository"):
            idle.submit_github(**fields)
    assert idle.github.resolved == []
    assert idle.submit_github(repo="Owner/Name") == 1  # which is the same one to GitHub


def test_files_and_upload_belong_together(server):
    with pytest.raises(RequestError):
        server.engine.submit(files_request(), server.caller, None)
    upload = server.zip()
    with pytest.raises(RequestError):
        server.engine.submit(github_request(), server.caller, upload)
    assert not upload.exists()


def test_a_ref_that_is_not_there_is_refused(server):
    server.github.failure = "owner/name@main was not found on GitHub: push it first"
    with pytest.raises(RequestError, match="push it first"):
        server.submit_github()
    assert server.store.list(server.caller) == []


def test_an_upload_is_deleted_if_the_build_cannot_be_stored(server, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("disk trouble")

    monkeypatch.setattr(server.store, "add", fail)
    with pytest.raises(OSError, match="disk trouble"):
        server.submit()
    assert server.files_left() == []


# The queue limit


def test_a_full_queue_takes_no_more_builds(idle):
    idle.limits(max_queued=1)
    idle.start()
    idle.engine.pause("anna", allow)
    request = files_request()
    first, _ = idle.engine.submit(request, idle.caller, idle.zip())
    kept = idle.files_left()
    text = refusal(idle, QueueFull, idle.caller, files_request(), idle.zip())
    assert text == "the queue is full: 1 build is waiting"
    assert idle.files_left() == kept  # the refused upload is deleted
    again, is_new = idle.engine.submit(request, idle.caller, idle.zip())
    assert (again.id, is_new) == (first.id, False)
    assert [view.id for view in idle.store.queued()] == [first.id]


def test_a_build_whose_files_are_collected_does_not_wait(keeping, monkeypatch):
    keeping.limits(max_queued=1, max_running=1)
    gate = Gate(monkeypatch)
    server = keeping.start()
    server.submit(artifacts=["docs"])
    assert gate.reached.wait(PATIENCE)
    server.engine.pause("anna", allow)
    second = server.submit()
    assert server.view(second).state == State.QUEUED
    gate.open.set()
    assert server.finished(1).state == State.PASSED


# Users


@pytest.fixture
def people(idle, monkeypatch):
    """The callers with the keys of an admin, anna, and of two users, on a server that runs."""
    monkeypatch.setattr(passwords, "_N", 2)  # for quick hashes
    idle.project("other")
    idle.start()
    accounts = idle.store.accounts
    accounts.create_user("anna", Role.ADMIN)
    accounts.create_user("bob", Role.USER, ["example"])
    accounts.create_user("carl", Role.USER, ["example", "other"])
    return {name: caller_of(idle.store, user=name) for name in ("anna", "bob", "carl")}


def admin_command(server):
    """The accounts as localmason-admin has them open, which is another process."""
    return closing(Store(server.data / "localmason.db"))


def refusal(server, error, caller, request, upload=None):
    with pytest.raises(error) as refused:
        server.engine.submit(request, caller, upload)
    return str(refused.value)


def test_a_project_that_may_not_be_used_is_as_an_unknown_one(idle, people):
    for name, project in (("bob", "other"), ("bob", "nope"), ("anna", "nope")):
        upload = idle.zip()
        text = refusal(idle, RequestError, people[name], files_request(project=project), upload)
        assert text == f"there is no project '{project}' on this server, or you may not use it"
        assert idle.files_left() == []
    assert refusal(idle, RequestError, people["bob"], github_request(project="other"))
    assert idle.github.resolved == []
    assert idle.store.queued() == []


@pytest.mark.parametrize("change", ["disabled", "revoked", "project"])
def test_disabled_while_github_answers(idle, people, monkeypatch, change):
    bob, resolve = people["bob"], idle.github.resolve

    def slow(*args):
        with admin_command(idle) as store:
            if change == "disabled":
                store.accounts.change_user("bob", disabled=True)
            elif change == "revoked":
                store.accounts.revoke_key(bob.credential[1])
            else:
                store.accounts.change_user("bob", projects=[])
        return resolve(*args)

    monkeypatch.setattr(idle.github, "resolve", slow)
    text = refusal(idle, RequestError, bob, github_request())
    assert text == (
        "there is no project 'example' on this server, or you may not use it"
        if change == "project"
        else "the key or sign-in is no longer valid"
    )
    assert idle.github.resolved and idle.store.db.rows("SELECT * FROM builds") == []


def test_a_request_id_of_another_users_build_is_a_conflict(idle, people):
    idle.free = 0
    sent = files_request()
    idle.engine.submit(sent, people["carl"], idle.zip())
    different = files_request(sent.request_id, command=("different",))
    own = refusal(idle, ConflictError, people["carl"], different, idle.zip())
    for request in (sent, different):
        for name in ("bob", "anna"):
            assert refusal(idle, ConflictError, people[name], request, idle.zip()) == own
    assert own == f"request {sent.request_id} was already used for another build"
    assert idle.files_left() == [f"build-{sent.request_id}.zip"]
    idle.free = 100 * GIB
    assert idle.finished(1).state == State.PASSED


def test_the_same_request_after_the_projects_settings_changed(idle, people):
    sent = files_request(project="other")
    first, _ = idle.engine.submit(sent, people["carl"], idle.zip())
    idle.finished(first.id)
    idle.project("other", version="v2")
    idle.restart()
    view, is_new = idle.engine.submit(sent, people["carl"], idle.zip())
    assert (view.id, view.user, view.config_version, is_new) == (first.id, "carl", "v", False)
    idle.store.accounts.change_user("carl", projects=["example"])  # which hides the build
    assert "may not use" in refusal(idle, RequestError, people["carl"], sent, idle.zip())
    assert idle.files_left() == []


def test_the_admin_command_disables_an_account(idle, people):
    idle.runner.script(1, 1, block=True)
    idle.engine.submit(files_request(), people["bob"], idle.zip())
    idle.until_started(1)
    idle.free = 0
    idle.engine.submit(files_request(), people["bob"], idle.zip())
    idle.engine.submit(files_request(), people["carl"], idle.zip())
    idle.until_waiting(2, LOW_DISK)
    idle.until_waiting(3, LOW_DISK)
    with admin_command(idle) as store:
        store.accounts.change_user("bob", disabled=True)
    assert idle.result(2) == (State.CANCELLED, None, "the account bob is disabled")
    idle.free = 100 * GIB
    assert idle.finished(3).state == State.PASSED
    idle.runner.release(1, 1)
    assert idle.result(1) == (State.PASSED, 0, None)
    assert idle.started(2) == [] and idle.files_left() == []


@pytest.mark.parametrize("free", [0, OSError("disk trouble"), None])
def test_the_admin_command_takes_a_project_away(idle, people, free):
    """Also while nothing could start: for want of disk space, or as other builds run."""
    for build_id in (1, 2):
        idle.runner.script(build_id, 1, block=True)
        idle.engine.submit(files_request(project="other"), people["carl"], idle.zip())
        idle.until_started(build_id)
    if free is not None:
        idle.free = free
    idle.engine.submit(files_request(project="other"), people["carl"], idle.zip())
    idle.engine.submit(files_request(), people["carl"], idle.zip())
    until(lambda: idle.view(4).waiting_reason)
    with admin_command(idle) as store:
        store.accounts.change_user("carl", projects=["example"])
    reason = "carl may no longer use the project other"
    assert idle.result(3) == (State.CANCELLED, None, reason)
    assert idle.view(4).state == State.QUEUED
    # Those of the builds that are not over stay.
    until(lambda: len(list((idle.data / "uploads").iterdir())) == 3)
    for build_id in (1, 2):
        idle.runner.release(build_id, 1)
        assert idle.result(build_id) == (State.PASSED, 0, None)
    assert idle.started(3) == []


def test_looking_again_at_once(idle, monkeypatch):
    monkeypatch.setattr(passwords, "_N", 2)
    idle.timing = replace(FAST, poll=NEVER_AGAIN, cache=NEVER_AGAIN, sweep=NEVER_AGAIN)
    idle.free = 0
    idle.start()
    accounts = idle.store.accounts
    for name in ("anna", "carol"):
        accounts.create_user(name, Role.ADMIN)
    idle.submit()
    idle.until_waiting(1, LOW_DISK)
    accounts.change_user("anna", disabled=True)
    idle.engine.look_again()
    assert idle.result(1) == (State.CANCELLED, None, "the account anna is disabled")


def test_the_build_of_another_user_cannot_be_cancelled(idle, people):
    idle.runner.script(1, 1, block=True)
    idle.engine.submit(files_request(), people["carl"], idle.zip())
    idle.until_started(1)
    idle.free = 0
    idle.engine.submit(files_request(), people["carl"], idle.zip())
    for build_id in (1, 2):
        for name in ("bob", "anna"):  # a key of an admin has the rights of a user
            with pytest.raises(KeyError):
                idle.engine.cancel(build_id, people[name])
    idle.free = 100 * GIB
    idle.runner.release(1, 1)
    for build_id in (1, 2):
        assert idle.result(build_id) == (State.PASSED, 0, None)
        with pytest.raises(KeyError):  # and not that it has finished
            idle.engine.cancel(build_id, people["bob"])


def test_a_signed_in_admin_cancels_any_build(idle, people):
    accounts = idle.store.accounts
    _, page = accounts.sign_in("anna", accounts.reset_password("anna"), False)
    idle.free = 0
    idle.engine.submit(files_request(), people["carl"], idle.zip())
    assert idle.engine.cancel(1, page).state == State.CANCELLED


def test_ended_sign_ins_are_deleted(idle, people):
    accounts, db = idle.store.accounts, idle.store.db
    password = accounts.reset_password("anna")
    for _ in range(2):
        accounts.sign_in("anna", password, False)
    db.execute("UPDATE sessions SET expires_at = '2026-12-01' WHERE id = 1")
    until(lambda: [row["id"] for row in db.rows("SELECT id FROM sessions")] == [2])


# Running


def test_a_build_with_setup(idle):
    idle.project(setup=(("make", "venv"), ("install",)))
    idle.runner.script(1, 1, output=[b"one\n"])
    idle.runner.script(1, 2, output=[b"two\n"])
    idle.runner.script(1, 3, output=[b"three\n"])
    seen = []
    start = idle.runner.start

    def look(build_id, step, project, command, **options):
        src = idle.data / "workspaces" / "1" / "src"
        view = idle.view(1)
        seen.append((step, view.state, view.step, (src / "run.py").read_bytes()))
        assert {p.name for p in src.parent.iterdir()} == {"src", "home", "venv"}
        assert (idle.data / "cache" / "example").is_dir()
        start(build_id, step, project, command, **options)

    idle.runner.start = look
    idle.start()
    assert idle.result(idle.submit()) == (State.PASSED, 0, None)
    assert [s.command for s in idle.runner.started] == [("make", "venv"), ("install",), ("test",)]
    assert seen == [
        (1, State.PREPARING, "setup 1", b"print()\n"),
        (2, State.PREPARING, "setup 2", b"print()\n"),
        (3, State.RUNNING, "command", b"print()\n"),
    ]
    assert idle.text(1) == "one\ntwo\nthree\n"
    view = idle.view(1)
    assert view.log_size == 14 and view.started_at == idle.now


def test_the_container_of_a_step_goes_once_the_next_one_runs(idle):
    idle.project(setup=(("install",), ("more",)))
    idle.runner.script(1, 2, block=True)
    idle.runner.script(1, 3, block=True)
    idle.start()
    idle.submit()
    for step in 2, 3:
        idle.until_started(1, step)
        until(lambda before=step - 1: idle.runner.find(1, before) is None)
        assert idle.runner.find(1, step) == "running"
        idle.runner.release(1, step)
    assert idle.finished(1).state is State.PASSED


def test_the_container_of_a_step_stays_until_the_next_one_is_stored(idle, monkeypatch):
    """Without it, a server that starts again would not know how the step ended."""
    idle.project(setup=(("install",),))
    found = []
    start = idle.runner.start

    def look(build_id, step, project, command, **options):
        found.append((idle.view(1).step, idle.runner.find(1, 1)))
        start(build_id, step, project, command, **options)

    monkeypatch.setattr(idle.runner, "start", look)
    idle.start()
    assert idle.result(idle.submit()) == (State.PASSED, 0, None)
    assert found == [("setup 1", None), ("command", "exited")]


def test_a_container_that_could_not_be_removed_goes_at_the_next_step(idle, caplog):
    idle.project(setup=(("install",), ("more",)))
    idle.runner.failing.add("remove_before")
    idle.runner.script(1, 2, block=True)
    idle.runner.script(1, 3, block=True)
    idle.start()
    idle.submit()
    idle.until_started(1, 2)
    until(lambda: "told to fail: remove_before" in caplog.text)
    assert idle.runner.find(1, 1) == "exited"
    idle.runner.failing.clear()
    idle.runner.release(1, 2)
    idle.until_started(1, 3)
    until(lambda: not idle.runner.find(1, 1) and not idle.runner.find(1, 2))
    idle.runner.release(1, 3)
    assert idle.result(1) == (State.PASSED, 0, None)


def test_a_container_left_by_a_server_that_stopped_goes_with_the_next_server(idle):
    idle.project(setup=(("install",),))
    idle.runner.failing.add("remove_before")
    idle.runner.script(1, 2, block=True)
    idle.start()
    idle.submit()
    idle.until_started(1, 2)
    idle.close()
    idle.runner.failing.clear()
    idle.start()
    until(lambda: idle.runner.find(1, 1) is None)
    assert idle.runner.find(1, 2) == "running"
    idle.runner.release(1, 2)
    assert idle.result(1) == (State.PASSED, 0, None)


def test_a_slow_removal_does_not_hold_back_the_next_step(idle, monkeypatch):
    idle.project(setup=(("install",),))
    idle.runner.script(1, 2, output=[b"two\n"], block=True)
    go = threading.Event()
    monkeypatch.setattr(idle.runner, "remove_before", lambda *args: go.wait(PATIENCE))
    idle.start()
    try:
        idle.submit()
        until(lambda: "two" in idle.text(1))
        idle.runner.release(1, 2)
        assert idle.result(1) == (State.PASSED, 0, None)
    finally:
        go.set()


def test_setup_failure(idle):
    idle.project(setup=(("install",), ("more",)))
    idle.runner.script(1, 1, output=[b"no such package\n"], exit_code=4)
    idle.start()
    assert idle.result(idle.submit()) == (State.FAILED, 4, None)
    assert idle.view(1).step == "setup 1"
    assert idle.started(1) == [1]


def test_command_failure(server):
    server.runner.script(1, 1, exit_code=3)
    assert server.result(server.submit()) == (State.FAILED, 3, None)
    assert server.view(1).step == "command"


def test_oom(server):
    server.runner.script(1, 1, exit_code=137, oom=True)
    assert server.result(server.submit()) == (State.FAILED, 137, "out of memory")


def test_oom_of_a_process_that_the_command_got_over(server):
    server.runner.script(1, 1, exit_code=0, oom=True)
    assert server.result(server.submit()) == (State.PASSED, 0, None)


def test_a_command_killed_by_itself_is_a_failure(server):
    server.runner.script(1, 1, exit_code=137)
    assert server.result(server.submit()) == (State.FAILED, 137, None)


def test_disk_limit(idle):
    idle.limits(workspace_limit=MIB)
    idle.runner.script(1, 1, block=True)
    idle.start()
    idle.submit()
    idle.until_started(1)
    (idle.data / "workspaces" / "1" / "home" / "large").write_bytes(os.urandom(MIB + 1))
    assert idle.result(1) == (State.FAILED, None, "disk limit")


def test_disk_limit_covers_a_fetch(idle):
    idle.limits(workspace_limit=100)
    idle.github.block = True  # with 1000 bytes in its scratch folder
    idle.start()
    assert idle.result(idle.submit_github()) == (State.FAILED, None, "disk limit")
    assert idle.runner.started == []


@pytest.mark.parametrize("step", [1, 2])
def test_timeout_covers_setup_and_command(idle, step):
    idle.project(setup=(("install",),), timeout=60)
    idle.runner.script(1, step, block=True)
    idle.start()
    idle.submit()
    idle.until_started(1, step)
    idle.now += timedelta(seconds=59)
    looks = idle.looks
    until(lambda: idle.looks > looks + 5)
    assert idle.view(1).state not in FINAL and idle.engine._runs[1].cause is None
    idle.now += timedelta(seconds=1)
    assert idle.result(1) == (State.TIMED_OUT, None, None)


def test_timeout_covers_fetching(server):
    server.github.block = True
    server.submit_github()
    assert server.github.fetching.wait(PATIENCE)
    server.now += timedelta(seconds=1800)
    assert server.finished(1).state == State.TIMED_OUT
    assert server.runner.started == [] and server.files_left() == []


def test_cancel_queued_and_running(server, monkeypatch):
    """Also when the command exits with 0 while it is being stopped."""
    stop = server.runner.stop

    def release(build_id):
        server.runner.release(build_id, 1)
        stop(build_id)

    monkeypatch.setattr(server.runner, "stop", release)
    server.runner.script(1, 1, block=True)
    server.submit()
    server.until_started(1)
    server.free = 0
    server.submit()
    assert server.engine.cancel(2, server.caller).state == State.CANCELLED
    assert server.engine.cancel(1, server.caller).state in (State.RUNNING, State.CANCELLED)
    assert server.result(1) == (State.CANCELLED, None, None)
    server.free = 100 * GIB
    assert server.finished(server.submit()).state == State.PASSED
    assert server.started(2) == []


def test_cancel_during_a_fetch(server):
    server.github.block = True
    server.submit_github()
    assert server.github.fetching.wait(PATIENCE)
    server.engine.cancel(1, server.caller)
    assert server.finished(1).state == State.CANCELLED
    assert server.runner.started == [] and server.files_left() == []


@pytest.mark.parametrize("state", [State.CANCELLED, State.TIMED_OUT])
def test_a_stop_during_a_start_that_no_stop_can_see(idle, monkeypatch, state):
    idle.timing = replace(FAST, retry=NEVER_AGAIN)  # so the guard stops it only once
    server = idle.start()
    starting, may_start = threading.Event(), threading.Event()
    stopped_before = []
    start, stop = server.runner.start, server.runner.stop

    def slow_start(*args, check, **options):
        check()  # which is before the container is created
        starting.set()
        assert may_start.wait(PATIENCE)
        start(*args, **options)

    def noted_stop(build_id):
        if not may_start.is_set():
            stopped_before.append(build_id)
        stop(build_id)

    monkeypatch.setattr(server.runner, "start", slow_start)
    monkeypatch.setattr(server.runner, "stop", noted_stop)
    server.runner.script(1, 1, block=True)
    server.submit()
    assert starting.wait(PATIENCE)
    if state == State.CANCELLED:
        server.engine.cancel(1, server.caller)
    else:
        server.now += timedelta(seconds=PROJECT.timeout)
    until(lambda: stopped_before)
    may_start.set()
    assert server.finished(1).state == state


@pytest.mark.parametrize("state", [State.CANCELLED, State.TIMED_OUT])
def test_a_stop_while_the_network_is_set_up(server, monkeypatch, state):
    """That takes seconds, and then the step is not even started."""
    starting, may_start = threading.Event(), threading.Event()
    start = server.runner.start

    def slow_start(*args, **options):
        starting.set()
        assert may_start.wait(PATIENCE)
        start(*args, **options)

    monkeypatch.setattr(server.runner, "start", slow_start)
    server.submit()
    assert starting.wait(PATIENCE)
    if state == State.CANCELLED:
        server.engine.cancel(1, server.caller)
    else:
        server.now += timedelta(seconds=PROJECT.timeout)
    may_start.set()
    assert server.result(1) == (state, None, None)
    assert server.runner.started == []


def test_cancel_after_the_exit_and_before_the_end_wins(server, monkeypatch):
    wait = server.runner.wait

    def cancel_then_answer(build_id, step):
        result = wait(build_id, step)
        server.engine.cancel(build_id, server.caller)
        return result

    monkeypatch.setattr(server.runner, "wait", cancel_then_answer)
    assert server.result(server.submit()) == (State.CANCELLED, None, None)


def test_a_finished_build_keeps_its_result(server):
    assert server.finished(server.submit()).state == State.PASSED
    with pytest.raises(ConflictError, match="finished"):
        server.engine.cancel(1, server.caller)
    assert server.view(1).state == State.PASSED


def test_cancel_of_an_unknown_build(server):
    with pytest.raises(KeyError):
        server.engine.cancel(99, server.caller)


def test_a_stop_that_fails_is_tried_again(server, monkeypatch):
    server.runner.script(1, 1, block=True)
    server.submit()
    server.until_started(1)
    stop, failures = server.runner.stop, [1, 1]

    def fail_twice(build_id):
        if failures:
            failures.pop()
            raise RunnerError("Docker is busy")
        stop(build_id)

    monkeypatch.setattr(server.runner, "stop", fail_twice)
    server.engine.cancel(1, server.caller)
    assert server.finished(1).state == State.CANCELLED


def test_tree_mismatch(server):
    build_id = server.submit(tree="0" * 40)
    state, code, reason = server.result(build_id)
    assert (state, code) == (State.ERROR, None) and "do not match" in reason
    assert server.runner.started == [] and server.files_left() == []


def test_bad_zip_or_failed_fetch_is_error(server):
    upload = server.zip()
    upload.write_bytes(b"not a zip")
    state, _, reason = server.result(server.submit(upload=upload))
    assert state == State.ERROR and "zip is damaged" in reason
    build_id = server.submit_github()
    server.finished(build_id)
    server.free = 0
    build_id = server.submit_github()
    server.github.failure = "the GitHub rate limit has been reached: try again later"
    server.free = 100 * GIB
    assert server.result(build_id) == (State.ERROR, None, server.github.failure)


def test_an_upload_that_disappeared_is_an_error(server):
    server.free = 0
    build_id = server.submit()
    [upload] = (server.data / "uploads").iterdir()
    upload.unlink()
    server.free = 100 * GIB
    state, _, reason = server.result(build_id)
    assert state == State.ERROR and "submit the build again" in reason


def test_nothing_goes_on_in_a_build_that_has_an_end_already(idle):
    idle.project(setup=(("install",),))
    idle.runner.script(1, 1, block=True)
    idle.start()
    idle.submit()
    idle.until_started(1)
    idle.store.finish(1, State.ERROR, reason="ended by something else")
    idle.runner.release(1, 1)
    assert idle.result(1) == (State.ERROR, None, "ended by something else")
    assert idle.started(1) == [1]


@pytest.mark.parametrize("trouble", ["start", "output", "wait"])
def test_docker_failure_is_error(server, trouble):
    server.runner.failing.add(trouble)
    state, code, reason = server.result(server.submit())
    assert (state, code) == (State.ERROR, None) and trouble in reason


def test_output_that_breaks_is_an_error_even_if_the_command_passed(server):
    server.runner.script(1, 1, output=[b"one\n"], broken_output=True)
    state, code, _ = server.result(server.submit())
    assert (state, code) == (State.ERROR, None)
    assert server.text(1) == "one\n"


def test_a_container_removed_by_somebody_is_an_error(server):
    server.runner.script(1, 1, block=True)
    server.submit()
    server.until_started(1)
    server.runner.remove(1)
    assert server.finished(1).state == State.ERROR


def test_an_unexpected_exception_is_an_error_and_the_queue_goes_on(server, monkeypatch, caplog):
    def fail(folder):
        raise ZeroDivisionError("a bug in " + str(folder))

    with monkeypatch.context() as patch:
        patch.setattr(engine_module, "give_to_build_user", fail)
        state, _, reason = server.result(server.submit())
    assert state == State.ERROR and "internal error" in reason and "bug" not in reason
    assert "ZeroDivisionError" in caplog.text
    assert server.finished(server.submit()).state == State.PASSED


def test_a_result_that_cannot_be_stored_is_tried_again(server, monkeypatch):
    finish, failures = server.store.finish, [1, 1]

    def fail_twice(*args, **kwargs):
        if failures:
            failures.pop()
            raise OSError("disk trouble")
        return finish(*args, **kwargs)

    monkeypatch.setattr(server.store, "finish", fail_twice)
    server.runner.script(1, 1, exit_code=5)
    assert server.result(server.submit()) == (State.FAILED, 5, None)


def test_reasons_hold_no_server_paths(server, monkeypatch):
    data = server.data
    shown = f"{data / 'workspaces'} and {str(data / 'x')!r} and {data.as_posix()}/y"

    def fail(*args, **options):
        cause = OSError("from Docker")
        raise RunnerError(
            f"Docker could not: {shown}, /mnt/pool/localmason/workspaces/1, /var/lib/docker/z: "
            'exec: "/work/src/run": no such file'
        ) from cause

    monkeypatch.setattr(server.runner, "start", fail)
    _, _, reason = server.result(server.submit())
    assert data.name + "/" not in reason and str(data.parent) not in reason
    assert "/mnt" not in reason and "/var/lib" not in reason and "\\\\" not in reason
    assert "Docker could not" in reason and '"/work/src/run": no such file' in reason
    server.free = 0
    build_id = server.submit_github()
    server.github.failure = f"cannot write 'src/data/a': '{data / 'workspaces' / '2'}'"
    server.free = 100 * GIB
    _, _, reason = server.result(build_id)
    assert "'src/data/a'" in reason and str(data) not in reason


# Logs


def test_the_log_and_progress_reach_the_store_while_it_runs(server):
    server.runner.script(1, 1, output=[b"##progress 40 half", b"way\n"], block=True)
    server.submit()
    until(lambda: server.view(1).progress)
    view = server.view(1)
    assert (view.progress, view.progress_message, view.log_size) == (40, "halfway", 21 + 1)
    assert view.state == State.RUNNING


def test_the_store_has_all_of_the_log_when_the_build_ends(idle, monkeypatch):
    idle.timing = replace(FAST, tick=PATIENCE)  # so only the end can have stored it
    idle.limits(log_cap=30)
    idle.runner.script(1, 1, output=[b"x" * 40, b"\n##progress 90 almost"])
    idle.start()
    finish, seen = idle.store.finish, []

    def look(build_id, *args, **kwargs):
        seen.append(idle.view(build_id))
        return finish(build_id, *args, **kwargs)

    monkeypatch.setattr(idle.store, "finish", look)
    idle.submit()
    assert idle.finished(1).state == State.PASSED
    [view] = seen
    assert view.log_cut and view.log_size == idle.engine.log(1).size > 30
    assert (view.progress, view.progress_message) == (90, "almost")


def test_much_output_makes_few_updates(idle, monkeypatch):
    idle.timing = replace(FAST, tick=PATIENCE)
    idle.runner.script(1, 1, output=[b"##progress %d\n" % (n % 100) for n in range(500)])
    idle.start()
    update, updates = idle.store.update, []

    def count(build_id, **fields):
        updates.append(fields)
        return update(build_id, **fields)

    monkeypatch.setattr(idle.store, "update", count)
    idle.submit()
    idle.finished(1)
    assert len([fields for fields in updates if "log_size" in fields]) <= 2


# Restarts


def test_recovery_running(idle):
    idle.project(setup=(("install",),))
    idle.runner.script(1, 1, output=[b"installed\n"])
    idle.runner.script(1, 2, output=[b"one \xe2\x82", b"\xac\n", b"two\n"], block=True)
    idle.start()
    idle.submit()
    until(lambda: idle.text(1) == "installed\none €\ntwo\n")
    idle.restart()
    until(lambda: idle.text(1) == "installed\none €\ntwo\n")
    assert idle.view(1).state == State.RUNNING
    idle.runner.release(1, 2)
    assert idle.result(1) == (State.PASSED, 0, None)
    assert idle.text(1) == "installed\none €\ntwo\n"
    assert idle.started(1) == [1, 2]


@pytest.mark.parametrize("start", ["right before", "after"])
def test_recovery_of_a_step_that_starts_as_the_server_stops(idle, monkeypatch, start):
    """It was stored as started, so the next server looks for its container."""
    idle.runner.script(1, 1, block=True)
    idle.start()
    engine, start_step, go = idle.engine, idle.runner.start, threading.Event()
    close = engine.close

    def late(*args, **options):
        assert (go if start == "right before" else engine._closed).wait(PATIENCE)
        start_step(*args, **options)

    async def closing():
        if start == "right before":
            go.set()
            idle.until_started(1)
        await close()

    monkeypatch.setattr(idle.runner, "start", late)
    monkeypatch.setattr(engine, "close", closing)
    idle.submit()
    idle.until_state(1, State.RUNNING)
    idle.restart()
    idle.runner.release(1, 1)
    assert idle.result(1) == (State.PASSED, 0, None)
    assert idle.started(1) == [1]


def test_recovery_missing_container(idle):
    idle.runner.script(1, 1, block=True)
    idle.start()
    idle.submit()
    idle.until_started(1)
    idle.close()
    idle.runner.remove(1)
    idle.start()
    state, code, reason = idle.result(1)
    assert (state, code) == (State.ERROR, None) and "container" in reason


def exited_while_down(idle, **exit):
    """The first step of build 1 ended while no server was there."""
    idle.runner.script(1, 1, block=True)
    idle.start()
    idle.submit()
    idle.until_started(1)
    idle.close()
    idle.runner.leftover(1, 1, output=[b"done\n"], **exit)


@pytest.mark.parametrize("code", [137, 143])
def test_recovery_interrupted(idle, code):
    exited_while_down(idle, exit_code=code)
    idle.start()
    assert idle.result(1) == (State.ERROR, None, "interrupted by a server restart")
    assert idle.text(1) == "done\n"


def test_recovery_after_the_host_lost_power(idle):
    """Docker gives 255 to containers that it finds dead when it starts."""
    exited_while_down(idle, exit_code=255)
    idle.start()
    assert idle.result(1) == (State.ERROR, None, "interrupted by a server restart")


def test_recovery_out_of_memory(idle):
    exited_while_down(idle, exit_code=137, oom=True)
    idle.start()
    assert idle.result(1) == (State.FAILED, 137, "out of memory")


@pytest.mark.parametrize("setup", [(), (("install",),)])
def test_recovery_finished_while_down(idle, setup):
    idle.project(setup=setup)
    exited_while_down(idle)
    idle.start()
    assert idle.result(1) == (State.PASSED, 0, None)
    assert idle.started(1) == [1, 2][: len(setup) + 1]


def test_recovery_failed_while_down(idle):
    exited_while_down(idle, exit_code=3)
    idle.now += timedelta(days=1)  # it did not time out: it was over
    idle.start()
    assert idle.result(1) == (State.FAILED, 3, None)


def test_a_queued_build_over_a_later_limit_does_not_stop_the_start(idle):
    """As after an update that lowers what a command may have."""
    idle.free = 0  # so that it waits
    idle.start()
    sent = files_request().model_copy(update={"command": ["x" * (COMMAND_BYTES + 1)]})
    with pytest.raises(ValueError):
        BuildRequest.model_validate(sent.model_dump())
    idle.engine.submit(sent, idle.caller, idle.zip())
    idle.restart()
    idle.until_waiting(1, LOW_DISK)
    assert idle.files_left() == [f"build-{sent.request_id}.zip"]
    assert idle.engine.submit(sent, idle.caller, idle.zip())[0].id == 1  # it is still known
    assert idle.engine.cancel(1, idle.caller).state == State.CANCELLED
    assert idle.files_left() == []


def test_a_restart_does_not_extend_the_time(idle):
    idle.runner.script(1, 1, block=True)
    idle.start()
    idle.submit()
    idle.until_started(1)
    idle.close()
    idle.now += timedelta(seconds=1800)
    idle.start()
    assert idle.finished(1).state == State.TIMED_OUT


def test_a_cancel_survives_a_restart(idle):
    idle.runner.script(1, 1, block=True)
    idle.start()
    idle.submit()
    idle.until_started(1)
    idle.runner.failing.add("stop")
    idle.engine.cancel(1, idle.caller)
    idle.close()
    idle.runner.failing.clear()
    idle.start()
    assert idle.finished(1).state == State.CANCELLED


@pytest.mark.parametrize("kind", ["files", "github"])
def test_a_restart_during_the_fetch_starts_it_again(idle, kind, monkeypatch):
    unpack, unpacking = engine_module.unpack, threading.Event()

    def slow(entries, target):
        (target / "half").write_bytes(b"x")
        unpacking.set()
        idle.engine._closed.wait(PATIENCE)
        return unpack(entries, target)

    with monkeypatch.context() as patch:
        patch.setattr(engine_module, "unpack", slow)
        idle.start()
        build_id = idle.submit() if kind == "files" else idle.submit_github()
        assert unpacking.wait(PATIENCE)
        idle.close()
    idle.start()
    assert idle.result(build_id) == (State.PASSED, 0, None)
    assert idle.view(build_id).tree == TREE


def test_a_step_that_runs_may_finish_after_the_settings_changed(idle):
    idle.runner.script(1, 1, block=True)
    idle.start()
    idle.submit()
    idle.until_started(1)
    idle.close()
    idle.project(version="v2", setup=(("new",),))
    idle.start()
    idle.runner.release(1, 1)
    assert idle.result(1) == (State.PASSED, 0, None)
    assert idle.view(1).config_version == "v"


@pytest.mark.parametrize("projects", ["changed", "none"])
def test_no_step_starts_after_the_settings_changed(idle, projects):
    idle.project(setup=(("install",),))
    exited_while_down(idle)
    if projects == "changed":
        idle.project(version="v2")
    else:
        idle.limits(projects={})
    idle.start()
    state, code, reason = idle.result(1)
    assert (state, code) == (State.ERROR, None) and "submit the build again" in reason
    assert idle.started(1) == [1]


def test_a_recovered_build_keeps_the_share_it_was_started_with(idle):
    idle.project("large", cpus=13, memory=30 * GIB)
    idle.runner.script(1, 1, block=True)
    idle.start()
    idle.submit("large")
    idle.until_started(1)
    idle.close()
    idle.project("large", cpus=1, memory=GIB, version="v2")
    idle.start()
    idle.submit()
    idle.until_waiting(2)
    assert idle.started(2) == []
    idle.runner.release(1, 1)
    assert idle.finished(2).state == State.PASSED


def test_docker_that_is_not_ready_at_the_start_is_waited_for(idle):
    exited_while_down(idle)
    idle.runner.failing |= {"find", "labelled", "remove"}
    idle.start()
    idle.submit()
    idle.submit()
    idle.until_waiting(2, NO_DOCKER)  # nobody knows yet which containers are running
    idle.until_waiting(3, NO_DOCKER)
    assert idle.view(1).state == State.RUNNING and idle.started(2) == []
    idle.runner.failing.clear()
    assert idle.finished(1).state == idle.finished(2).state == State.PASSED


def test_containers_of_no_current_build_are_removed(idle):
    idle.start()
    idle.finished(idle.submit())
    idle.close()
    idle.runner.leftover(1, 1, running=True)
    idle.runner.leftover(77, 1, running=True)
    idle.runner.failing.add("remove")
    idle.start()
    idle.submit()
    idle.until_waiting(2)  # they may be using all of the share
    assert idle.started(2) == []
    idle.runner.failing.clear()
    assert idle.finished(2).state == State.PASSED
    assert idle.runner.labelled() == set()
    assert idle.view(1).state == State.PASSED


def test_an_exit_as_the_server_is_being_stopped_is_left_to_the_next_one(idle, monkeypatch):
    """A Docker that shuts down ends the builds and the server together."""
    idle.timing = replace(FAST, settle=PATIENCE)
    idle.runner.script(1, 1, exit_code=143)
    wait, answered = idle.runner.wait, threading.Event()

    def noted_wait(*args):
        answered.set()
        return wait(*args)

    monkeypatch.setattr(idle.runner, "wait", noted_wait)
    idle.start()
    idle.submit()
    assert answered.wait(PATIENCE)
    looks = idle.looks
    until(lambda: idle.looks > looks + 5)
    assert idle.view(1).state == State.RUNNING  # it waits for what else happens
    idle.close()
    idle.timing = FAST
    idle.start()
    assert idle.result(1) == (State.ERROR, None, "interrupted by a server restart")


def test_close_leaves_containers_and_ignores_what_comes_later(idle, monkeypatch):
    output = idle.runner.output

    def with_late_output(*args):
        yield from output(*args)
        yield b"late\n"

    monkeypatch.setattr(idle.runner, "output", with_late_output)
    idle.runner.script(1, 1, output=[b"one\n"], block=True)
    idle.start()
    idle.submit()
    until(lambda: idle.text(1) == "one\n")
    before = idle.engine
    idle.close()
    assert idle.runner.find(1, 1) == "running"
    idle.runner.release(1, 1)
    for thread in before._threads:
        thread.join(PATIENCE)
    idle.store = Store(idle.data / "localmason.db")
    assert idle.view(1).state == State.RUNNING
    assert (idle.data / "logs" / "1.log").read_bytes() == b"one\n"
    idle.store.close()


@pytest.mark.parametrize("call", ["start", "stop", "labelled"])
def test_close_is_quick_while_docker_hangs(idle, monkeypatch, call):
    hanging, over = threading.Event(), threading.Event()
    original = getattr(idle.runner, call)

    def hang(*args, **options):
        hanging.set()
        over.wait(PATIENCE)
        return original(*args, **options)

    monkeypatch.setattr(idle.runner, call, hang)
    idle.runner.script(1, 1, block=True)
    idle.start()
    idle.submit()
    if call == "stop":
        idle.until_started(1)
        idle.engine.cancel(1, idle.caller)
    assert hanging.wait(PATIENCE)
    idle.engine._timing = replace(FAST, close=0.1)
    began = time.monotonic()
    asyncio.run(idle.engine.close())
    assert time.monotonic() - began < 5
    assert Timing().close <= 5
    engine, idle.engine = idle.engine, None
    over.set()
    # The step ends now. The threads that hung must not record that.
    until(lambda: idle.runner.remove(1) or not any(t.is_alive() for t in engine._threads))
    assert idle.view(1).state not in FINAL
    idle.store.close()


# The network of builds


OPEN = BuildNetwork(("172.30.0.0/16",), open_between_builds=True)
CLOSED = replace(OPEN, open_between_builds=False)
OPEN_WARNING = (
    "builds can reach each other on the network builds, as block_home_network is false: "
    "see docs/unraid.md"
)


def sweeps(server):
    """Wait for two more looks at the network."""
    seen = len(server.runner.looks)
    until(lambda: len(server.runner.looks) > seen + 1)


def test_the_network_is_read_in_each_sweep(idle, caplog):
    idle.runner.build_network = CLOSED
    idle.start()
    until(lambda: idle.engine.build_network == CLOSED)
    sweeps(idle)
    assert OPEN_WARNING not in caplog.messages
    idle.runner.build_network = replace(OPEN, subnets=("172.31.0.0/16",))
    until(lambda: idle.engine.build_network == idle.runner.build_network)


def test_an_open_network_is_warned_of_once(idle, caplog):
    idle.runner.build_network = OPEN
    idle.start()
    sweeps(idle)
    assert caplog.messages.count(OPEN_WARNING) == 1


def test_a_network_that_cannot_be_read_holds_up_nothing_else(idle, caplog, monkeypatch):
    idle.timing = replace(FAST, sweep=NEVER_AGAIN)
    idle.runner.failing.add("network")
    swept, sweep = [], Engine._sweep
    monkeypatch.setattr(Engine, "_sweep", lambda self: swept.append(1) or sweep(self))
    idle.start()
    assert idle.finished(idle.submit()).state == State.PASSED
    sweeps(idle)  # as it is soon tried again
    assert idle.engine.build_network is None
    about = [message for message in caplog.messages if "the fake was told to fail" in message]
    assert len(about) == 1 and "the network of builds" in about[0]
    idle.runner.failing.clear()
    until(lambda: idle.engine.build_network)
    assert len(swept) == 1  # only the look at the network is repeated


def test_the_last_known_network_is_kept(idle):
    idle.start()
    known = until(lambda: idle.engine.build_network)
    idle.runner.failing.add("network")
    sweeps(idle)
    assert idle.engine.build_network == known


# Cleaning up


def test_cleanup(server):
    server.runner.script(1, 1, output=[b"x\n"])
    server.finished(server.submit())
    server.finished(server.submit_github())
    assert server.files_left() == [] and server.runner.labelled() == set()
    assert server.text(1) == "x\n"
    server.now = datetime.now(UTC) + timedelta(days=29)
    server.finished(server.submit())
    assert server.view(1)
    server.now = datetime.now(UTC) + timedelta(days=31)
    until(lambda: server.view(1) is None and list((server.data / "logs").iterdir()) == [])


def test_leftovers_of_a_crash_are_deleted_and_nothing_else(idle, tmp_path):
    idle.free = 0
    idle.start()
    idle.submit()
    idle.until_waiting(1, LOW_DISK)
    idle.close()
    [kept] = idle.files_left()
    outside = tmp_path / "keep"
    outside.mkdir()
    (idle.data / "config.toml").touch()
    for name in ("workspaces/8/src", "workspaces/odd", "scratch/8/fetch-x", "trash/old"):
        (idle.data / name).mkdir(parents=True)
    for name in ("uploads/part-1", f"uploads/build-{UUID(int=5)}.zip", "logs/99.log"):
        (idle.data / name).touch()
    (idle.data / "cache" / "example").mkdir(exist_ok=True)
    idle.start()
    until(lambda: idle.files_left() == [kept] and not (idle.data / "logs" / "99.log").exists())
    assert outside.exists() and (idle.data / "config.toml").exists()
    assert (idle.data / "cache" / "example").exists()
    idle.free = 100 * GIB
    assert idle.finished(1).state == State.PASSED


def test_an_upload_that_is_arriving_is_left_alone(server):
    arriving = server.zip()
    server.finished(server.submit())
    looked = []
    labelled = server.runner.labelled
    server.runner.labelled = lambda: looked.append(1) or labelled()
    until(lambda: len(looked) > 3)
    assert arriving.exists()


def test_a_workspace_that_cannot_be_deleted_is_tried_again(server, monkeypatch, caplog):
    remove, failures = workspace._remove_tree, [1, 1]

    def fail_twice(path):
        if failures:
            failures.pop()
            raise PermissionError("held by something")
        remove(path)

    server.runner.script(1, 1, block=True)
    server.submit()
    server.until_started(1)
    monkeypatch.setattr(workspace, "_remove_tree", fail_twice)
    server.runner.release(1, 1)
    assert server.finished(1).state == State.PASSED
    until(lambda: server.files_left() == [])
    assert "held by something" in caplog.text


def test_a_cache_within_its_limit_is_kept(server):
    server.runner.script(1, 1, block=True)
    server.submit()
    server.until_started(1)
    package = server.data / "cache" / "example" / "package"
    package.write_bytes(b"x")
    server.runner.release(1, 1)
    server.finished(1)
    assert package.exists()


def test_the_log_of_a_build_that_has_none(server):
    server.free = 0
    server.submit()
    log = server.engine.log(1)
    assert log.size == 0 and log.tail() == []


# Limits and causes that must outlast a restart, a full disk or a slow look


def until_idle_threads(engine):
    until(lambda: not any(t.is_alive() for t in engine._threads))


@pytest.mark.parametrize("code", [0, 143])
@pytest.mark.parametrize("step", [1, 2])
@pytest.mark.parametrize("limit", ["time", "disk"])
def test_a_limit_that_stopped_a_step_is_kept_over_a_restart(idle, monkeypatch, limit, step, code):
    idle.project(setup=(("install",),), timeout=60)
    idle.limits(workspace_limit=MIB)
    idle.runner.script(1, step, exit_code=code, block=True)
    idle.start()
    idle.submit()
    idle.until_started(1, step)
    began, large = idle.now, idle.data / "workspaces" / "1" / "large"
    stopping, may_stop = threading.Event(), threading.Event()

    def slow_stop(build_id):
        stopping.set()
        may_stop.wait(PATIENCE)
        idle.runner.release(build_id, step)

    with monkeypatch.context() as patch:
        patch.setattr(idle.runner, "stop", slow_stop)
        if limit == "time":
            idle.now += timedelta(seconds=60)
        else:
            large.write_bytes(os.urandom(MIB + 1))
        assert stopping.wait(PATIENCE)
        engine = idle.engine
        idle.close()
        # Only what was stored can tell now.
        idle.now = began
        large.unlink(missing_ok=True)
        may_stop.set()
        until_idle_threads(engine)
    idle.start()
    expected = {
        "time": (State.TIMED_OUT, None, None),
        "disk": (State.FAILED, None, "disk limit"),
    }
    assert idle.result(1) == expected[limit]
    assert idle.started(1) == list(range(1, step + 1))


def test_a_cause_that_cannot_be_stored_leaves_no_exit_code_to_misread(server, monkeypatch):
    update, stopped = server.store.update, []

    def fail(build_id, **fields):
        if "stop_cause" in fields:
            raise OSError("database trouble")
        return update(build_id, **fields)

    monkeypatch.setattr(server.store, "update", fail)
    monkeypatch.setattr(server.runner, "stop", stopped.append)
    server.runner.script(1, 1, block=True)
    server.submit()
    server.until_started(1)
    server.now += timedelta(days=1)
    assert server.result(1) == (State.TIMED_OUT, None, None)
    assert stopped == []  # after a stop and a crash, the next server could find an exit with 0


@pytest.mark.parametrize(
    ("after", "state"), [(1799, State.PASSED), (1800, State.TIMED_OUT), (90000, State.TIMED_OUT)]
)
def test_a_step_that_ended_while_down_is_judged_by_when(idle, after, state):
    idle.runner.script(1, 1, block=True)
    idle.start()
    idle.submit()
    idle.until_started(1)
    idle.close()
    idle.now += timedelta(seconds=after)
    idle.runner.leftover(1, 1)
    idle.now += timedelta(days=1)
    idle.start()
    assert idle.finished(1).state == state


def test_a_step_that_ended_late_before_anybody_looked(idle):
    idle.timing = replace(FAST, tick=NEVER_AGAIN)
    idle.start()
    idle.runner.clock = lambda: idle.now + timedelta(seconds=1800)
    assert idle.finished(idle.submit()).state == State.TIMED_OUT


@pytest.mark.parametrize("cancel", [False, True])
def test_a_step_that_ended_in_time_and_was_noticed_late(server, monkeypatch, cancel):
    output, may_end = server.runner.output, threading.Event()

    def slow_output(*args):
        yield from output(*args)
        may_end.wait(PATIENCE)

    monkeypatch.setattr(server.runner, "output", slow_output)
    server.runner.script(1, 1, block=True)
    server.submit()
    server.until_started(1)
    server.now += timedelta(seconds=1799)
    server.runner.release(1, 1)
    server.now += timedelta(seconds=1)
    until(lambda: server.engine._runs[1].cause)
    if cancel:
        server.engine.cancel(1, server.caller)
    may_end.set()
    assert server.finished(1).state == (State.CANCELLED if cancel else State.PASSED)
    assert server.store.internal(1).stop_cause is None


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("finish_time", [True, False])
def test_a_clock_set_back_does_not_undo_a_timeout(idle, monkeypatch, restart, finish_time):
    """The command handles the stop signal and exits with 0, before the deadline by the clock."""
    idle.runner.script(1, 1, block=True)
    idle.start()
    idle.submit()
    idle.until_started(1)
    began = idle.now
    stopping, may_stop = threading.Event(), threading.Event()

    def slow_stop(build_id):
        stopping.set()
        may_stop.wait(PATIENCE)
        idle.runner.release(1, 1)
        if not finish_time:
            idle.runner._containers[1, 1].finished_at = None

    with monkeypatch.context() as patch:
        patch.setattr(idle.runner, "stop", slow_stop)
        idle.now += timedelta(days=1)
        assert stopping.wait(PATIENCE)
        assert idle.store.internal(1).stopping
        idle.now = began
        engine = idle.engine
        if restart:
            idle.close()
        may_stop.set()
        if restart:
            until_idle_threads(engine)
            idle.start()
        assert idle.result(1) == (State.TIMED_OUT, None, None)


def test_a_timeout_stays_if_it_is_not_known_when_the_step_ended(server, monkeypatch):
    output, may_end = server.runner.output, threading.Event()

    def slow_output(*args):
        yield from output(*args)
        may_end.wait(PATIENCE)

    monkeypatch.setattr(server.runner, "output", slow_output)
    server.runner.script(1, 1, block=True)
    server.submit()
    server.until_started(1)
    began = server.now
    server.runner.release(1, 1)
    server.runner._containers[1, 1].finished_at = None
    server.now += timedelta(days=1)
    until(lambda: server.engine._runs[1].cause)
    server.now = began
    may_end.set()
    assert server.result(1) == (State.TIMED_OUT, None, None)


def test_a_timeout_stays_if_docker_cannot_say_whether_the_step_had_ended(server, monkeypatch):
    output, may_end, stopped = server.runner.output, threading.Event(), threading.Event()

    def slow_output(*args):
        yield from output(*args)
        may_end.wait(PATIENCE)

    monkeypatch.setattr(server.runner, "output", slow_output)
    monkeypatch.setattr(server.runner, "stop", lambda build_id: stopped.set())
    server.runner.script(1, 1, block=True)
    server.submit()
    server.until_started(1)
    server.runner.release(1, 1)  # in time
    server.runner.failing.add("find")
    server.now += timedelta(days=1)
    assert stopped.wait(PATIENCE)
    server.runner.failing.clear()
    may_end.set()
    assert server.result(1) == (State.TIMED_OUT, None, None)


@pytest.mark.parametrize("code", [137, 143, 255])
def test_a_deadline_during_the_wait_after_a_kill(idle, monkeypatch, code):
    idle.timing = replace(FAST, settle=0.3)
    idle.runner.script(1, 1, exit_code=code)
    wait = idle.runner.wait

    def then_time_passes(*args):
        result = wait(*args)
        idle.now += timedelta(days=1)
        return result

    monkeypatch.setattr(idle.runner, "wait", then_time_passes)
    idle.start()
    assert idle.result(idle.submit()) == (State.FAILED, code, None)


def test_a_step_that_is_found_to_be_in_time_during_a_look_at_the_clock(idle):
    idle.timing = replace(FAST, tick=NEVER_AGAIN)  # this test looks instead of the guard
    idle.runner.script(1, 1, exit_code=143, block=True)
    idle.start()
    idle.submit()
    idle.until_started(1)
    engine, run, may_end = idle.engine, idle.engine._runs[1], threading.Event()
    engine._settle = lambda: may_end.wait(PATIENCE)

    def look():
        if threading.current_thread() is threading.main_thread():
            idle.runner.release(1, 1)
            until(lambda: run.clock_stopped)
            return idle.now + timedelta(days=1)
        return idle.now

    engine._now = look
    assert not engine._interrupted(run)
    may_end.set()
    assert idle.result(1) == (State.FAILED, 143, None)


def test_a_time_limit_taken_back_does_not_hide_the_next_one(idle, monkeypatch):
    """The first step ended in time and was noticed late. The second goes over the disk limit."""
    idle.project(setup=(("install",),), timeout=60)
    idle.limits(workspace_limit=MIB)
    output, may_end = idle.runner.output, threading.Event()

    def slow_output(build_id, step):
        yield from output(build_id, step)
        if step == 1:
            may_end.wait(PATIENCE)

    monkeypatch.setattr(idle.runner, "output", slow_output)
    for step in (1, 2):
        idle.runner.script(1, step, block=True)
    idle.start()
    idle.submit()
    idle.until_started(1)
    began = idle.now
    idle.runner.release(1, 1)
    idle.now += timedelta(seconds=60)
    until(lambda: idle.store.internal(1).stop_cause == "timeout")
    idle.now = began
    may_end.set()
    idle.until_started(1, 2)
    monkeypatch.setattr(idle.runner, "stop", lambda build_id: None)
    (idle.data / "workspaces" / "1" / "large").write_bytes(os.urandom(MIB + 1))
    until(lambda: idle.store.internal(1).stop_cause == "disk limit")


def test_a_time_limit_taken_back_does_not_hide_a_full_cache(idle, monkeypatch):
    """The cache is found to be over its limit while the build is held to have timed out."""
    idle.project(setup=(("install",),), timeout=60)
    idle.limits(cache_limit=MIB)
    output, may_end = idle.runner.output, threading.Event()

    def slow_output(build_id, step):
        yield from output(build_id, step)
        if step == 1:
            may_end.wait(PATIENCE)

    monkeypatch.setattr(idle.runner, "output", slow_output)
    for step in (1, 2):
        idle.runner.script(1, step, block=True)
    idle.start()
    idle.submit()
    idle.until_started(1)
    began = idle.now
    idle.runner.release(1, 1)
    idle.now += timedelta(seconds=60)
    until(lambda: idle.store.internal(1).stop_cause == "timeout")
    write_large(idle)
    until(lambda: (hold := idle.engine._cache_holds.get("example")) and hold.over)
    idle.now = began
    may_end.set()
    assert idle.result(1) == (State.FAILED, None, "disk limit")


# Restarts of the whole machine


INTERRUPTED = (State.ERROR, None, "interrupted by a server restart")


@pytest.mark.parametrize("setup", [(), (("install",),)])
@pytest.mark.parametrize("code", [0, 3, 143])
def test_a_step_that_ended_before_the_machine_started(idle, code, setup):
    """A command that handles the stop signal may exit with 0 when the machine shuts down."""
    idle.project(setup=setup)
    exited_while_down(idle, exit_code=code)
    idle.now += timedelta(seconds=60)
    idle.boot = idle.now
    idle.start()
    assert idle.result(1) == INTERRUPTED
    assert idle.started(1) == [1]


def test_a_step_that_ended_after_the_machine_started(idle):
    idle.boot = idle.now - timedelta(seconds=1)
    exited_while_down(idle)
    idle.start()
    assert idle.finished(1).state == State.PASSED


@pytest.mark.parametrize("clock", [-1, 1], ids=["clock behind", "clock ahead"])
@pytest.mark.parametrize("code", [0, 3])
def test_a_restarted_machine_is_told_by_its_id(idle, code, clock):
    """Whatever the clock says, which may have been wrong before the restart or after it."""
    idle.boot_id = "first"
    exited_while_down(idle, exit_code=code)
    idle.boot_id, idle.boot = "second", idle.now + timedelta(hours=clock)
    idle.start()
    assert idle.result(1) == INTERRUPTED
    assert idle.started(1) == [1]


def test_a_clock_that_was_set_does_not_restart_a_machine(idle):
    idle.boot_id = "first"
    exited_while_down(idle)
    idle.boot = idle.now + timedelta(hours=1)
    idle.start()
    assert idle.result(1) == (State.PASSED, 0, None)


@pytest.mark.parametrize(("hours", "expected"), [(-1, (State.PASSED, 0, None)), (1, INTERRUPTED)])
def test_a_step_without_a_stored_id_is_judged_by_the_clock(idle, hours, expected):
    """As of a build from before the upgrade."""
    exited_while_down(idle)
    idle.boot_id, idle.boot = "first", idle.now + timedelta(hours=hours)
    idle.start()
    assert idle.result(1) == expected


def test_an_id_that_cannot_be_read_any_more_proves_nothing(idle):
    idle.boot_id, idle.boot = "first", idle.now - timedelta(hours=1)
    exited_while_down(idle)
    idle.boot_id = None
    idle.start()
    assert idle.result(1) == INTERRUPTED


def test_a_step_from_before_the_upgrade_that_still_runs_goes_on(idle):
    idle.runner.script(1, 1, block=True)
    idle.start()
    idle.submit()
    idle.until_started(1)
    idle.close()
    idle.boot_id = "first"
    idle.start()
    idle.runner.release(1, 1)
    assert idle.result(1) == (State.PASSED, 0, None)


def test_the_id_is_stored_with_each_step(idle):
    """A later step of the same build may start after the machine did."""
    idle.project(setup=(("install",),))
    idle.boot_id = "first"
    idle.runner.script(1, 1, block=True)
    idle.start()
    idle.submit()
    idle.until_started(1)
    assert idle.store.internal(1).boot_id == "first"
    idle.boot_id = "second"
    idle.runner.script(1, 2, block=True)
    idle.runner.release(1, 1)
    idle.until_started(1, 2)
    assert idle.store.internal(1).boot_id == "second"


@pytest.mark.parametrize(
    ("content", "expected"),
    [(b"an-id\n", "an-id"), (b"\n", None), (b"\xff", None), (None, None)],
)
def test_reading_the_id_of_a_run_of_the_machine(tmp_path, content, expected):
    path = tmp_path / "boot_id"
    if content is not None:
        path.write_bytes(content)
    assert engine_module.read_boot_id(path) == expected


def test_running_out_of_memory_comes_before_the_restart(idle):
    exited_while_down(idle, exit_code=137, oom=True)
    idle.boot = idle.now + timedelta(seconds=1)
    idle.start()
    assert idle.result(1) == (State.FAILED, 137, "out of memory")


def test_the_time_limit_comes_before_the_restart(idle):
    idle.runner.script(1, 1, block=True)
    idle.start()
    idle.submit()
    idle.until_started(1)
    idle.close()
    idle.now += timedelta(seconds=1800)
    idle.runner.leftover(1, 1)
    idle.boot = idle.now + timedelta(seconds=1)
    idle.start()
    assert idle.finished(1).state == State.TIMED_OUT


def test_the_disk_limit_covers_a_step_that_ended_while_down(idle):
    idle.limits(workspace_limit=MIB)
    exited_while_down(idle)
    (idle.data / "workspaces" / "1" / "large").write_bytes(os.urandom(MIB + 1))
    idle.boot = idle.now + timedelta(seconds=1)
    idle.start()
    assert idle.result(1) == (State.FAILED, None, "disk limit")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("cpu 1 2\nbtime 1798761600\nprocesses 5\n", datetime(2027, 1, 1, tzinfo=UTC)),
        ("cpu 1 2\n", None),
        ("btime soon\n", None),
        (None, None),
    ],
)
def test_reading_when_the_machine_started(tmp_path, text, expected):
    stat = tmp_path / "stat"
    if text is not None:
        stat.write_text(text)
    assert engine_module.read_boot_time(stat) == expected


# Closing


def test_a_log_that_cannot_be_closed_does_not_keep_the_engine_from_closing(idle, caplog):
    for build_id in (1, 2):
        idle.runner.script(build_id, 1, block=True)
    idle.timing = replace(FAST, tick=NEVER_AGAIN)  # so a guard ends only if it is woken
    idle.start()
    idle.submit()
    idle.submit()
    idle.until_started(1)
    idle.until_started(2)
    engine = idle.engine

    def fail():
        raise OSError("no space left on device")

    for run in engine._runs.values():
        run.log.close = fail
    engine._timing = replace(engine._timing, close=0.2)
    engine._shut_down()
    guards = [t for t in engine._threads if t.name.startswith("guard")]
    for guard in guards:
        guard.join(PATIENCE)
    assert len(guards) == 2 and not any(guard.is_alive() for guard in guards)
    assert caplog.text.count("no space left on device") == 2
    for run in engine._runs.values():
        del run.log.close


def test_close_does_not_stop_a_healthy_build(idle):
    """Also when it comes between the guard's looks at the engine and at the build."""
    idle.runner.script(1, 1, block=True)
    idle.start()
    idle.submit()
    idle.until_started(1)
    engine, look, stopped = idle.engine, idle.look, []
    idle.runner.stop = stopped.append

    def close_meanwhile():
        if threading.current_thread().name == "guard 1" and not engine._closed.is_set():
            threading.Thread(target=engine._shut_down, daemon=True).start()
            assert engine._closed.wait(PATIENCE)
        return look()

    engine._timing = replace(FAST, close=0.1)
    engine._now = close_meanwhile
    guard = next(t for t in engine._threads if t.name == "guard 1")
    guard.join(PATIENCE)
    assert engine._closed.is_set() and not guard.is_alive()
    assert stopped == [] and idle.runner.find(1, 1) == "running"


# A store that fails, as on a full disk


def unless(broken, original):
    def call(*args, **kwargs):
        if broken.is_set():
            raise OSError("database or disk is full")
        return original(*args, **kwargs)

    return call


@pytest.fixture
def breakable(server, monkeypatch):
    """Changes to its store fail while `broken` is set."""
    server.broken = threading.Event()
    for name in ("update", "finish"):
        monkeypatch.setattr(server.store, name, unless(server.broken, getattr(server.store, name)))
    return server


def until_freed(server, build_id):
    until(
        lambda: (
            build_id not in server.runner.labelled()
            and not (server.data / "workspaces" / str(build_id)).exists()
        )
    )


def test_the_time_limit_holds_while_the_store_fails(breakable, caplog):
    server = breakable
    server.runner.script(1, 1, output=[b"x"], block=True)
    server.submit()
    server.until_started(1)
    server.broken.set()
    server.now += timedelta(days=1)
    until_freed(server, 1)
    assert server.view(1).state == State.RUNNING
    server.submit()
    until(lambda: "disk is full" in caplog.text)
    server.broken.clear()
    assert server.result(1) == (State.TIMED_OUT, None, None)
    assert server.finished(2).state == State.PASSED


def test_the_disk_limit_holds_while_the_store_fails(idle, monkeypatch):
    idle.limits(workspace_limit=MIB)
    server = idle.start()
    broken = threading.Event()
    monkeypatch.setattr(server.store, "update", unless(broken, server.store.update))
    server.runner.script(1, 1, block=True)
    server.submit()
    server.until_started(1)
    broken.set()
    (server.data / "workspaces" / "1" / "large").write_bytes(os.urandom(MIB + 1))
    until_freed(server, 1)
    broken.clear()
    assert server.result(1) == (State.FAILED, None, "disk limit")


def test_a_full_disk_is_freed_before_the_end_is_stored(breakable, monkeypatch):
    server = breakable

    def fail(*args):
        server.broken.set()
        raise OSError("no space left on device")

    monkeypatch.setattr(engine_module.LogFile, "write", fail)
    server.runner.script(1, 1, output=[b"x"], block=True)
    server.submit()
    assert server.broken.wait(PATIENCE)
    until_freed(server, 1)
    server.now += timedelta(days=1)  # it had failed before
    assert server.view(1).state == State.RUNNING and 1 in server.engine._runs
    server.broken.clear()
    state, _, reason = server.result(1)
    assert state == State.ERROR and "internal error" in reason


@pytest.mark.parametrize("cancel", [False, True])
def test_the_right_end_is_stored_late(server, monkeypatch, cancel):
    broken = threading.Event()
    broken.set()
    monkeypatch.setattr(server.store, "finish", unless(broken, server.store.finish))
    server.runner.script(1, 1, exit_code=5)
    server.submit()
    server.until_started(1)
    until_freed(server, 1)
    server.now += timedelta(days=1)
    # A measurement that began before the step ended may come in now.
    server.engine._stop(server.engine._runs[1], engine_module.OVER_DISK_LIMIT)
    if cancel:
        server.engine.cancel(1, server.caller)
    broken.clear()
    expected = (State.CANCELLED, None, None) if cancel else (State.FAILED, 5, None)
    assert server.result(1) == expected


def test_containers_that_stay_do_not_keep_the_end_from_being_stored(server):
    server.runner.failing.add("remove")
    server.submit()
    server.until_state(1, State.PASSED)
    assert 1 in server.engine._runs
    server.runner.failing.clear()
    server.finished(1)


def test_a_build_that_nobody_runs_does_not_stay_active(server, monkeypatch):
    spawn, finish, failures = server.engine._spawn, server.store.finish, ["spawn", "finish"]

    def fail_once(name, original):
        def call(*args, **kwargs):
            if name in failures and args[0] in ("build 1", 1):
                failures.remove(name)
                raise RuntimeError("cannot do it")
            return original(*args, **kwargs)

        return call

    monkeypatch.setattr(server.engine, "_spawn", fail_once("spawn", spawn))
    monkeypatch.setattr(server.store, "finish", fail_once("finish", finish))
    server.submit()
    assert server.finished(1).state == State.ERROR
    assert failures == []


# Reading the free disk space


def test_free_disk_space_that_cannot_be_read(server, caplog):
    server.free = OSError("stale file handle")
    server.submit()
    server.until_waiting(1, "the server cannot read its free disk space")
    calls, free_disk = [], server.engine._free_disk
    server.engine._free_disk = lambda: calls.append(1) or free_disk()
    until(lambda: len(calls) > 5)
    assert caplog.text.count("stale file handle") == 1
    server.free = PermissionError("not allowed")
    until(lambda: "not allowed" in caplog.text)
    server.free = 100 * GIB
    assert server.finished(1).state == State.PASSED


# The package cache


MEASURING = "waiting until the project's package cache is measured"
CLEARING = "waiting until the project's package cache is cleared, as it is over its limit"
STUCK = "the server cannot clear the project's package cache, which is over its limit"


def write_large(server, project="example"):
    large = server.data / "cache" / project / "large"
    large.parent.mkdir(parents=True, exist_ok=True)
    large.write_bytes(os.urandom(MIB + 1))
    return large


def until_measured(server, project="example"):
    """Else a cache that is made too large after this could still end the build that runs."""
    until(lambda: engine_module.cache_target(project) in server.engine._sizes)


def test_a_cache_over_its_limit_ends_the_build(idle):
    idle.limits(cache_limit=MIB)
    idle.runner.script(1, 1, block=True)
    idle.start()
    idle.submit()
    idle.until_started(1)
    large = write_large(idle)
    assert idle.result(1) == (State.FAILED, None, "disk limit")
    assert idle.finished(idle.submit()).state == State.PASSED
    assert not large.exists()


def test_only_the_builds_that_ran_when_a_cache_went_over_are_stopped(idle, monkeypatch):
    idle.limits(cache_limit=MIB)
    for build_id in (1, 2):
        idle.runner.script(build_id, 1, block=True)
    idle.project("other")
    other = idle.data / "cache" / "other" / "package"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"x")
    stop, may_stop = idle.runner.stop, threading.Event()

    def slow_stop(build_id):
        if build_id == 2:
            may_stop.wait(PATIENCE)
        stop(build_id)

    monkeypatch.setattr(idle.runner, "stop", slow_stop)
    idle.start()
    for _ in range(7):
        idle.submit()
    idle.submit("other")
    idle.until_started(1)
    idle.until_started(2)
    large = write_large(idle)
    assert idle.result(1) == (State.FAILED, None, "disk limit")
    idle.until_waiting(3, CLEARING)
    idle.until_waiting(4, "waiting for 2 builds ahead or free CPU and memory")
    assert large.exists()  # as build 2 is using it
    may_stop.set()
    assert idle.result(2) == (State.FAILED, None, "disk limit")
    for build_id in range(3, 9):
        assert idle.finished(build_id).state == State.PASSED
    assert not large.exists() and other.exists()


def test_a_cache_that_cannot_be_cleared_keeps_the_next_build_waiting(idle, monkeypatch, caplog):
    idle.limits(cache_limit=MIB)
    large, path = write_large(idle), type(idle.data)
    rename, tries = path.rename, []

    def fail(self, target):
        tries.append(self)
        raise FileNotFoundError("no trash folder")

    monkeypatch.setattr(path, "rename", fail)
    idle.start()
    idle.submit()
    idle.submit()
    idle.until_waiting(1, STUCK)
    until(lambda: len(tries) > 5)
    assert caplog.text.count("no trash folder") == 1
    assert idle.engine.cancel(1, idle.caller).state == State.CANCELLED
    idle.until_waiting(2, STUCK)
    assert idle.runner.started == []
    monkeypatch.setattr(path, "rename", rename)
    assert idle.finished(2).state == State.PASSED
    assert not large.exists()


@pytest.fixture
def slow_cache(idle, monkeypatch):
    """Measuring a cache lasts until `may_measure` is set."""
    idle.measuring, idle.may_measure, idle.measured = threading.Event(), threading.Event(), 0
    measure = engine_module.over_limit

    def slow(folders, *args):
        folders = list(folders)
        found = measure(folders, *args)
        if folders[0].parent.name == "cache":
            idle.measuring.set()
            idle.may_measure.wait(PATIENCE)
            idle.measured += 1
        return found

    monkeypatch.setattr(engine_module, "over_limit", slow)
    yield idle
    idle.may_measure.set()


@pytest.mark.parametrize("why", ["disk", "cancel"])
def test_measuring_a_cache_does_not_hold_up_a_build_that_runs(slow_cache, why):
    server = slow_cache
    server.limits(workspace_limit=MIB)
    server.runner.script(1, 1, block=True)
    server.start()
    server.submit()
    server.until_started(1)
    assert server.measuring.wait(PATIENCE)
    if why == "disk":
        large = server.data / "workspaces" / "1" / "large"
        large.write_bytes(os.urandom(MIB + 1))
        assert server.result(1) == (State.FAILED, None, "disk limit")
    else:
        server.engine.cancel(1, server.caller)
        assert server.finished(1).state == State.CANCELLED


def test_seeing_to_an_old_cache_takes_no_time_of_a_build(slow_cache):
    server = slow_cache
    server.limits(cache_limit=MIB)
    large = write_large(server)
    server.start()
    server.submit()
    server.submit()
    server.until_waiting(1, MEASURING)
    assert server.engine.cancel(1, server.caller).state == State.CANCELLED
    server.until_waiting(2, MEASURING)
    server.now += timedelta(days=1)
    server.may_measure.set()
    assert server.finished(2).state == State.PASSED
    assert not large.exists()


def test_a_cache_is_measured_again_if_a_build_ended_meanwhile(slow_cache):
    """What the build wrote last may have come after the measurement had passed it."""
    server = slow_cache
    server.limits(cache_limit=MIB)
    server.timing = replace(FAST, cache=NEVER_AGAIN)
    for build_id in (1, 2):
        server.runner.script(build_id, 1, block=True)
    server.may_measure.set()
    server.start()
    server.submit()
    server.submit()
    server.until_started(1)
    server.until_started(2)
    until(lambda: server.measured == 1)
    server.may_measure.clear()
    server.measuring.clear()
    server.runner.release(1, 1)
    assert server.finished(1).state == State.PASSED
    assert server.measuring.wait(PATIENCE)
    large = write_large(server)
    server.runner.release(2, 1)
    assert server.finished(2).state == State.PASSED
    server.submit()
    server.until_waiting(3, MEASURING)
    server.may_measure.set()
    assert server.finished(3).state == State.PASSED
    assert not large.exists()


def test_the_next_build_does_not_inherit_a_large_cache(idle):
    """Also when it is waiting already, and so starts before the cache can be cleared."""
    idle.timing = replace(FAST, cache=NEVER_AGAIN)
    idle.limits(cache_limit=MIB, max_running=1)
    idle.runner.script(1, 1, block=True)
    idle.start()
    idle.submit()
    idle.submit()
    idle.until_started(1)
    until_measured(idle)
    large, found = write_large(idle), []
    start = idle.runner.start
    idle.runner.start = lambda *args, **options: (
        found.append(large.exists()) or start(*args, **options)
    )
    idle.runner.release(1, 1)
    assert idle.finished(2).state == State.PASSED
    assert found == [False]


def test_clearing_a_cache_is_tried_again(idle, monkeypatch):
    idle.timing = replace(FAST, cache=NEVER_AGAIN)
    idle.limits(cache_limit=MIB)
    idle.runner.script(1, 1, block=True)
    idle.start()
    idle.submit()
    idle.until_started(1)
    until_measured(idle)
    large, path = write_large(idle), type(idle.data)
    rename, failures = path.rename, [1, 1]

    def fail_twice(self, target):
        if failures:
            failures.pop()
            raise PermissionError("held by something")
        return rename(self, target)

    monkeypatch.setattr(path, "rename", fail_twice)
    idle.runner.release(1, 1)
    assert idle.finished(1).state == State.PASSED
    until(lambda: not large.exists() and idle.files_left() == [])


def test_a_large_cache_from_before_a_restart_is_cleared(idle):
    idle.limits(cache_limit=MIB)
    (idle.data / "cache" / "small").mkdir(parents=True)
    large = write_large(idle)
    idle.start()
    until(lambda: not large.exists())
    assert (idle.data / "cache" / "small").exists()


def test_the_cache_that_holds_up_the_queue_is_measured_first(idle, monkeypatch):
    """Then those that a later build may wait for, and only then those in use."""
    names = [f"p{n}" for n in range(8)]
    for name in names:
        idle.project(name)
        (idle.data / "cache" / name).mkdir(parents=True)
    idle.free = 0
    idle.start()
    until(lambda: not idle.engine._cache_holds)
    order, measure = [], engine_module.over_limit
    ask, asking, go = idle.engine._caches_by_urgency, threading.Event(), threading.Event()

    def noted(folders, *args):
        folders = list(folders)
        if folders[0].parent.name == "cache":
            order.append(folders[0].name)
        return measure(folders, *args)

    def held():
        asking.set()
        assert go.wait(PATIENCE)
        return ask()

    # The thread stands still before it reads the queue, so that it sees all that is set here.
    monkeypatch.setattr(idle.engine, "_caches_by_urgency", held)
    assert asking.wait(PATIENCE)
    monkeypatch.setattr(engine_module, "over_limit", noted)
    for name in ("p6", "p3"):
        idle.submit(name)
    idle.engine._cache_holds = {n: engine_module._CacheHold() for n in ("p1", "p3", "p6")}
    go.set()
    until(lambda: {"p6", "p3", "p1"} <= set(order))
    assert order[:3] == ["p6", "p3", "p1"]


def test_trouble_with_a_cache_that_comes_back_is_logged_again(idle, monkeypatch, caplog):
    measure, broken = engine_module.over_limit, threading.Event()

    def sometimes(folders, *args):
        if broken.is_set():
            raise PermissionError("no access")
        return measure(folders, *args)

    monkeypatch.setattr(engine_module, "over_limit", sometimes)
    (idle.data / "cache" / "example").mkdir(parents=True)

    def times():
        return caplog.text.count("the cache of project example: PermissionError: no access")

    broken.set()
    idle.start()
    for count in (1, 2):
        until(lambda count=count: times() == count)
        broken.clear()
        until(lambda: not idle.engine._cache_holds)
        broken.set()
        with idle.engine._lock:
            idle.engine._cache_holds["example"] = engine_module._CacheHold()


# Output that Docker no longer has


MISSING = (
    "\n[localmason: some output is missing here, because the server restarted and Docker "
    "keeps only the end of a long output. What follows may repeat some of the above.]\n"
)


@pytest.mark.parametrize(
    ("before", "kept", "text"),
    [
        (b"one\ntwo\n", b"three\n", "one\ntwo\n" + MISSING + "three\n"),
        (b"one\ntwo\n", b"", "one\ntwo\n" + MISSING),
        (b"one\ntwo\n", b"other\n", "one\ntwo\n" + MISSING + "other\n"),
        (b".\n" * 9, b".\n" * 3, ".\n" * 9 + MISSING + ".\n" * 3),
        (b"one\n", b"one\ntwo\n", "one\ntwo\n"),
        (b"a\xff\xe2\x82", b"a\xff\xe2\x82", "a\ufffd\ufffd"),
        (b"", b"three\n", "three\n"),
    ],
)
def test_output_that_docker_dropped_is_said_to_be_missing(idle, before, kept, text):
    idle.runner.script(1, 1, output=[bytes([byte]) for byte in before], block=True)
    idle.start()
    idle.submit()
    idle.until_started(1)
    until(lambda: idle.engine.log(1).size >= len(before.rstrip(b"\xe2\x82")))
    idle.close()
    idle.runner.leftover(1, 1, output=[bytes([byte]) for byte in kept])
    idle.start()
    assert idle.finished(1).state == State.PASSED
    assert idle.text(1) == text


def test_output_that_breaks_during_a_replay_is_not_said_to_be_missing(idle):
    idle.runner.script(1, 1, output=[b"one\n", b"two\n"], block=True)
    idle.start()
    idle.submit()
    until(lambda: idle.text(1) == "one\ntwo\n")
    idle.close()
    idle.runner.leftover(1, 1, output=[b"one\n"])
    idle.runner._containers[1, 1].broken_output = True
    idle.start()
    assert idle.finished(1).state == State.ERROR
    assert idle.text(1) == "one\ntwo\n"


def test_the_intervals_of_a_real_server():
    timing = Timing()
    assert timing.disk == 5 and timing.tick == 1 and timing.cache == 30
    assert timing.collect == 600 and timing.hang == 60
    assert timing.packages == 60 and timing.packages_look == 30
    assert timing.packages_anew == 300
    assert timing.image == 60


# The package cache that all projects share


WITHOUT = "LocalMason: the package cache is not available, so this build runs without it\n"


@pytest.fixture
def caching(idle):
    """A server with the package cache switched on, and a project with a setup step that waits."""
    idle.limits(packages_limit=50 * GIB)
    idle.project(setup=(("install",),))
    idle.runner.script(1, 1, block=True)
    return idle


def used(server, build_id=1):
    """For each step, whether it was started with the cache."""
    return [s.packages for s in list(server.runner.started) if s.build_id == build_id]


def told_of_cache(server, build_id=1):
    """Whether npm and Cargo are told of it, for a build that runs."""
    folder = server.data / "workspaces" / str(build_id)
    told = {(folder / name).exists() for name in ("home/.npmrc", ".cargo/config.toml")}
    assert len(told) == 1
    return told.pop()


def impatient(server):
    """Let no build wait for the cache longer than for one look."""
    server.timing = replace(FAST, packages=0.1)


def test_a_build_uses_the_cache_if_it_runs(caching):
    caching.start().submit()
    caching.until_started(1)
    assert told_of_cache(caching) and caching.store.internal(1).packages is True
    caching.runner.release(1, 1)
    assert caching.result(1) == (State.PASSED, 0, None)
    assert used(caching) == [True, True] and caching.text(1) == ""
    assert caching.runner.cache_stops == 0


@pytest.mark.parametrize("trouble", ["not healthy", "fails", "hangs"])
def test_a_build_runs_without_it_after_a_minute(caching, monkeypatch, caplog, trouble):
    impatient(caching)
    over = threading.Event()
    if trouble == "not healthy":
        caching.runner.cache_works = False
    elif trouble == "fails":
        caching.runner.failing.add("ensure_packages")
    else:
        monkeypatch.setattr(caching.runner, "ensure_packages", lambda **_: over.wait(PATIENCE))
    try:
        caching.start().submit()
        caching.until_started(1)
        assert not told_of_cache(caching) and caching.store.internal(1).packages is False
        # It does not wait or choose again.
        caching.runner.failing.clear()
        caching.runner.cache_works = True
        caching.runner.release(1, 1)
        assert caching.result(1) == (State.PASSED, 0, None)
    finally:
        over.set()
    assert used(caching) == [False, False] and caching.text(1) == WITHOUT
    assert any("build 1 runs without the package cache" in text for text in caplog.messages)


def test_a_build_waits_for_a_cache_that_is_starting(caching):
    caching.timing = replace(FAST, packages=NEVER_AGAIN, packages_look=NEVER_AGAIN)
    caching.runner.cache_works = False
    caching.start().submit()
    seen = until(lambda: caching.runner.cache_looks)
    until(lambda: caching.runner.cache_looks > seen + 2)  # it is asked again while a build waits
    assert caching.started(1) == []
    caching.runner.cache_works = True
    caching.until_started(1)
    assert used(caching) == [True]


def test_an_earlier_look_at_the_cache_does_not_count(caching):
    caching.timing = replace(FAST, packages=0.1, packages_look=NEVER_AGAIN)
    caching.start()
    until(lambda: caching.engine._packages_worked)
    caching.runner.cache_works = False
    caching.submit()
    caching.until_started(1)
    assert used(caching) == [False]


@pytest.mark.parametrize("works", [True, False])
def test_the_decision_outlives_a_restart(caching, works):
    impatient(caching)
    caching.runner.cache_works = works
    caching.start().submit()
    caching.until_started(1)
    caching.close()
    caching.runner.cache_works = not works
    caching.start()
    caching.runner.release(1, 1)
    assert caching.result(1) == (State.PASSED, 0, None)
    assert used(caching) == [works, works]
    assert caching.text(1) == ("" if works else WITHOUT)


def test_a_restart_while_a_build_waits_for_the_cache(caching):
    caching.timing = replace(FAST, packages=NEVER_AGAIN)
    caching.runner.cache_works = False
    caching.start().submit()
    until(lambda: told_of_wait(caching))
    caching.close()
    caching.runner.cache_works = True
    caching.start()
    caching.until_started(1)
    assert used(caching) == [True] and told_of_cache(caching)


def told_of_wait(server):
    """Whether build 1 has its files, and no decision yet."""
    there = (server.data / "workspaces" / "1" / "src" / "run.py").exists()
    return there and server.store.internal(1).packages is None


@pytest.mark.parametrize("state", [State.CANCELLED, State.TIMED_OUT])
def test_a_build_that_waits_for_the_cache_can_be_stopped(caching, state):
    caching.timing = replace(FAST, packages=NEVER_AGAIN)
    caching.runner.cache_works = False
    caching.start().submit()
    until(lambda: told_of_wait(caching))
    if state == State.CANCELLED:
        caching.engine.cancel(1, caching.caller)
    else:
        caching.now += timedelta(seconds=PROJECT.timeout)
    assert caching.finished(1).state == state
    assert caching.started(1) == []


def test_a_build_from_before_the_upgrade_runs_without_it(caching):
    """One that has begun. Nobody has told its npm of the cache."""
    limit = caching.config.packages_limit
    caching.limits(packages_limit=None)
    caching.start().submit()
    caching.until_started(1)
    caching.store.update(1, packages=None)  # as the upgrade leaves it
    caching.close()
    caching.limits(packages_limit=limit)
    caching.start()
    caching.runner.release(1, 1)
    assert caching.result(1) == (State.PASSED, 0, None)
    assert used(caching) == [False, False]


def test_a_cache_that_is_switched_off(server):
    """Nothing is said of it, and what is left of it is removed."""
    assert server.result(server.submit()) == (State.PASSED, 0, None)
    assert server.store.internal(1).packages is False and server.text(1) == ""
    assert used(server) == [False] and server.runner.cache_looks == 0
    until(lambda: server.runner.cache_stops == 1)
    until(lambda: not any(t.name == "packages" and t.is_alive() for t in server.engine._threads))


def test_removing_the_cache_is_tried_again(idle, caplog):
    idle.runner.failing.add("stop_packages")
    idle.start()
    until(lambda: any("told to fail: stop_packages" in text for text in caplog.messages))
    idle.runner.failing.clear()
    until(lambda: idle.runner.cache_stops == 1)


def test_a_cache_that_is_switched_off_stays_for_the_builds_that_use_it(caching):
    caching.start().submit()
    caching.until_started(1)
    caching.close()
    caching.limits(packages_limit=None)
    looked, holders = threading.Event(), []

    def stop():
        holders.append(caching.view(1).state)
        looked.set()

    caching.runner.stop_packages = stop
    caching.start()
    caching.runner.release(1, 1)
    assert caching.result(1) == (State.PASSED, 0, None)
    assert used(caching) == [True, True]
    assert looked.wait(PATIENCE) and holders == [State.PASSED]


def test_the_cache_is_looked_after_without_builds(caching, caplog):
    caching.timing = replace(FAST, packages_look=0.02)
    caching.runner.failing.add("ensure_packages")
    caching.start()
    until(lambda: caching.runner.cache_looks > 3)
    about = [text for text in caplog.messages if "told to fail: ensure_packages" in text]
    assert len(about) == 1 and about[0].startswith("the package cache: ")
    caching.runner.failing.clear()
    until(lambda: caching.engine._packages_worked)


def test_a_cache_that_stays_broken_is_made_anew(caching):
    caching.timing = replace(FAST, packages_look=0.02, packages_anew=0)
    caching.runner.cache_works = False
    caching.start()
    until(lambda: caching.runner.cache_anew > 1)  # as the new one does not work either
    caching.runner.cache_works = True
    until(lambda: caching.engine._packages_worked)
    anew, looks = caching.runner.cache_anew, caching.runner.cache_looks
    until(lambda: caching.runner.cache_looks > looks + 3)
    assert caching.runner.cache_anew == anew


def test_one_slow_look_does_not_make_the_cache_anew(caching, monkeypatch):
    """A single one can take longer than the cache may be broken."""
    caching.timing = replace(FAST, packages_look=0.02, packages_anew=0)
    caching.runner.cache_works = False
    ensure, looks = caching.runner.ensure_packages, []

    def noted(*, anew=False):
        looks.append(anew)
        return ensure(anew=anew)

    monkeypatch.setattr(caching.runner, "ensure_packages", noted)
    caching.start()
    until(lambda: looks.count(True) > 2)
    first = looks.index(True)
    second = looks.index(True, first + 1)
    assert first >= 2 and second - first > 2  # the new one is given as much time


def test_a_cache_that_is_broken_for_a_moment_is_left_alone(caching):
    caching.timing = replace(FAST, packages_look=0.02, packages_anew=NEVER_AGAIN)
    caching.runner.cache_works = False
    caching.start()
    until(lambda: caching.runner.cache_looks > 5)
    assert caching.runner.cache_anew == 0


def test_a_broken_cache_is_not_taken_from_a_build_that_uses_it(caching):
    """It may be unhealthy only because it has much to do."""
    caching.timing = replace(FAST, packages_look=0.02, packages_anew=0)
    caching.start().submit()
    caching.until_started(1)
    assert used(caching) == [True]
    caching.runner.cache_works = False
    looks = caching.runner.cache_looks
    until(lambda: caching.runner.cache_looks > looks + 5)
    assert caching.runner.cache_anew == 0
    caching.runner.release(1, 1)
    assert caching.finished(1).state == State.PASSED
    until(lambda: caching.runner.cache_anew)


def test_a_slow_look_at_the_network_does_not_undo_a_newer_one(idle, monkeypatch):
    idle.timing = replace(FAST, sweep=NEVER_AGAIN)
    server = idle.start()
    until(lambda: server.engine.build_network)  # after which the sweeper looks no more
    began, go_on = threading.Event(), threading.Event()
    newer = replace(CLOSED, subnets=("172.31.0.0/16",))

    def slow():
        began.set()
        assert go_on.wait(PATIENCE)
        return CLOSED

    answers = iter([slow, lambda: newer])
    monkeypatch.setattr(server.engine._runner, "network", lambda: next(answers)())
    first = threading.Thread(target=server.engine._look_at_network)
    first.start()
    assert began.wait(PATIENCE)
    assert server.engine._look_at_network()
    go_on.set()
    first.join(PATIENCE)
    assert server.engine.build_network == newer


def test_no_build_is_on_the_caches_network_before_it_is_known(caching):
    """As nobody may sign in from there."""
    caching.timing = replace(FAST, packages=NEVER_AGAIN)
    caching.runner.failing.add("network")
    caching.start().submit()
    until(lambda: told_of_wait(caching) and caching.runner.cache_looks > 2)
    assert caching.started(1) == []
    caching.runner.failing.clear()
    caching.until_started(1)
    assert caching.engine.build_network and used(caching) == [True]


# Files that a build made


NOT_COLLECTED = (
    "the server could not store the result at once, so it did not collect the build's files"
)


@pytest.fixture
def keeping(idle, tmp_path, monkeypatch):
    """A server that keeps files, and is yet to be started."""
    idle.kept = tmp_path / "artifacts"
    idle.kept.mkdir()
    idle.limits(artifacts_dir=idle.kept)
    monkeypatch.setattr(artifacts, "is_mounted", lambda folder: folder == idle.kept)
    return idle


class Gate:
    """Holds up a function of `artifacts` until open, or until the collecting is to stop."""

    def __init__(self, monkeypatch, name="collect", stops=True):
        self.reached, self.open = threading.Event(), threading.Event()
        original = getattr(artifacts, name)

        def call(*args, **kwargs):
            self.reached.set()
            stop = args[4] if stops else lambda: False
            until(lambda: self.open.is_set() or stop())
            return original(*args, **kwargs)

        monkeypatch.setattr(artifacts, name, call)


def run_out(server):
    """Let the time for collecting be over now, so that no test has to race against it."""
    server.engine._timing = replace(server.engine._timing, collect=0)


def kept_names(server):
    return sorted(path.name for path in server.kept.iterdir())


def until_kept(server, count):
    until(lambda: len(kept_names(server)) == count)


def test_files_of_a_build_are_kept(keeping):
    server = keeping.start()
    server.submit(artifacts=["docs", "run.py"])
    view = server.finished(1)
    assert (view.state, view.exit_code, view.reason) == (State.PASSED, 0, None)
    assert view.artifacts_requested == ["docs", "run.py"] and view.artifacts_reason is None
    path = server.engine.artifact(1, server.caller)
    assert [path.name] == kept_names(server)
    assert path.name.startswith("localmason-example-1-") and path.suffix == ".zip"
    with zipfile.ZipFile(path) as archive:
        assert archive.namelist() == ["docs/a.txt", "run.py"]
        assert archive.read("docs/a.txt") == b"a\n"
    found = view.artifacts
    assert (found.size, found.files, found.skipped) == (path.stat().st_size, 2, 0)
    assert found.expires_at == server.now + timedelta(days=7)
    assert server.files_left() == [] and server.runner.labelled() == set()


def test_the_name_of_a_zip_has_the_instance(keeping):
    keeping.limits(instance="dev")
    keeping.start().submit(artifacts=["docs"])
    keeping.finished(1)
    assert keeping.engine.artifact(1, keeping.caller).name.startswith("dev-example-1-")


def test_a_pass_is_stored_before_its_files_are_collected(keeping, monkeypatch):
    gate = Gate(monkeypatch)
    server = keeping.start()
    server.submit(artifacts=["docs"])
    assert gate.reached.wait(PATIENCE)
    assert server.store.internal(1).passed
    view = server.view(1)
    assert (view.state, view.exit_code) == (State.RUNNING, 0)
    assert view.progress_message == "collecting files" and view.artifacts is None
    with pytest.raises(KeyError):
        server.engine.artifact(1, server.caller)
    gate.open.set()
    view = server.finished(1)
    assert view.state == State.PASSED and view.artifacts and view.progress_message is None


@pytest.mark.parametrize(
    "event",
    [
        "cancel",
        "timeout",
        "disk limit",
        "restart",
        "containers gone",
        "reboot",
        "reboot, clock behind",
        "cancel, restart",
    ],
)
def test_nothing_changes_a_stored_pass(keeping, monkeypatch, event):
    gate = Gate(monkeypatch)
    if event == "reboot, clock behind":
        keeping.boot_id = "first"
    keeping.limits(workspace_limit=MIB)
    server = keeping.start()
    if event == "containers gone" or event.startswith("reboot"):
        server.runner.failing.add("remove")
    server.submit(artifacts=["docs"])
    assert gate.reached.wait(PATIENCE)
    run = server.engine._runs[1]
    if event.startswith("cancel"):
        if event != "cancel":  # so that the next server has only what cancel() stored
            monkeypatch.setattr(server.engine, "_store_end", lambda *args: False)
        assert server.engine.cancel(1, server.caller).state == State.RUNNING
    elif event == "timeout":
        server.now += timedelta(days=1)
        server.engine._stop(run, engine_module.TIMED_OUT)
        assert not server.engine._interrupted(run)
    elif event == "disk limit":
        (server.data / "workspaces" / "1" / "large").write_bytes(os.urandom(MIB + 1))
        server.engine._stop(run, engine_module.OVER_DISK_LIMIT)
    if event not in ("cancel", "timeout", "disk limit"):
        server.close()
        server.runner.failing.clear()
        if event == "containers gone":
            server.runner.remove(1)
        elif event.startswith("reboot"):
            server.runner.leftover(1, 1, exit_code=143)
            server.boot = server.now + timedelta(hours=1 if event == "reboot" else -1)
            server.boot_id = "second"
            server.now += timedelta(days=1)
        gate.open.set()
        server.start()
    if event != "cancel":  # which ends the wait by itself, and could come too late otherwise
        gate.open.set()
    view = server.finished(1)
    assert (view.state, view.exit_code, view.reason) == (State.PASSED, 0, None)
    if event.startswith("cancel"):
        assert view.artifacts is None and "cancelled" in view.artifacts_reason
        until_kept(server, 0)
    elif event.startswith("reboot"):  # what was not on the disk yet may be damaged
        assert view.artifacts is None and "machine was restarted" in view.artifacts_reason
        until_kept(server, 0)
    else:
        assert view.artifacts_reason is None
        assert [server.engine.artifact(1, server.caller).name] == kept_names(server)


def test_a_pass_without_files_is_stored_at_once_too(server, monkeypatch):
    """Nothing but the end is to be stored then, and a restart comes first."""
    monkeypatch.setattr(server.engine, "_store_end", lambda *args: False)
    server.submit()
    until(lambda: server.store.internal(1).passed)
    server.engine.cancel(1, server.caller)
    server.boot = server.now + timedelta(hours=1)  # which matters only to files
    server.restart()
    assert server.result(1) == (State.PASSED, 0, None)
    assert server.view(1).progress_message is None and server.view(1).artifacts_reason is None


def test_a_cancel_before_the_pass_is_stored_wins(keeping, monkeypatch):
    server = keeping.start()
    wait = server.runner.wait

    def cancel_then_answer(build_id, step):
        result = wait(build_id, step)
        server.engine.cancel(build_id, server.caller)
        return result

    monkeypatch.setattr(server.runner, "wait", cancel_then_answer)
    server.submit(artifacts=["docs"])
    assert server.result(1) == (State.CANCELLED, None, None)
    assert not server.store.internal(1).passed and kept_names(server) == []


@pytest.mark.parametrize("step", [1, 2])
def test_only_the_command_can_pass(keeping, step):
    keeping.project(setup=(("install",),))
    keeping.runner.script(1, step, exit_code=3)
    keeping.start().submit(artifacts=["docs"])
    assert keeping.result(1) == (State.FAILED, 3, None)
    assert not keeping.store.internal(1).passed


def test_a_failed_build_has_no_files(keeping):
    keeping.runner.script(1, 1, exit_code=3)
    server = keeping.start()
    server.submit(artifacts=["docs"])
    assert server.result(1) == (State.FAILED, 3, None)
    view = server.view(1)
    assert view.artifacts is None and "did not pass" in view.artifacts_reason
    assert kept_names(server) == []
    with pytest.raises(KeyError):
        server.engine.artifact(1, server.caller)


def test_collecting_gives_back_the_share(keeping, monkeypatch):
    gate = Gate(monkeypatch)
    keeping.project("large", cpus=13, memory=30 * GIB)
    keeping.limits(max_running=1)
    keeping.runner.script(2, 1, block=True)
    server = keeping.start()
    server.submit("large", artifacts=["docs"])
    assert gate.reached.wait(PATIENCE)
    assert server.engine.usage().cpus == server.engine.usage().memory == 0
    server.submit("large")  # also of the same project, as its cache is measured already
    server.until_started(2)
    assert server.view(1).state == State.RUNNING
    assert server.engine.usage().cpus == 13
    gate.open.set()
    assert server.finished(1).artifacts
    assert server.view(2).state == State.RUNNING
    server.runner.release(2, 1)
    server.finished(2)


def test_a_full_cache_is_cleared_while_files_are_collected(keeping, monkeypatch):
    """The build that is over does not use it any more."""
    gate = Gate(monkeypatch)
    keeping.limits(cache_limit=MIB)
    server = keeping.start()
    server.submit(artifacts=["docs"])
    assert gate.reached.wait(PATIENCE)
    large = server.data / "cache" / "example" / "large"
    large.write_bytes(os.urandom(MIB + 1))
    until(lambda: not large.exists())
    gate.open.set()
    assert server.finished(1).artifacts


def test_containers_that_stay_do_not_hold_up_the_files(keeping):
    """But they keep the share."""
    keeping.runner.failing.add("remove")
    server = keeping.start()
    server.submit(artifacts=["docs"])
    server.until_state(1, State.PASSED)
    assert server.view(1).artifacts and server.engine.usage().cpus == 6.5
    server.runner.failing.clear()
    server.finished(1)
    assert server.engine.usage().cpus == 0


@pytest.mark.parametrize("call", ["collect", "publish", "discard"])
def test_a_share_that_hangs_still_ends_as_passed(keeping, monkeypatch, call):
    gate = Gate(monkeypatch, call, stops=False)
    server = keeping.start()
    server.submit(artifacts=["docs"])
    assert gate.reached.wait(PATIENCE)
    run_out(server)
    try:
        view = server.finished(1)
        assert (view.state, view.exit_code, view.reason) == (State.PASSED, 0, None)
        assert view.artifacts is None and "took longer than" in view.artifacts_reason
        assert server.files_left() == []
        server.submit()  # nothing else waits for it
        assert server.finished(2).state == State.PASSED
    finally:
        gate.open.set()
    # Later, it deletes what it had made and changes nothing.
    until(
        lambda: not any("files of build" in t.name for t in server.engine._threads if t.is_alive())
    )
    until_kept(server, 0)
    assert server.view(1) == view
    until(lambda: server.store.zips() == [] and server.store.internal(1).artifact_name is None)
    assert server.engine._reserved == {}


@pytest.mark.parametrize("how", ["time", "cancel"])
def test_a_share_that_still_hangs_is_not_waited_for_again(keeping, monkeypatch, how):
    gate = Gate(monkeypatch, "publish", stops=False)
    server = keeping.start()
    server.submit(artifacts=["docs"])
    assert gate.reached.wait(PATIENCE)
    if how == "time":
        run_out(server)
    else:
        server.engine.cancel(1, server.caller)
    server.finished(1)
    server.engine._timing = replace(server.engine._timing, collect=NEVER_AGAIN, hang=0)
    server.submit(artifacts=["docs"])
    view = server.finished(2)
    assert view.state == State.PASSED and "does not answer" in view.artifacts_reason
    assert server.store.internal(2).artifact_attempts == 0
    gate.open.set()
    until(lambda: not server.engine._collecting)
    server.submit(artifacts=["docs"])
    assert server.finished(3).artifacts


def test_two_builds_are_collected_at_a_time(keeping, monkeypatch):
    """A third one waits for its turn, and its time has not begun by then."""
    gate = Gate(monkeypatch)
    server = keeping.start()
    for build_id in (1, 2):
        server.submit(artifacts=["docs"])
        until(lambda build_id=build_id: build_id in server.engine._collecting)
    for build_id in (3, 4):
        server.submit(artifacts=["docs"])
        until(lambda build_id=build_id: server.store.internal(build_id).passed)
        until(lambda build_id=build_id: server.engine._runs[build_id].share_returned)
    server.engine.cancel(4, server.caller)
    assert "cancelled" in server.finished(4).artifacts_reason
    assert set(server.engine._collecting) == {1, 2}
    assert server.store.internal(3).artifact_attempts == 0
    assert server.view(3).state == State.RUNNING
    gate.open.set()
    assert all(server.finished(build_id).artifacts for build_id in (1, 2, 3))


def test_the_time_counts_from_a_builds_own_turn(keeping, monkeypatch):
    gate = Gate(monkeypatch, stops=False)
    keeping.timing = replace(FAST, hang=NEVER_AGAIN)
    server = keeping.start()
    for build_id in (1, 2):
        server.submit(artifacts=["docs"])
        until(lambda build_id=build_id: build_id in server.engine._collecting)
    server.submit(artifacts=["docs"])
    until(lambda: server.engine._runs.get(3) and server.engine._runs[3].share_returned)
    run_out(server)
    for build_id in (1, 2):
        assert "took longer" in server.finished(build_id).artifacts_reason
    assert server.view(3).state == State.RUNNING
    server.engine._timing = replace(server.engine._timing, collect=NEVER_AGAIN)
    gate.open.set()
    assert server.finished(3).artifacts


def test_collecting_that_ends_the_server_is_not_tried_for_ever(keeping, monkeypatch):
    """As it could be what the server runs out of memory for."""
    gate = Gate(monkeypatch)
    server = keeping.start()
    server.submit(artifacts=["docs"])
    for attempt in (1, 2):
        until(lambda attempt=attempt: server.store.internal(1).artifact_attempts == attempt)
        assert gate.reached.wait(PATIENCE)
        server.restart()
    view = server.finished(1)
    assert (view.state, view.exit_code) == (State.PASSED, 0)
    assert view.artifacts is None and "broken off" in view.artifacts_reason
    assert server.store.internal(1).artifact_attempts == 2
    until_kept(server, 0)


def test_a_workspace_that_was_being_deleted_is_not_packed(keeping, monkeypatch):
    """The end could not be stored, and the server ended while it made room for that."""
    server = keeping.start()
    broken, deleting = threading.Event(), threading.Event()
    broken.set()
    monkeypatch.setattr(server.store, "finish", unless(broken, server.store.finish))

    def half(path):
        (path / "src" / "docs" / "a.txt").unlink()
        deleting.set()
        raise PermissionError("the server ends here")

    with monkeypatch.context() as patch:
        patch.setattr(workspace, "_remove_tree", half)
        server.submit(artifacts=["docs"])
        assert deleting.wait(PATIENCE)
        server.close()
    server.start()
    view = server.finished(1)
    assert view.state == State.PASSED and view.artifacts is None
    assert "workspace is gone" in view.artifacts_reason
    until_kept(server, 0)
    until(lambda: server.files_left() == [])


def test_what_cannot_be_collected_leaves_a_reason(keeping):
    server = keeping.start()
    server.submit(artifacts=["docs", "dist"])
    view = server.finished(1)
    assert view.state == State.PASSED and view.artifacts is None
    assert view.artifacts_reason == "'dist' does not exist after the build"
    until_kept(server, 0)


def test_a_lost_mount_is_not_written_to(keeping, monkeypatch):
    server = keeping.start()
    monkeypatch.setattr(artifacts, "is_mounted", lambda folder: False)
    server.submit(artifacts=["docs"])
    view = server.finished(1)
    assert view.state == State.PASSED and "not mounted" in view.artifacts_reason
    assert kept_names(server) == []


def test_a_full_share(keeping, monkeypatch):
    def fail(*args):
        raise OSError(28, "No space left on device", str(keeping.kept / "secret-name"))

    monkeypatch.setattr(artifacts, "publish", fail)
    server = keeping.start()
    server.submit(artifacts=["docs"])
    view = server.finished(1)
    assert view.state == State.PASSED
    assert view.artifacts_reason.endswith("No space left on device")
    until_kept(server, 0)


def test_an_owner_that_cannot_be_set_is_logged_once(keeping, monkeypatch, caplog):
    def refuse(path):
        raise PermissionError("not on this share")

    monkeypatch.setattr(artifacts, "give_to_owner", refuse)
    server = keeping.start()
    for build_id in (1, 2):
        server.submit(artifacts=["docs"])
        assert server.finished(build_id).artifacts
    assert caplog.text.count("not on this share") == 1


def test_a_workspace_that_is_gone_after_a_restart(keeping, monkeypatch):
    gate = Gate(monkeypatch)
    server = keeping.start()
    server.submit(artifacts=["docs"])
    assert gate.reached.wait(PATIENCE)
    server.close()
    assert workspace.delete(server.data / "workspaces" / "1")
    gate.open.set()
    server.start()
    view = server.finished(1)
    assert view.state == State.PASSED and "workspace is gone" in view.artifacts_reason


def test_a_server_that_ended_after_the_zip_was_there(keeping, monkeypatch):
    """The next one makes it again, and leaves no second one."""
    server = keeping.start()
    collected = threading.Event()
    monkeypatch.setattr(server.engine, "_finish", lambda *args: collected.set())
    server.submit(artifacts=["docs"])
    assert collected.wait(PATIENCE)
    [name] = kept_names(server)
    artifacts.part_of(server.kept / name).write_bytes(b"half")
    (server.kept / name).write_bytes(b"old")
    server.restart()
    assert server.finished(1).artifacts.size == (server.kept / name).stat().st_size > 3
    assert kept_names(server) == [name]


def test_a_pass_that_cannot_be_stored_at_once(keeping, monkeypatch):
    """As on a full disk, which the workspace has to leave before anything can be stored."""
    server = keeping.start()
    broken = threading.Event()
    broken.set()
    for name in ("keep_pass", "finish"):
        monkeypatch.setattr(server.store, name, unless(broken, getattr(server.store, name)))
    server.submit(artifacts=["docs"])
    server.until_started(1)
    until_freed(server, 1)
    assert server.view(1).state == State.RUNNING
    broken.clear()
    view = server.finished(1)
    assert view.state == State.PASSED and view.artifacts_reason == NOT_COLLECTED
    assert kept_names(server) == []


def keep(server, size, user=None):
    """Add a finished build with a zip of this size in the folder."""
    caller = caller_of(server.store, f"pc-of-{user}", user)
    store, request = server.store, files_request(artifacts=["docs"])
    with store.db.transaction():  # so that the engine does not see it before it has ended
        view, _ = store.add(
            request,
            caller=caller,
            config_version="v",
            commit=None,
            tree=TREE,
            max_queued=200,
            max_queued_each=50,
        )
        name = f"localmason-example-{view.id}-old.zip"
        store.update(view.id, state=State.RUNNING, artifact_name=name)
        assert store.keep_pass(view.id)
        expires_at = server.now + timedelta(days=7)
        store.finish(
            view.id,
            State.PASSED,
            files=Artifacts(size=size, files=1, skipped=0, sha256="0" * 64, expires_at=expires_at),
        )
        (server.kept / name).write_bytes(bytes(size))
    return view.id


def add_users(server, *names):
    server.store.accounts.create_user("boss", Role.ADMIN)
    for name in names:
        server.store.accounts.create_user(name, Role.USER, projects=["example"])


def has_files(server, build_id):
    return server.view(build_id).artifacts is not None


def test_the_oldest_of_who_has_most_goes_first(keeping):
    keeping.limits(artifacts_total=9_800)
    server = keeping.start()
    add_users(server, "anna", "ben")
    ids = [keep(server, size, user) for size, user in
           [(3500, "ben"), (3000, "anna"), (3000, "anna")]]  # fmt: skip
    build_id = server.submit(artifacts=["docs"])
    assert server.finished(build_id).artifacts
    assert [has_files(server, i) for i in ids] == [True, False, True]
    assert "make room" in server.view(ids[1]).artifacts_reason
    assert len(kept_names(server)) == 3
    with pytest.raises(Gone, match="make room"):
        server.engine.artifact(ids[1], caller_of(server.store, "pc-of-anna", "anna"))


def test_files_that_do_not_fit_at_all_are_not_kept(keeping):
    keeping.limits(artifacts_total=100)
    server = keeping.start()
    old = keep(server, 90)
    build_id = server.submit(artifacts=["docs"])
    view = server.finished(build_id)
    assert view.state == State.PASSED and "artifacts_total" in view.artifacts_reason
    assert has_files(server, old)  # as it would have gone for nothing


def test_no_room_is_made_for_what_was_given_up(keeping, monkeypatch):
    keeping.timing = replace(FAST, sweep=NEVER_AGAIN)
    keeping.limits(artifacts_total=2_100)
    server = keeping.start()
    old = [keep(server, 1000), keep(server, 1000)]
    gate = Gate(monkeypatch, "discard", stops=False)
    build_id = server.submit(artifacts=["docs"])
    assert gate.reached.wait(PATIENCE)
    run_out(server)
    assert "took longer" in server.finished(build_id).artifacts_reason
    gate.open.set()
    until(lambda: not server.engine._collecting)
    assert [has_files(server, i) for i in old] == [True, True]


def test_room_is_made_for_all_who_write_at_once(keeping, monkeypatch):
    """What another build is about to write counts, though it is not there yet."""
    gate = Gate(monkeypatch, "publish", stops=False)
    keeping.limits(artifacts_total=800)  # each may take about 420 at most
    server = keeping.start()
    server.submit(artifacts=["docs"])
    assert gate.reached.wait(PATIENCE)
    server.submit(artifacts=["docs"])
    assert "artifacts_total" in server.finished(2).artifacts_reason
    gate.open.set()
    assert server.finished(1).artifacts


def test_room_that_cannot_be_made(keeping, monkeypatch):
    keeping.limits(artifacts_total=3_100)
    server = keeping.start()
    old = keep(server, 3000)
    discard = artifacts.discard

    def refuse(path):
        if f"-{old}-" in path.name:
            raise PermissionError(13, "Permission denied", str(path))
        discard(path)

    monkeypatch.setattr(artifacts, "discard", refuse)
    build_id = server.submit(artifacts=["docs"])
    view = server.finished(build_id)
    assert view.state == State.PASSED and "Permission denied" in view.artifacts_reason
    assert str(server.kept) not in view.artifacts_reason


def test_a_zip_that_cannot_be_deleted_does_not_stand_in_the_way(keeping, monkeypatch):
    keeping.timing = replace(FAST, sweep=NEVER_AGAIN)
    keeping.limits(artifacts_total=6_100)
    server = keeping.start()
    stuck, other = keep(server, 3000), keep(server, 3000)
    discard = artifacts.discard

    def refuse(path):
        if f"-{stuck}-" in path.name:
            raise PermissionError(13, "Permission denied", str(path))
        discard(path)

    monkeypatch.setattr(artifacts, "discard", refuse)
    for _ in range(2):
        assert server.finished(server.submit(artifacts=["docs"])).artifacts
    assert not has_files(server, other)
    assert stuck in [zip_.build_id for zip_ in server.store.zips()]


def test_nothing_is_deleted_for_nothing(keeping, monkeypatch):
    """What cannot be deleted takes so much that the others would not be enough."""
    keeping.timing = replace(FAST, sweep=NEVER_AGAIN)
    keeping.limits(artifacts_total=3_200)
    server = keeping.start()
    stuck, other = keep(server, 3000), keep(server, 100)
    discard = artifacts.discard

    def refuse(path):
        if f"-{stuck}-" in path.name:
            raise PermissionError(13, "Permission denied", str(path))
        discard(path)

    monkeypatch.setattr(artifacts, "discard", refuse)
    view = server.finished(server.submit(artifacts=["docs"]))
    assert "Permission denied" in view.artifacts_reason and has_files(server, other)


def test_nothing_is_deleted_or_forgotten_without_the_mount(keeping, monkeypatch, caplog):
    server = keeping.start()
    old = keep(server, 100)
    looked = []
    monkeypatch.setattr(artifacts, "is_mounted", looked.append)
    until(lambda: looked)  # so that none goes on that still found it mounted
    server.now += timedelta(days=60)
    until(lambda: len(looked) > 3)
    assert server.view(old).artifacts and len(server.store.zips()) == 1
    assert len(kept_names(server)) == 1
    assert caplog.text.count("not mounted") == 1
    monkeypatch.setattr(artifacts, "is_mounted", lambda folder: True)
    until(lambda: server.view(old) is None)
    assert kept_names(server) == []


def test_only_known_zips_are_deleted(keeping):
    server = keeping.start()
    others = ["localmason-example-1-0123456789abcdef.zip", "photo.jpg", ".other.zip.part"]
    for name in others:
        (server.kept / name).touch()
    server.submit(artifacts=["docs"])
    assert server.finished(1).artifacts
    assert len(kept_names(server)) == 4
    server.now += timedelta(days=7)
    with pytest.raises(Gone, match="7 days"):
        server.engine.artifact(1, server.caller)
    until_kept(server, 3)
    assert kept_names(server) == sorted(others)
    view = until(lambda: server.view(1).artifacts is None and server.view(1))
    assert view.state == State.PASSED and "7 days" in view.artifacts_reason
    with pytest.raises(Gone):
        server.engine.artifact(1, server.caller)


def test_a_zip_goes_before_its_record(keeping, monkeypatch):
    broken = threading.Event()
    broken.set()
    server = keeping.start()
    old = keep(server, 100)
    plain = server.submit()
    server.finished(plain)
    monkeypatch.setattr(artifacts, "discard", unless(broken, artifacts.discard))
    server.now += timedelta(days=60)
    until(lambda: server.view(plain) is None)
    assert server.view(old) is not None and len(kept_names(server)) == 1
    broken.clear()
    until(lambda: server.view(old) is None)
    assert kept_names(server) == []


def test_a_zip_goes_with_a_record_that_is_kept_for_less_time(keeping):
    keeping.limits(keep_days=1, artifacts_keep_days=1000)
    server = keeping.start()
    old = keep(server, 100)
    server.now += timedelta(days=3)
    until(lambda: server.view(old) is None)
    assert kept_names(server) == []


def test_the_files_of_another_user_are_as_unknown(keeping):
    server = keeping.start()
    add_users(server, "anna", "ben")
    build_id = keep(server, 100, "anna")
    anna, ben = (caller_of(server.store, f"pc-of-{name}", name) for name in ("anna", "ben"))
    assert server.engine.artifact(build_id, anna).exists()
    for caller, wanted in ((ben, build_id), (anna, 99)):
        with pytest.raises(KeyError):
            server.engine.artifact(wanted, caller)


def test_a_repeated_request_from_before_the_upgrade_is_recognized(server):
    request = files_request()
    first, is_new = server.engine.submit(request, server.caller, server.zip())
    assert is_new and "artifacts" not in server.store.request(first.id)
    old = {
        "request_id": str(request.request_id),
        "project": "example",
        "command": ["test"],
        "source": {"kind": "files", "tree": TREE, "head": None, "dirty": True},
    }
    server.store.db.execute("UPDATE builds SET request = ?", (json.dumps(old),))
    again, is_new = server.engine.submit(request, server.caller, server.zip())
    assert (again.id, is_new) == (first.id, False)


def test_a_repeated_request_for_other_files_is_a_conflict(keeping):
    server = keeping.start()
    request = files_request(artifacts=["docs"])
    first = server.engine.submit(request, server.caller, server.zip())[0]
    assert server.engine.submit(request, server.caller, server.zip())[0].id == first.id
    other = files_request(request.request_id, artifacts=["run.py"])
    with pytest.raises(ConflictError):
        server.engine.submit(other, server.caller, server.zip())


def test_files_are_refused_without_a_folder(server):
    with pytest.raises(RequestError, match="keeps no files"):
        server.submit(artifacts=["docs"])
    assert server.files_left() == [] and server.view(1) is None


def test_files_from_when_there_was_a_folder(keeping):
    """They are out of reach, and the record stays, as the zip could not go before it."""
    server = keeping.start()
    old = keep(server, 100)
    server.close()
    server.limits(artifacts_dir=None)
    server.start()
    with pytest.raises(Gone):
        server.engine.artifact(old, server.caller)

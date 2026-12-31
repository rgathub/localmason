import asyncio
import os
import random
import threading
import time
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fakes import FakeGitHub, FakeRunner
from test_runner import PROJECT, config

from localmason import source
from localmason.protocol import FINAL, BuildRequest, State
from localmason.server import engine as engine_module
from localmason.server import workspace
from localmason.server.config import GIB, MIB
from localmason.server.engine import ConflictError, Engine, RequestError, Timing
from localmason.server.runner import RunnerError
from localmason.server.store import Store
from localmason.source import Entry

PATIENCE = 20  # seconds: only a test that fails waits this long
FILES = [Entry("run.py", "100755", b"print()\n"), Entry("docs/a.txt", "100644", b"a\n")]
TREE = source.tree_id(FILES)
LOW_DISK = "low disk space on the server"
WAITING = "waiting for 1 build ahead or free CPU and memory"
FAST = Timing(poll=0.02, tick=0.02, disk=0.02, retry=0.02, sweep=0.05, settle=0, close=5)


def until(condition):
    deadline = time.monotonic() + PATIENCE
    while not (value := condition()):
        assert time.monotonic() < deadline, "it did not happen in time"
        time.sleep(0.005)
    return value


class Server:
    """An engine with stand-ins around it, which can be restarted."""

    def __init__(self, data):
        self.data = data
        self.runner = FakeRunner()
        self.github = FakeGitHub(FILES)
        self.free = 100 * GIB
        self.now = datetime(2027, 1, 1, tzinfo=UTC)
        self.looks = 0  # at the clock
        self.timing = FAST
        self.config = replace(
            config(), data_dir=data, host_data_dir="/mnt/pool/localmason", projects={}
        )
        self.project()
        self.store = self.engine = None

    def look(self):
        self.looks += 1
        return self.now

    def project(self, name="example", version="v", **settings):
        values = {"github": "owner/name", "env": {}, "version": version, **settings}
        project = replace(PROJECT, name=name, **values)
        self.config = replace(self.config, projects=self.config.projects | {name: project})

    def limits(self, **settings):
        self.config = replace(self.config, **settings)

    def start(self):
        self.store = Store(self.data / "localmason.db")
        self.engine = Engine(
            self.config,
            self.store,
            self.runner,
            self.github,
            lambda: self.free,
            now=self.look,
            timing=self.timing,
        )
        asyncio.run(self.engine.start())
        return self

    def close(self):
        """As when the server is stopped. A worker held by a blocked step is given up."""
        if self.engine:
            held = any(
                self.runner.find(s.build_id, s.step) == "running" for s in self.runner.started
            )
            self.engine._timing = replace(self.engine._timing, close=0.2 if held else PATIENCE)
            asyncio.run(self.engine.close())
            assert held or not any(t.is_alive() for t in self.engine._threads)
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

    def submit(self, project="example", command=("test",), tree=TREE, upload=None):
        request = files_request(project=project, command=command, tree=tree)
        return self.engine.submit(request, "laptop", upload or self.zip()).id

    def submit_github(self, **fields):
        return self.engine.submit(github_request(**fields), "laptop", None).id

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


def files_request(request_id=None, project="example", command=("test",), tree=TREE, **fields):
    values = {"kind": "files", "tree": tree, "head": None, "dirty": True, **fields}
    return BuildRequest(
        request_id=request_id or uuid4(), project=project, command=list(command), source=values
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
        monkeypatch.setattr(workspace, "_give", lambda path: None)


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

    def start(self, build_id, step, project, command):
        with self._counting:
            self._given[build_id] = project
            given = self._given.values()
            totals = {
                "builds": len(given),
                "cpus": sum(p.cpus for p in given),
                "memory": sum(p.memory for p in given),
            }
            self.most |= Counter(totals)
        super().start(build_id, step, project, command)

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
    view = server.engine.cancel(1)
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


# Submitting


def test_a_submitted_build(server):
    upload = server.zip()
    server.free = 0
    request = files_request(command=("a", "b c"))
    view = server.engine.submit(request, "laptop", upload)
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
    first = server.engine.submit(request, "laptop", server.zip())
    by_ref = server.engine.submit(github, "laptop", None)
    server.finished(1)
    again = server.zip()
    assert server.engine.submit(request, "laptop", again).id == first.id
    assert not again.exists()
    server.github.failure = "GitHub could not be reached"  # it is not asked again
    assert server.engine.submit(github, "laptop", None).id == by_ref.id
    assert len(server.store.list()) == 2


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
    server.engine.submit(request, "laptop", server.zip())
    upload = server.zip()
    with pytest.raises(ConflictError):
        server.engine.submit(files_request(request.request_id, **different), "laptop", upload)
    assert not upload.exists()


def test_a_request_id_used_for_another_ref_is_a_conflict(server):
    request = github_request(ref="main")
    server.engine.submit(request, "laptop", None)
    with pytest.raises(ConflictError):  # though it is the same commit
        server.engine.submit(github_request(request.request_id, ref="v1"), "laptop", None)
    assert len(server.github.resolved) == 1


def test_the_same_request_at_once_is_one_build(server):
    server.free = 0
    request, uploads = files_request(), [server.zip() for _ in range(4)]
    barrier, ids = threading.Barrier(4), []

    def submit(upload):
        barrier.wait(PATIENCE)
        ids.append(server.engine.submit(request, "laptop", upload).id)

    threads = [threading.Thread(target=submit, args=(upload,)) for upload in uploads]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert ids == [1] * 4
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
        server.engine.submit(files_request(**fields), "laptop", upload)
    assert not upload.exists() and server.store.list() == []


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
        server.engine.submit(files_request(), "laptop", None)
    upload = server.zip()
    with pytest.raises(RequestError):
        server.engine.submit(github_request(), "laptop", upload)
    assert not upload.exists()


def test_a_ref_that_is_not_there_is_refused(server):
    server.github.failure = "owner/name@main was not found on GitHub: push it first"
    with pytest.raises(RequestError, match="push it first"):
        server.submit_github()
    assert server.store.list() == []


def test_an_upload_is_deleted_if_the_build_cannot_be_stored(server, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("disk trouble")

    monkeypatch.setattr(server.store, "add", fail)
    with pytest.raises(OSError, match="disk trouble"):
        server.submit()
    assert server.files_left() == []


# Running


def test_a_build_with_setup(idle):
    idle.project(setup=(("make", "venv"), ("install",)))
    idle.runner.script(1, 1, output=[b"one\n"])
    idle.runner.script(1, 2, output=[b"two\n"])
    idle.runner.script(1, 3, output=[b"three\n"])
    seen = []
    start = idle.runner.start

    def look(build_id, step, project, command):
        src = idle.data / "workspaces" / "1" / "src"
        view = idle.view(1)
        seen.append((step, view.state, view.step, (src / "run.py").read_bytes()))
        assert {p.name for p in src.parent.iterdir()} == {"src", "home", "venv"}
        assert (idle.data / "cache" / "example").is_dir()
        start(build_id, step, project, command)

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
    assert server.engine.cancel(2).state == State.CANCELLED
    assert server.engine.cancel(1).state in (State.RUNNING, State.CANCELLED)
    assert server.result(1) == (State.CANCELLED, None, None)
    server.free = 100 * GIB
    assert server.finished(server.submit()).state == State.PASSED
    assert server.started(2) == []


def test_cancel_during_a_fetch(server):
    server.github.block = True
    server.submit_github()
    assert server.github.fetching.wait(PATIENCE)
    server.engine.cancel(1)
    assert server.finished(1).state == State.CANCELLED
    assert server.runner.started == [] and server.files_left() == []


def test_cancel_during_a_start_that_no_stop_can_see(idle, monkeypatch):
    idle.timing = replace(FAST, retry=10 * PATIENCE)  # so the guard stops it only once
    server = idle.start()
    starting, may_start = threading.Event(), threading.Event()
    stopped_before = []
    start, stop = server.runner.start, server.runner.stop

    def slow_start(*args):
        starting.set()
        assert may_start.wait(PATIENCE)
        start(*args)

    def noted_stop(build_id):
        if not may_start.is_set():
            stopped_before.append(build_id)
        stop(build_id)

    monkeypatch.setattr(server.runner, "start", slow_start)
    monkeypatch.setattr(server.runner, "stop", noted_stop)
    server.runner.script(1, 1, block=True)
    server.submit()
    assert starting.wait(PATIENCE)
    server.engine.cancel(1)
    until(lambda: stopped_before)
    may_start.set()
    assert server.finished(1).state == State.CANCELLED


def test_cancel_after_the_exit_and_before_the_end_wins(server, monkeypatch):
    wait = server.runner.wait

    def cancel_then_answer(build_id, step):
        result = wait(build_id, step)
        server.engine.cancel(build_id)
        return result

    monkeypatch.setattr(server.runner, "wait", cancel_then_answer)
    assert server.result(server.submit()) == (State.CANCELLED, None, None)


def test_a_finished_build_keeps_its_result(server):
    assert server.finished(server.submit()).state == State.PASSED
    with pytest.raises(ConflictError, match="finished"):
        server.engine.cancel(1)
    assert server.view(1).state == State.PASSED


def test_cancel_of_an_unknown_build(server):
    with pytest.raises(KeyError):
        server.engine.cancel(99)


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
    server.engine.cancel(1)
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

    def fail(*args):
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
    idle.engine.cancel(1)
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
    idle.until_waiting(2)  # nobody knows yet which containers are running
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

    def hang(*args):
        hanging.set()
        over.wait(PATIENCE)
        return original(*args)

    monkeypatch.setattr(idle.runner, call, hang)
    idle.runner.script(1, 1, block=True)
    idle.start()
    idle.submit()
    if call == "stop":
        idle.until_started(1)
        idle.engine.cancel(1)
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
    rmtree, failures = workspace.shutil.rmtree, [1, 1]

    def fail_twice(path, **kwargs):
        if failures:
            failures.pop()
            raise PermissionError("held by something")
        rmtree(path, **kwargs)

    server.runner.script(1, 1, block=True)
    server.submit()
    server.until_started(1)
    monkeypatch.setattr(workspace.shutil, "rmtree", fail_twice)
    server.runner.release(1, 1)
    assert server.finished(1).state == State.PASSED
    until(lambda: server.files_left() == [])
    assert "held by something" in caplog.text


def test_a_large_cache_is_cleared_only_when_no_build_uses_it(idle):
    idle.limits(cache_limit=MIB)
    idle.runner.script(1, 1, block=True)
    idle.runner.script(2, 1, block=True)
    idle.start()
    idle.submit()
    idle.submit()
    idle.until_started(1)
    idle.until_started(2)
    large = idle.data / "cache" / "example" / "large"
    large.write_bytes(os.urandom(MIB + 1))
    other = idle.data / "cache" / "other"
    other.mkdir()
    idle.runner.release(1, 1)
    idle.finished(1)
    assert not (idle.data / "workspaces" / "1").exists()
    assert large.exists()
    idle.runner.release(2, 1)
    until(lambda: not large.exists())
    assert other.exists()
    assert idle.finished(idle.submit()).state == State.PASSED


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


def test_the_intervals_of_a_real_server():
    timing = Timing()
    assert timing.disk == 5 and timing.tick == 1

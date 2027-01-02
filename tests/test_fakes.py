"""FakeRunner must behave like DockerRunner in what the engine relies on."""

import threading
import time
from dataclasses import replace
from datetime import UTC, datetime

import fakes
import pytest
from fakes import FakeRunner
from test_runner import PROJECT

from localmason.server.runner import RunnerError, StepResult


def in_background(call):
    result = []
    thread = threading.Thread(target=lambda: result.append(call()), daemon=True)
    thread.start()
    return thread, result


def finished(thread, result):
    thread.join(5)
    assert not thread.is_alive()
    return result[0]


def test_a_started_step_is_recorded_and_plays_its_script():
    fake = FakeRunner()
    fake.script(7, 2, output=[b"one\n", b"\xff"], exit_code=137, oom=True)
    fake.start(7, 1, PROJECT, ["pip", "install"])
    fake.start(7, 2, PROJECT, ["python", "-V"])
    assert [(s.build_id, s.step, s.project, s.command) for s in fake.started] == [
        (7, 1, PROJECT, ("pip", "install")),
        (7, 2, PROJECT, ("python", "-V")),
    ]
    assert fake.find(7, 2) == "exited" and fake.find(7, 3) is None
    assert list(fake.output(7, 1)) == [] and fake.wait(7, 1) == StepResult(0, False)
    assert list(fake.output(7, 2)) == [b"one\n", b"\xff"]
    assert list(fake.output(7, 2)) == [b"one\n", b"\xff"]  # from the beginning every time
    assert fake.wait(7, 2) == StepResult(137, True)
    assert fake.labelled() == {7}
    fake.remove(7)
    assert fake.labelled() == set() and fake.find(7, 2) is None
    with pytest.raises(RunnerError):
        fake.wait(7, 2)
    with pytest.raises(RunnerError):
        list(fake.output(7, 2))


@pytest.mark.parametrize(
    ("end", "code"),
    [(lambda fake: fake.release(7, 1), 3), (lambda fake: fake.stop(7), 143)],
    ids=["release", "stop"],
)
def test_a_step_blocks_until_released_or_stopped(end, code):
    fake = FakeRunner()
    fake.script(7, 1, output=[b"began\n"], exit_code=3, block=True)
    fake.start(7, 1, PROJECT, ["sleep"])
    reading = in_background(lambda: (list(fake.output(7, 1)), fake.wait(7, 1)))
    reading[0].join(0.1)
    assert reading[0].is_alive() and fake.find(7, 1) == "running"
    end(fake)
    assert finished(*reading) == ([b"began\n"], StepResult(code, False))
    assert fake.find(7, 1) == "exited"


def test_a_release_waits_until_the_step_has_started():
    """Else a test fails whenever the engine is not that quick."""
    fake = FakeRunner()
    fake.script(7, 1, block=True)
    releasing = in_background(lambda: fake.release(7, 1))
    releasing[0].join(0.1)
    assert releasing[0].is_alive()
    fake.start(7, 1, PROJECT, ["sleep"])
    finished(*releasing)
    assert fake.find(7, 1) == "exited"
    fake.remove(7)
    began = time.monotonic()
    with pytest.raises(KeyError):
        fake.release(7, 1)
    assert time.monotonic() - began < fakes.PATIENCE / 2


def test_removing_ends_the_output_of_a_running_step():
    fake = FakeRunner()
    fake.script(7, 1, block=True)
    fake.start(7, 1, PROJECT, ["sleep"])
    reading = in_background(lambda: list(fake.output(7, 1)))
    fake.remove(7)
    assert finished(*reading) == []


def test_starting_a_step_again_ends_the_readers_of_its_old_container():
    fake = FakeRunner()
    fake.script(7, 1, output=[b"old\n"], block=True)
    fake.start(7, 1, PROJECT, ["sleep"])
    reading = in_background(lambda: list(fake.output(7, 1)))
    fake.start(7, 1, PROJECT, ["sleep"])
    assert finished(*reading) == [b"old\n"]
    assert fake.find(7, 1) == "running"


@pytest.mark.parametrize(
    ("project", "command"),
    [
        (PROJECT, []),
        (replace(PROJECT, cpus=0), ["x"]),
        (replace(PROJECT, env={"PATH": "/x"}), ["x"]),
    ],
)
def test_what_the_real_runner_refuses_is_refused(project, command):
    fake = FakeRunner()
    with pytest.raises(RunnerError):
        fake.start(7, 1, project, command)
    assert fake.started == [] and fake.labelled() == set()


def test_the_result_tells_when_the_step_ended():
    began, later = datetime(2027, 1, 1, tzinfo=UTC), datetime(2027, 1, 2, tzinfo=UTC)
    now = [began]
    fake = FakeRunner(clock=lambda: now[0])
    for step in (1, 2, 3):
        fake.script(7, step, block=step > 1)
        fake.start(7, step, PROJECT, ["x"])
    now[0] = later
    fake.release(7, 2)
    fake.stop(7)
    fake.leftover(8, 1)
    now[0] = datetime(2027, 1, 3, tzinfo=UTC)
    fake.stop(7)  # everything ended before
    assert fake.wait(7, 1).finished_at == began
    for build_id, step in ((7, 2), (7, 3), (8, 1)):
        assert fake.wait(build_id, step).finished_at == later


def test_the_output_can_fail_part_way():
    fake = FakeRunner()
    fake.script(7, 1, output=[b"one\n"], broken_output=True)
    fake.start(7, 1, PROJECT, ["x"])
    output = fake.output(7, 1)
    assert next(output) == b"one\n"
    with pytest.raises(RunnerError):
        next(output)
    assert fake.wait(7, 1) == StepResult(0, False)


def test_containers_left_from_before_a_restart():
    fake = FakeRunner()
    fake.leftover(7, 1, output=[b"done\n"], exit_code=143)
    fake.leftover(8, 2, running=True)
    assert fake.find(7, 1) == "exited" and fake.find(8, 2) == "running"
    assert fake.labelled() == {7, 8} and fake.started == []
    assert list(fake.output(7, 1)) == [b"done\n"]
    assert fake.wait(7, 1) == StepResult(143, False)
    fake.release(8, 2)
    assert fake.find(8, 2) == "exited"


@pytest.mark.parametrize(
    "call",
    [
        lambda f: f.start(7, 2, PROJECT, ["x"]),
        lambda f: f.find(7, 1),
        lambda f: list(f.output(7, 1)),
        lambda f: f.wait(7, 1),
        lambda f: f.stop(7),
        lambda f: f.remove(7),
        lambda f: f.labelled(),
        lambda f: f.ensure_packages(),
        lambda f: f.stop_packages(),
    ],
    ids=["start", "find", "output", "wait", "stop", "remove", "labelled"]
    + ["ensure_packages", "stop_packages"],
)
def test_it_can_be_told_to_fail(call, request):
    fake = FakeRunner()
    fake.leftover(7, 1)
    name = request.node.callspec.id
    fake.failing.add(name)
    with pytest.raises(RunnerError, match=name):
        call(fake)
    assert fake.started == [] and fake.healthy()
    fake.failing.clear()
    call(fake)


def test_it_can_be_unhealthy():
    fake = FakeRunner()
    assert fake.healthy()
    fake.failing.add("healthy")
    assert not fake.healthy()

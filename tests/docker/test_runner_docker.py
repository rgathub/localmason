"""DockerRunner against a real daemon.

Run as root in a container that has the Docker socket mounted, with:

LOCALMASON_TEST_IMAGE      the ID of an image with Python 3.13 and a shell
LOCALMASON_TEST_DATA       a data folder, as these tests see it
LOCALMASON_TEST_HOST_DATA  the same folder, as Docker sees it

To run several of these at once, give each its own LOCALMASON_TEST_FIRST_ID, the ID of its first
build (900001 if not set), far enough apart that no two use the same one.

It is instance "dev", so every container it makes has a name ending in "-dev".
"""

import itertools
import os
import shutil
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address, ip_network
from pathlib import Path

import docker
import pytest
from docker.errors import APIError

from localmason.server.config import GIB, MIB, Config, Project
from localmason.server.runner import DockerRunner, StepResult

SETTINGS = ("LOCALMASON_TEST_IMAGE", "LOCALMASON_TEST_DATA", "LOCALMASON_TEST_HOST_DATA")
MISSING = [name for name in SETTINGS if not os.environ.get(name)]
IMAGE, DATA, HOST_DATA = (os.environ.get(name, "") for name in SETTINGS)

pytestmark = [
    pytest.mark.docker,
    pytest.mark.skipif(bool(MISSING), reason=f"not set: {', '.join(MISSING)}"),
]

BUILD_IDS = itertools.count(int(os.environ.get("LOCALMASON_TEST_FIRST_ID") or 900001))
USER_ID = 64000
MEMORY = 512 * MIB


class Build:
    def __init__(self, runner: DockerRunner, build_id: int, workspace: Path):
        self.runner = runner
        self.id = build_id
        self.workspace = workspace

    def start(self, code: str, step: int = 1, memory: int = MEMORY) -> None:
        project = Project(
            name=f"test-{self.id}",
            image=IMAGE,
            github=None,
            setup=(),
            env={},
            cpus=1,
            memory=memory,
            timeout=60,
            version="test",
        )
        self.runner.start(self.id, step, project, ["python", "-c", code])

    def run(self, code: str, step: int = 1, memory: int = MEMORY) -> tuple[str, StepResult]:
        self.start(code, step, memory)
        output = b"".join(self.runner.output(self.id, step))
        return output.decode(errors="replace"), self.runner.wait(self.id, step)

    def succeed(self, code: str) -> str:
        output, result = self.run(code)
        assert result == StepResult(0, False), output
        return output


def make_runner(network: str = "bridge") -> DockerRunner:
    return DockerRunner(
        Config(
            instance="dev",
            data_dir=Path(DATA),
            host_data_dir=HOST_DATA,
            network=network,
            build_cpus=1,
            build_memory=MEMORY,
            server_cpus=1,
            server_memory=2 * GIB,
            max_running=1,
            min_free_disk=GIB,
            workspace_limit=GIB,
            cache_limit=GIB,
            log_cap=MIB,
            upload_limit=MIB,
            unpacked_limit=MIB,
            keep_days=1,
            projects={},
        )
    )


@contextmanager
def make_build(runner: DockerRunner) -> Iterator[Build]:
    build_id = next(BUILD_IDS)
    workspace = Path(DATA) / "workspaces" / str(build_id)
    cache = Path(DATA) / "cache" / f"test-{build_id}"
    try:
        for folder in (workspace, workspace / "src", workspace / "home", cache):
            folder.mkdir(parents=True, exist_ok=True)
            os.chown(folder, USER_ID, USER_ID)
        yield Build(runner, build_id, workspace)
    finally:
        try:
            runner.remove(build_id)
        finally:
            for folder in (workspace, cache):
                shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture
def build():
    with make_build(make_runner()) as build:
        yield build


@contextmanager
def make_network(name: str, options: dict[str, str]) -> Iterator[None]:
    api = docker.from_env(timeout=300).api
    api.create_network(name, driver="bridge", options=options)
    try:
        yield
    finally:
        deadline = time.monotonic() + 60
        while True:
            try:
                api.remove_network(name)
                break
            except APIError:  # Docker may still be busy with removing the containers on it
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.5)


def test_output_and_exit_code(build):
    code = "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"
    began = datetime.now(UTC)
    output, result = build.run(code)
    # Docker's clock is this machine's.
    assert began - timedelta(seconds=1) < result.finished_at < datetime.now(UTC)
    assert sorted(output.splitlines()) == ["err", "out"]
    assert result == StepResult(3, False)
    # The container has exited: all of it can still be read.
    assert build.runner.find(build.id, 1) == "exited"
    assert b"".join(build.runner.output(build.id, 1)).decode() == output
    assert build.id in build.runner.labelled()


def test_the_root_is_read_only_and_work_is_writable(build):
    build.succeed(
        """
import errno
[options] = [line.split()[3] for line in open("/proc/mounts") if line.split()[1] == "/"]
assert "ro" in options.split(","), options
try:
    open("/probe", "w")
except OSError as error:
    assert error.errno == errno.EROFS, error
else:
    raise AssertionError("the root filesystem took a file")
for path in ("/work/src/made", "/work/home/made", "/cache/made", "/tmp/made"):
    open(path, "w").close()
"""
    )
    assert (build.workspace / "src" / "made").stat().st_uid == USER_ID


def test_no_socket_capabilities_or_privileges(build):
    build.succeed(
        """
import os
status = dict(line.split(":", 1) for line in open("/proc/self/status"))
status = {name: value.strip() for name, value in status.items()}
assert int(status["CapEff"], 16) == 0, status["CapEff"]
assert int(status["CapBnd"], 16) == 0, status["CapBnd"]
assert status["NoNewPrivs"] == "1"
assert (os.getuid(), os.getgid()) == (64000, 64000)
assert not os.path.exists("/var/run/docker.sock")
assert not os.path.exists("/run/docker.sock")
"""
    )


def test_the_limits_are_in_force(build):
    build.succeed(
        f"""
def read(name):
    return open("/sys/fs/cgroup/" + name).read().split()
quota, period = read("cpu.max")
assert int(quota) == int(period), (quota, period)
assert read("memory.max") == ["{MEMORY}"], read("memory.max")
assert read("pids.max") == ["2048"], read("pids.max")
try:
    swap_limit = read("memory.swap.max")
except FileNotFoundError:
    swap_limit = None
[swap_there_is] = [l.split()[1] for l in open("/proc/meminfo") if l.startswith("SwapTotal:")]
# Docker leaves the limit out where the kernel cannot keep it. Then there must be no swap.
assert swap_limit == ["0"] or swap_there_is == "0", (swap_limit, swap_there_is)
"""
    )


def test_programs_run_from_tmp_and_work(build):
    build.succeed(
        """
import os, subprocess
for path in ("/tmp/program", "/work/src/program"):
    with open(path, "w") as file:
        file.write("#!/bin/sh\\necho ran\\n")
    os.chmod(path, 0o755)
    assert subprocess.check_output([path]) == b"ran\\n"
"""
    )


def test_too_much_memory_is_reported(build):
    _, result = build.run("x = b'x' * (256 * 1024 * 1024)", memory=64 * MIB)
    assert result.oom
    assert result.exit_code != 0


def test_stop_ends_a_process_that_ignores_the_signal(build):
    build.start(
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "print('ready', flush=True); time.sleep(120)"
    )
    output = build.runner.output(build.id, 1)
    assert next(output).startswith(b"ready")
    assert build.runner.find(build.id, 1) == "running"
    began = time.monotonic()
    build.runner.stop(build.id)
    result = build.runner.wait(build.id, 1)
    # The program sleeps for 120 seconds, so this still shows that it was killed. The bound is
    # wide because a slow disk can add 10 to 15 seconds to the exit of a container.
    assert time.monotonic() - began < 60
    assert result == StepResult(137, False)
    assert list(output) == []


def test_output_ends_when_the_container_is_removed(build):
    build.start("import time; print('ready', flush=True); time.sleep(120)")
    output = build.runner.output(build.id, 1)
    assert next(output).startswith(b"ready")
    ended = []  # with the rest of the output, or with what was raised

    def read():
        try:
            ended.append(list(output))
        except Exception as error:
            ended.append(error)

    reading = threading.Thread(target=read, daemon=True)
    reading.start()
    build.runner.remove(build.id)
    reading.join(60)
    assert ended == [[]]
    assert build.runner.find(build.id, 1) is None


def test_only_the_containers_of_earlier_steps_are_removed(build):
    for step in 1, 2, 3:
        build.start("pass", step)
        assert build.runner.wait(build.id, step).exit_code == 0
    build.runner.remove_before(build.id, 3)
    deadline = time.monotonic() + 60
    while len(build.runner._containers(build.id)) > 1 and time.monotonic() < deadline:
        time.sleep(0.2)
    assert [build.runner.find(build.id, step) for step in (1, 2, 3)] == [None, None, "exited"]


def test_another_instances_container_is_left_alone(build):
    client = docker.from_env(timeout=300)
    other = client.containers.create(
        IMAGE,
        name="localmason-test-other-dev",
        labels={
            "localmason.instance": "other-dev",
            "localmason.build": str(build.id),
            "localmason.step": "1",
        },
        mem_limit=64 * MIB,
        nano_cpus=10**9,
        network_mode="none",
    )
    try:
        assert build.id not in build.runner.labelled()
        assert build.runner.find(build.id, 1) is None
        build.runner.stop(build.id)
        build.runner.remove(build.id)
        other.reload()
        assert other.status == "created"
    finally:
        client.api.remove_container(other.id, v=True, force=True)


LISTEN = """
import socket, time
server = socket.create_server(("0.0.0.0", 8000))
print(socket.gethostbyname(socket.gethostname()), flush=True)
time.sleep(120)
"""
CONNECT = """
import socket
try:
    socket.create_connection(("{}", 8000), 5).close()
    print("connected")
except OSError as error:
    print("refused:", error)
"""


@pytest.mark.parametrize(
    ("name", "options", "is_open"),
    [
        ("localmason-test-open-dev", {}, True),
        (
            "localmason-test-closed-dev",
            {"com.docker.network.bridge.enable_icc": "false"},
            False,
        ),
    ],
)
def test_whether_builds_can_connect_to_each_other(name, options, is_open):
    with make_network(name, options):
        runner = make_runner(name)
        network = runner.network()
        assert network.open_between_builds == is_open
        with make_build(runner) as one, make_build(runner) as other:
            addresses = {}
            for build in (one, other):
                build.start(LISTEN)
                address = next(runner.output(build.id, 1)).decode().strip()
                assert any(ip_address(address) in ip_network(net) for net in network.subnets)
                addresses[build] = address
            for caller, listener in ((one, other), (other, one)):
                output, _ = caller.run(CONNECT.format(addresses[listener]), step=2)
                assert output.startswith("connected" if is_open else "refused"), output

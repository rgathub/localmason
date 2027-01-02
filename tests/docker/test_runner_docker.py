"""DockerRunner against a real daemon.

Run as root in a container that has the Docker socket mounted, with:

LOCALMASON_TEST_IMAGE         the ID of an image with Python 3.13 and a shell
LOCALMASON_TEST_DATA          a data folder, as these tests see it
LOCALMASON_TEST_HOST_DATA     the same folder, as Docker sees it
LOCALMASON_TEST_SERVER_IMAGE  the ID of LocalMason's own image, as built from this repository

To run several of these at once, give each its own LOCALMASON_TEST_FIRST_ID, the ID of its first
build (900001 if not set), far enough apart that no two use the same one. Or run
pytest with -n 3 --dist loadgroup: each worker then has its own IDs, names and data folder.

It is instance "dev", so every container it makes has a name ending in "-dev". An instance has only
one package cache, so for that each run has an instance of its own, whose name ends the same way.
"""

import itertools
import os
import shutil
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext, suppress
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address, ip_network
from pathlib import Path

import docker
import pytest
from docker.errors import APIError, NotFound

from localmason.server import runner as runner_module
from localmason.server.config import GIB, MIB, PACKAGES_HOST, Config, Project
from localmason.server.runner import PACKAGES_USER, DockerRunner, RunnerError, StepResult
from localmason.server.storage import Image, ImageKept

SETTINGS = (
    "LOCALMASON_TEST_IMAGE",
    "LOCALMASON_TEST_DATA",
    "LOCALMASON_TEST_HOST_DATA",
    "LOCALMASON_TEST_SERVER_IMAGE",
)
MISSING = [name for name in SETTINGS if not os.environ.get(name)]
IMAGE, DATA, HOST_DATA, SERVER_IMAGE = (os.environ.get(name, "") for name in SETTINGS)

pytestmark = [
    pytest.mark.docker,
    pytest.mark.skipif(bool(MISSING), reason=f"not set: {', '.join(MISSING)}"),
]

FIRST_ID = int(os.environ.get("LOCALMASON_TEST_FIRST_ID") or 900001)
if worker := os.environ.get("PYTEST_XDIST_WORKER"):
    FIRST_ID += 1000 * int(worker.removeprefix("gw"))
    DATA, HOST_DATA = f"{DATA}/{FIRST_ID}", f"{HOST_DATA}/{FIRST_ID}"
BUILD_IDS = itertools.count(FIRST_ID)
USER_ID = 64000
MEMORY = 512 * MIB


class Build:
    def __init__(self, runner: DockerRunner, build_id: int, workspace: Path, packages: bool):
        self.runner = runner
        self.id = build_id
        self.workspace = workspace
        self.packages = packages  # whether it uses the package cache

    def start(self, code: str, step: int = 1, memory: int = MEMORY, image: str = IMAGE) -> None:
        project = Project(
            name=f"test-{self.id}",
            image=image,
            github=None,
            setup=(),
            env={},
            cpus=1,
            memory=memory,
            timeout=60,
            version="test",
        )
        command = ["python", "-c", code]
        self.runner.start(self.id, step, project, command, packages=self.packages)

    def run(self, code: str, step: int = 1, **settings) -> tuple[str, StepResult]:
        self.start(code, step, **settings)
        output = b"".join(self.runner.output(self.id, step))
        return output.decode(errors="replace"), self.runner.wait(self.id, step)

    def succeed(self, code: str, step: int = 1, **settings) -> str:
        output, result = self.run(code, step, **settings)
        assert result == StepResult(0, False), output
        return output


def make_runner(network: str = "bridge", instance: str = "dev", **settings) -> DockerRunner:
    return DockerRunner(
        Config(
            instance=instance,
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
            server_image=SERVER_IMAGE,
            **settings,
        )
    )


@contextmanager
def make_build(runner: DockerRunner, packages: bool = False) -> Iterator[Build]:
    build_id = next(BUILD_IDS)
    workspace = Path(DATA) / "workspaces" / str(build_id)
    cache = Path(DATA) / "cache" / f"test-{build_id}"
    try:
        for folder in (workspace, workspace / "src", workspace / "home", cache):
            folder.mkdir(parents=True, exist_ok=True)
            os.chown(folder, USER_ID, USER_ID)
        yield Build(runner, build_id, workspace, packages)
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
def make_network(name: str, options: dict[str, str]) -> Iterator[str]:
    """Gives the address of this machine on the network."""
    api = docker.from_env(timeout=300).api
    api.create_network(name, driver="bridge", options=options)
    try:
        yield api.inspect_network(name)["IPAM"]["Config"][0]["Gateway"]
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
    """Rarely Docker never tells it: what it asks, the container's cgroup, can be gone by then."""
    for step in range(1, 6):
        _, result = build.run("x = b'x' * (256 * 1024 * 1024)", step, memory=64 * MIB)
        assert result.exit_code == 137
        if result.oom:
            return
    pytest.fail("Docker did not once tell that memory ran out")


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
        name=f"localmason-test-other-{FIRST_ID}-dev",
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
time.sleep(600)
"""
CONNECT = """
import socket
for address in {}:
    try:
        socket.create_connection(address, 5).close()
        print("connected")
    except OSError as error:
        print("refused:", error)
"""
# At once, as by a rule of the build's own. What Docker drops between its networks takes until the
# end of the time.
REFUSED = "refused: [Errno 111] Connection refused"


def connect(build: Build, *addresses: tuple[str, int], step: int = 1) -> list[str]:
    return build.succeed(CONNECT.format(addresses), step).splitlines()


@pytest.mark.parametrize(
    ("name", "options", "is_open"),
    [
        ("open", {}, True),
        ("closed", {"com.docker.network.bridge.enable_icc": "false"}, False),
    ],
)
def test_whether_builds_can_connect_to_each_other(name, options, is_open):
    name = f"localmason-test-{name}-{FIRST_ID}-dev"
    with make_network(name, options):
        runner = make_runner(name, block_home_network=False)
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
                [output] = connect(caller, (addresses[listener], 8000), step=2)
                assert output.startswith("connected" if is_open else "refused"), output


# The home network


@contextmanager
def make_listener(name: str, network: str, code: str) -> Iterator[str]:
    """A container that is not of a build. Gives the first that it prints."""
    with make_container(f"localmason-test-{name}-{FIRST_ID}-dev", network, code) as said:
        yield said


@contextmanager
def make_container(name: str, network: str, code: str) -> Iterator[str]:
    container = docker.from_env(timeout=300).containers.create(
        IMAGE,
        ["python", "-c", code],
        name=name,
        mem_limit=64 * MIB,
        nano_cpus=10**9,
        network_mode=network,
    )
    try:
        container.start()
        deadline = time.monotonic() + 60
        while not (said := container.logs().decode()).endswith("\n"):
            assert time.monotonic() < deadline, f"{name} did not start: {said}"
            time.sleep(0.2)
        yield said.strip()
    finally:
        container.remove(v=True, force=True)


LISTEN_TWICE = """
import socket, time
servers = [socket.create_server(("{}", 0)) for _ in range(2)]
print(*(server.getsockname()[1] for server in servers), flush=True)
time.sleep(600)
"""
BUILDS = f"localmason-test-builds-{FIRST_ID}-dev"


@pytest.fixture
def at_home() -> Iterator[list[tuple[str, int]]]:
    """Two open ports of this machine, at its address on the network of builds."""
    with (
        make_network(BUILDS, {}) as gateway,
        make_listener("gateway", "host", LISTEN_TWICE.format(gateway)) as ports,
    ):
        yield [(gateway, int(port)) for port in ports.split()]


def test_a_build_reaches_the_internet_and_nothing_at_home(at_home):
    with make_build(make_runner(BUILDS, block_home_network=False)) as build:
        assert connect(build, at_home[0]) == ["connected"]  # so it is the rules that refuse it
    home = f"localmason-test-home-{FIRST_ID}-dev"
    with (
        make_network(home, {}),
        make_listener("device", home, LISTEN) as device,
        make_build(make_runner(BUILDS)) as build,
    ):
        found = connect(build, at_home[0], (device, 8000), ("pypi.org", 443))
        assert found == [REFUSED, REFUSED, "connected"]


def test_builds_cannot_reach_each_other(at_home):
    """Also on a network that lets them, and where only one of the two has rules."""
    blocking, trusting = make_runner(BUILDS), make_runner(BUILDS, block_home_network=False)
    with (
        make_build(blocking) as listener,
        make_build(blocking) as other,
        make_build(trusting) as without_rules,
    ):
        listener.start(LISTEN)
        address = next(blocking.output(listener.id, 1)).decode().strip()
        assert connect(listener, (address, 8000), step=2) == ["connected"]
        assert connect(other, (address, 8000)) == [REFUSED]
        assert connect(without_rules, (address, 8000)) == ["refused: timed out"]


def test_a_build_cannot_change_its_rules(at_home):
    with make_build(make_runner(BUILDS)) as build:
        build.succeed(
            """
import subprocess
for command in ("iptables -F", "iptables -P INPUT ACCEPT", "ip6tables -P OUTPUT ACCEPT"):
    result = subprocess.run(command.split(), capture_output=True, text=True)
    print(command, result.returncode, result.stderr)
    assert result.returncode != 0
""",
            image=SERVER_IMAGE,
        )
        assert connect(build, at_home[0], step=2) == [REFUSED]


def test_an_allowed_address_is_reached(at_home):
    with make_build(make_runner(BUILDS, allow=(at_home[0],))) as build:
        assert connect(build, *at_home) == ["connected", REFUSED]


# The package cache


CACHE = f"test-{FIRST_ID}-dev"  # the instance, so that it is nobody else's cache


@contextmanager
def make_cache(network: str = "bridge", **settings) -> Iterator[DockerRunner]:
    """A runner whose package cache is empty and works."""
    runner = make_runner(network, instance=CACHE, packages_limit=GIB, **settings)
    folder = Path(DATA) / "packages"
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    os.chown(folder, *map(int, PACKAGES_USER.split(":")))
    try:
        deadline = time.monotonic() + 120
        while not runner.ensure_packages():
            assert time.monotonic() < deadline, docker_logs(f"localmason-packages-{CACHE}")
            time.sleep(0.5)
        yield runner
    finally:
        try:
            remove_cache(runner)
        finally:
            shutil.rmtree(folder, ignore_errors=True)


def remove_cache(runner: DockerRunner) -> None:
    deadline = time.monotonic() + 60
    while True:
        try:
            return runner.stop_packages()
        except RunnerError:  # Docker may still be busy with removing the containers on its network
            if time.monotonic() > deadline:
                raise
            time.sleep(0.5)


def docker_logs(name: str) -> str:
    return docker.from_env(timeout=300).api.logs(name).decode(errors="replace")


INSTALL = """
import json, subprocess, sys, urllib.parse, urllib.request
what = "iniconfig==2.0.0"
if {by_address}:
    page = "http://localmason-package-cache:8101/simple/iniconfig/"
    # In the form that pip asked for, as the other one is stored apart.
    form = dict(Accept="application/vnd.pypi.simple.v1+json")
    wanted = urllib.request.Request(page, headers=form)
    files = json.load(urllib.request.urlopen(wanted, timeout=30))["files"]
    [link] = [file["url"] for file in files if file["filename"].endswith("-2.0.0-py3-none-any.whl")]
    what = urllib.parse.urljoin(page, link)
command = [sys.executable, "-m", "pip", "install", "--no-deps", "--disable-pip-version-check"]
result = subprocess.run(
    [*command, "--target", "/work/src/installed", what],
    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
)
print(result.stdout)
sys.exit(result.returncode)
"""


def test_pip_gets_a_package_through_the_cache_twice():
    """The proxy's log names no requests. So the second time it has no way out, and the list and the
    file can only be what it has stored. pip is then given the address of the file, as it would
    otherwise ask for the metadata too, which is not stored."""
    with make_cache() as runner:
        for by_address in False, True:
            if by_address:
                api = docker.from_env(timeout=300).api
                api.disconnect_container_from_network(f"localmason-packages-{CACHE}", "bridge")
            with make_build(runner, packages=True) as build:  # each with an empty /cache
                said = build.succeed(INSTALL.format(by_address=by_address))
                assert (
                    "http://localmason-package-cache:8101/" in said and "Using cached" not in said
                )
                assert (build.workspace / "src" / "installed" / "iniconfig").is_dir()
                # The build's own way out is that of the other network.
                assert connect(build, ("pypi.org", 443), step=2) == ["connected"]


def test_the_cache_has_no_rights():
    with make_cache():
        api = docker.from_env(timeout=300).api
        found = api.inspect_container(f"localmason-packages-{CACHE}")
        assert [mount["Destination"] for mount in found["Mounts"]] == ["/packages"]
        assert not found["HostConfig"]["Privileged"]
        network = api.inspect_network(f"localmason-packages-{CACHE}")
        assert network["Internal"] and network["Labels"] == {"localmason.instance": CACHE}


@pytest.mark.parametrize("block", [True, False])
def test_builds_cannot_reach_each_other_on_the_network_of_the_cache(block):
    with (
        make_cache(block_home_network=block) as runner,
        make_build(runner, packages=True) as listener,
        make_build(runner, packages=True) as other,
    ):
        listener.start(LISTEN)
        next(runner.output(listener.id, 1))
        helper = docker.from_env(timeout=300).api.inspect_container(
            f"localmason-build-{listener.id}-net-{CACHE}"
        )
        joined = helper["NetworkSettings"]["Networks"][f"localmason-packages-{CACHE}"]
        address = joined["IPAddress"]
        assert any(ip_address(address) in ip_network(net) for net in runner.network().subnets)
        assert connect(listener, (address, 8000), step=2) == ["connected"]
        found = connect(other, (address, 8000), (PACKAGES_HOST, 8101))
        assert found == [REFUSED if block else "refused: timed out", "connected"]


LISTEN_IF_FREE = """
import socket, time
try:
    server = socket.create_server(("{}", 8101))
    print("listens", flush=True)
except OSError as error:
    print(error, flush=True)
time.sleep(600)
"""


@pytest.mark.parametrize("block", [True, False])
def test_a_build_with_the_cache_does_not_reach_this_machine_on_its_ports(block):
    """This machine has an address on the network of the cache too. Without the block it is reached,
    so it is the rules that refuse it."""
    with make_cache(block_home_network=block) as runner:
        api = docker.from_env(timeout=300).api
        network = api.inspect_network(f"localmason-packages-{CACHE}")
        host = network["IPAM"]["Config"][0]["Gateway"].partition("/")[0]
        with make_listener("host", "host", LISTEN_IF_FREE.format(host)) as said:
            if said != "listens":
                pytest.skip(f"cannot listen on port 8101 of this machine: {said}")
            with make_build(runner, packages=True) as build:
                found = connect(build, (host, 8101), (PACKAGES_HOST, 8101))
                assert found == [REFUSED if block else "connected", "connected"]


def nobody_has(name: str) -> None:
    """Skip the test if a real server on this machine has the name, or could want it."""
    client = docker.from_env(timeout=300)
    for container in client.containers.list(all=True, ignore_removed=True):
        labels = container.labels
        ours = container.name.endswith("-dev") or "localmason.role" in labels
        is_server = labels.get("localmason.image") == "server" and not ours
        if container.name == name or is_server:
            pytest.skip(f"the container {container.name} is here, so {name} may be a real one")


# Only one container can have the old name, so one worker takes all tests that make it.
WITH_OLD_NAME = pytest.param(
    True, id="beside the old name", marks=pytest.mark.xdist_group("old name")
)


@pytest.mark.parametrize("old_name", [pytest.param(False, id="alone"), WITH_OLD_NAME])
@pytest.mark.parametrize("block", [True, False])
def test_builds_find_the_cache_on_a_network_with_names(block, old_name, request):
    """On a network that somebody made, Docker knows each container by its name. There the cache
    must not be found, as builds can reach it only on its own network."""
    taken = "localmason-packages"
    if old_name:
        # Otherwise the other test that makes it could be running, and this one would be skipped.
        alone = "PYTEST_XDIST_WORKER" not in os.environ
        assert alone or request.config.option.loadgroup, "run pytest -n with --dist loadgroup"
        nobody_has(taken)
    closed = {"com.docker.network.bridge.enable_icc": "false"}
    with (
        make_network(BUILDS, closed),
        make_container(taken, BUILDS, LISTEN) if old_name else nullcontext(),
        make_cache(BUILDS, block_home_network=block) as runner,
        make_build(runner, packages=True) as build,
    ):
        code = f"import socket; print(socket.gethostbyname({PACKAGES_HOST!r}))"
        address = ip_address(build.succeed(code).strip())
        api = docker.from_env(timeout=300).api
        network = api.inspect_network(f"localmason-packages-{CACHE}")
        assert address in ip_network(network["IPAM"]["Config"][0]["Subnet"])
        found = connect(build, (PACKAGES_HOST, 8101), ("pypi.org", 443), step=2)
        assert found == ["connected", "connected"]


@contextmanager
def make_image(*names: str, label: str | None = None) -> Iterator[str]:
    """The ID of an empty image with these names, each of which tells that it is of a test."""
    api = docker.from_env(timeout=300).api
    assert names and all("localmason-test-" in name for name in names)
    first, _, tag = names[0].partition(":")
    changes = [f"LABEL localmason.test={names[0]}"]
    if label:
        changes.append(f"LABEL localmason.image={label}")
    api.import_image_from_data(bytes(10240), repository=first, tag=tag, changes=changes)
    image_id = api.inspect_image(names[0])["Id"]
    try:
        for name in names[1:]:
            repository, _, tag = name.partition(":")
            api.tag(image_id, repository, tag)
        yield image_id
    finally:
        for name in names:
            with suppress(NotFound):
                if api.inspect_image(name)["Id"] == image_id:
                    api.remove_image(name)


def found_image(runner: DockerRunner, image_id: str) -> Image | None:
    return next((image for image in runner.images().images if image.id == image_id), None)


@pytest.fixture
def alone(monkeypatch):
    """As if no other server were on this machine, where there is likely to be one. These tests
    only delete images that they have made."""
    monkeypatch.setattr(DockerRunner, "_is_not_alone", lambda *args: False)
    return make_runner()


def test_what_docker_tells_of_images():
    name = f"localmason-test-{FIRST_ID}"
    began = datetime.now(UTC) - timedelta(minutes=1)
    runner = make_runner()
    with make_image(f"{name}:1", f"{name}:2", label="build") as image_id:
        image = found_image(runner, image_id)
        assert sorted(image.names) == [f"{name}:1", f"{name}:2"]
        assert (image.kind, image.used) == ("build", False) and image.size >= 0
        assert began < image.created_at < datetime.now(UTC) + timedelta(minutes=1)
        found = runner.images()
        assert found.own == SERVER_IMAGE
        assert SERVER_IMAGE in [image.id for image in found.images]
    with make_image(f"{name}:3") as image_id:  # by its name alone
        assert found_image(runner, image_id).kind is None
    with make_image(f"not-{name}:1") as image_id:  # as if it were somebody else's
        assert found_image(runner, image_id) is None


def test_an_image_with_two_names_is_deleted(alone):
    name = f"localmason-test-{FIRST_ID}"
    with (
        make_image(f"{name}-old:1", f"{name}-old:2", label="build") as old,
        make_image(f"{name}-new:1", label="build") as new,
    ):
        alone.delete_image(old)
        assert found_image(alone, old) is None and found_image(alone, new)
        with pytest.raises(KeyError):
            alone.delete_image(old)


def test_an_image_of_a_stopped_container_stays(alone, monkeypatch):
    name = f"localmason-test-{FIRST_ID}"
    api = docker.from_env(timeout=300).api
    with make_image(f"{name}:1", label="build") as image_id:
        container = api.create_container(image_id, command=["none"], name=name)["Id"]
        try:
            assert found_image(alone, image_id).used
            with pytest.raises(ImageKept, match="^a container uses it$"):
                alone.delete_image(image_id)
            # Docker itself refuses as well, should that ever be overlooked.
            monkeypatch.setattr(runner_module, "kept_because", lambda *args: {image_id: None})
            with pytest.raises(ImageKept, match="^Docker refuses to delete it: "):
                alone.delete_image(image_id)
            assert found_image(alone, image_id).names == (f"{name}:1",)
        finally:
            api.remove_container(container, v=True)

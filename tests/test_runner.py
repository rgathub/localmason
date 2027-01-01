"""DockerRunner is tested with the real Docker SDK against a stand-in daemon on 127.0.0.1.

No test here reaches a Docker daemon: DOCKER_HOST always points at the stand-in or at a
closed port. What only a real daemon can show is in tests/docker/.
"""

import gc
import json
import logging
import re
import runpy
import socket
import struct
import subprocess
import sys
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import docker
import pytest

from localmason.server import runner
from localmason.server.config import GIB, MIB, Config, Project
from localmason.server.runner import (
    BuildNetwork,
    DockerRunner,
    RunnerError,
    StepResult,
    container_options,
)

HOST = "/srv/localmason"
IMAGE = "sha256:" + "a" * 64
IMAGE_PATH = "/opt/tool/bin:/usr/local/bin:/usr/bin:/bin"
NEVER = "0001-01-01T00:00:00Z"  # Docker's date for a container that has not finished
SWAP_WARNING = "Your kernel does not support swap limit capabilities. Limited without swap."


def config(instance=""):
    return Config(
        instance=instance,
        data_dir=Path("/data"),
        host_data_dir=HOST,
        network="builds",
        build_cpus=13,
        build_memory=30 * GIB,
        server_cpus=1,
        server_memory=2 * GIB,
        max_running=2,
        min_free_disk=50 * GIB,
        workspace_limit=20 * GIB,
        cache_limit=20 * GIB,
        log_cap=200 * MIB,
        upload_limit=500 * MIB,
        unpacked_limit=2 * GIB,
        keep_days=30,
        projects={},
    )


PROJECT = Project(
    name="example",
    image=IMAGE,
    github=None,
    setup=(),
    env={"CI": "1"},
    cpus=6.5,
    memory=15 * GIB,
    timeout=1800,
    version="v",
)


def options(command=("python", "-V"), project=PROJECT, instance="", build_id=7, step=1):
    return container_options(config(instance), project, build_id, step, command)


# What a container is allowed


def test_limits_and_isolation():
    o = options()
    assert o["nano_cpus"] == 6_500_000_000
    assert o["mem_limit"] == o["memswap_limit"] == 15 * GIB
    assert o["pids_limit"] == 2048 and o["shm_size"] == GIB and o["cpu_shares"] == 256
    assert o["user"] == "64000:64000" and o["cap_drop"] == ["ALL"]
    assert o["security_opt"] == ["no-new-privileges"] and o["read_only"] and o["init"]
    assert o["tmpfs"] == {"/tmp": "size=2g,mode=1777,exec"}
    assert {(m["Source"], m["Target"]) for m in o["mounts"]} == {
        (f"{HOST}/workspaces/7", "/work"),
        (f"{HOST}/cache/example", "/cache"),
    }
    assert all(m["Type"] == "bind" for m in o["mounts"])  # which Docker does not create
    assert o["entrypoint"] == ["python"] and o["command"] == ["-V"]
    assert not o.get("privileged") and "restart_policy" not in o
    assert o["image"] == IMAGE and o["network_mode"] == "builds" and o["working_dir"] == "/work/src"
    assert o["healthcheck"] == {"test": ["NONE"]}
    assert o["log_config"] == {"type": "json-file", "config": {"max-size": "500m", "max-file": "1"}}
    assert o["use_config_proxy"] is False  # or the SDK adds variables of the server's own


def test_nothing_else_is_asked_of_docker():
    assert set(options()) == {
        "image", "name", "labels", "entrypoint", "command", "working_dir", "environment",
        "user", "nano_cpus", "cpu_shares", "mem_limit", "memswap_limit", "pids_limit",
        "shm_size", "cap_drop", "security_opt", "read_only", "init", "tmpfs", "mounts",
        "network_mode", "healthcheck", "log_config", "use_config_proxy",
    }  # fmt: skip


def test_the_environment_holds_only_what_a_build_is_given(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "not-for-builds")
    env = options()["environment"]
    assert env == {
        "CI": "1",
        "HOME": "/work/home",
        "PATH": "/work/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "PIP_CACHE_DIR": "/cache/pip",
        "npm_config_cache": "/cache/npm",
        "UV_CACHE_DIR": "/cache/uv",
    }


@pytest.mark.parametrize(
    "name", ["HOME", "PATH", "PIP_CACHE_DIR", "UV_CACHE_DIR", "npm_config_cache",
             "NPM_CONFIG_CACHE"],
)  # fmt: skip
def test_a_project_may_not_replace_what_the_runner_sets(name):
    with pytest.raises(RunnerError, match=f"project example: .*may not set {name}"):
        options(project=replace(PROJECT, env={name: "/elsewhere"}))


@pytest.mark.parametrize(
    "change",
    [{"cpus": 0}, {"cpus": 0.0099}, {"cpus": -1}, {"cpus": float("nan")}, {"memory": 0},
     {"memory": -1}],
)  # fmt: skip
def test_a_limit_that_docker_would_read_as_none_is_refused(change):
    with pytest.raises(RunnerError, match="project example: .*at least 0.01 CPUs and some memory"):
        options(project=replace(PROJECT, **change))


def test_the_smallest_cpu_limit():
    assert options(project=replace(PROJECT, cpus=0.01))["nano_cpus"] == 10_000_000


@pytest.mark.parametrize("command", [[], [""]])
def test_a_command_must_name_a_program(command):
    with pytest.raises(RunnerError, match="no program"):
        options(command)


@pytest.mark.parametrize(
    ("instance", "name"), [("", "localmason-build-7-2"), ("dev", "localmason-build-7-2-dev")]
)
def test_name_and_labels(instance, name):
    o = options(instance=instance, step=2)
    assert o["name"] == name
    assert o["labels"] == {
        "localmason.instance": instance,
        "localmason.build": "7",
        "localmason.step": "2",
    }


# A stand-in for the Docker daemon


MARKED = "can not get logs from container which is dead or marked for removal"


class Daemon:
    """The few calls that DockerRunner makes, answered as Docker does."""

    def __init__(self):
        self.containers = {}  # by ID
        self.requests = []  # (method, path, query, body)
        self.delay = {}  # seconds, by the last part of the path
        self.errors = {}  # (status, message), by the last part of the path
        self.stop_errors = {}  # the same, by container ID
        self.image = {"Id": IMAGE, "Config": {"Env": [f"PATH={IMAGE_PATH}"], "Volumes": None}}
        self.logs_refused = None  # a message
        self.after_refusal = lambda: None
        self.logs = []  # what each successive request for the logs gets, as lists of chunks
        self.after_logs = lambda container: None
        self.before_inspect = lambda container: None
        self.inspect_error = None  # (status, message)
        self.drop_create_reply = False
        self.name_taken = lambda: None
        self.networks = {}  # by name, as Docker describes them
        self._next = 0

    def add(self, name, labels, status="exited", exit_code=0, oom=False, finished=NEVER):
        self._next += 1
        container_id = f"{self._next:064x}"
        state = {
            "Status": status,
            "ExitCode": exit_code,
            "OOMKilled": oom,
            "FinishedAt": finished,
        }
        self.containers[container_id] = {
            "Id": container_id,
            "Name": "/" + name,
            "Config": {"Labels": labels, "Tty": False},
            "State": state,
        }
        return container_id

    def ours(self, instance, build_id, step, **state):
        o = options(instance=instance, build_id=build_id, step=step)
        return self.add(o["name"], o["labels"], **state)

    def calls(self, method, ending):
        return [r for r in self.requests if r[0] == method and r[1].endswith(ending)]

    def matching(self, filters):
        def wanted(labels):
            for item in filters.get("label", []):
                key, equals, value = item.partition("=")
                if key not in labels or (equals and labels[key] != value):
                    return False
            return True

        return [c for c in self.containers.values() if wanted(c["Config"]["Labels"])]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, status, data=None):
        body = b"" if data is None else json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_request(self):
        daemon = self.server.daemon
        url = urlsplit(self.path)
        path = re.sub(r"^/v[\d.]+", "", unquote(url.path))
        query = {name: values[0] for name, values in parse_qs(url.query).items()}
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        daemon.requests.append((self.command, path, query, body))
        last = path.rsplit("/", 1)[-1]
        time.sleep(daemon.delay.get(last, 0))
        if last in daemon.errors:
            status, message = daemon.errors[last]
            return self.reply(status, {"message": message})

        if path == "/version":
            return self.reply(200, {"ApiVersion": "1.47"})
        if path == "/_ping":
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            return self.wfile.write(b"OK")
        if path.startswith("/images/"):
            if daemon.image is None:
                return self.reply(404, {"message": f"No such image: {IMAGE}"})
            return self.reply(200, daemon.image)
        if path.startswith("/networks/"):
            name = path.removeprefix("/networks/")
            if name not in daemon.networks:
                return self.reply(404, {"message": f"network {name} not found"})
            return self.reply(200, daemon.networks[name])
        if path == "/containers/create":
            names = {c["Name"] for c in daemon.containers.values()}
            if "/" + query["name"] in names:
                daemon.name_taken()
                return self.reply(409, {"message": "Conflict. The name is already in use"})
            container_id = daemon.add(query["name"], body["Labels"], status="created")
            if daemon.drop_create_reply:
                self.close_connection = True
                return None
            return self.reply(201, {"Id": container_id, "Warnings": [SWAP_WARNING]})
        if path == "/containers/json":
            found = daemon.matching(json.loads(query.get("filters", "{}")))
            return self.reply(
                200,
                [
                    {"Id": c["Id"], "Labels": c["Config"]["Labels"], "State": c["State"]["Status"]}
                    for c in found
                ],
            )

        container_id, _, action = path.removeprefix("/containers/").partition("/")
        container = daemon.containers.get(container_id)
        if container is None:
            return self.reply(404, {"message": f"No such container: {container_id}"})
        if self.command == "DELETE":
            del daemon.containers[container_id]
            return self.reply(204)
        if action == "json":
            daemon.before_inspect(container)
            if daemon.inspect_error:
                status, message = daemon.inspect_error
                return self.reply(status, {"message": message})
            return self.reply(200, container)
        if action == "start":
            container["State"]["Status"] = "running"
            return self.reply(204)
        if action == "stop" and container_id in daemon.stop_errors:
            status, message = daemon.stop_errors[container_id]
            return self.reply(status, {"message": message})
        if action == "stop":
            container["State"].update(Status="exited", ExitCode=143)
            return self.reply(204)
        if action == "wait":
            if container["State"]["Status"] == "running":
                container["State"]["Status"] = "exited"
            return self.reply(200, {"StatusCode": container["State"]["ExitCode"]})
        if action == "logs" and (
            daemon.logs_refused or container["State"]["Status"] in ("dead", "removing")
        ):
            daemon.after_refusal()
            return self.reply(409, {"message": daemon.logs_refused or MARKED})
        if action == "logs":
            return self.send_logs(daemon, container)
        return self.reply(404, {"message": "unknown"})

    def send_logs(self, daemon, container):
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.docker.multiplexed-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for data in daemon.logs.pop(0) if daemon.logs else []:
            frame = struct.pack(">BxxxL", 1, len(data)) + data
            self.wfile.write(b"%x\r\n%s\r\n" % (len(frame), frame))
        daemon.after_logs(container)
        self.wfile.write(b"0\r\n\r\n")

    do_GET = do_POST = do_DELETE = handle_request


@pytest.fixture(autouse=True)
def no_real_docker(tmp_path, monkeypatch):
    for name in ("DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH", "DOCKER_CONTEXT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path / "docker-config"))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("DOCKER_HOST", "tcp://127.0.0.1:1")


@pytest.fixture
def daemon(monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.handle_error = lambda request, address: None  # a client that gave up waiting
    server.daemon = Daemon()
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
    thread.start()
    monkeypatch.setenv("DOCKER_HOST", f"tcp://127.0.0.1:{server.server_port}")
    yield server.daemon
    server.shutdown()
    server.server_close()
    thread.join()


def docker_runner(instance=""):
    return DockerRunner(config(instance))


# Starting


def test_start_creates_and_starts_the_container(daemon):
    docker_runner("dev").start(7, 1, PROJECT, ["python", "-V"])
    [(_, _, query, body)] = daemon.calls("POST", "/containers/create")
    assert query["name"] == "localmason-build-7-1-dev"
    assert body["Entrypoint"] == ["python"] and body["Cmd"] == ["-V"]
    assert body["User"] == "64000:64000" and body["Image"] == IMAGE
    assert body["Healthcheck"]["Test"] == ["NONE"]
    assert f"PATH=/work/venv/bin:{IMAGE_PATH}" in body["Env"]
    host = body["HostConfig"]
    assert host["NanoCpus"] == 6_500_000_000 and host["CpuShares"] == 256
    assert host["Memory"] == host["MemorySwap"] == 15 * GIB
    assert host["PidsLimit"] == 2048 and host["ShmSize"] == GIB and host["Init"]
    assert host["NetworkMode"] == "builds" and host["ReadonlyRootfs"]
    assert host["CapDrop"] == ["ALL"] and not host.get("Privileged")
    assert [(m["Type"], m["Source"], m["Target"]) for m in host["Mounts"]] == [
        ("bind", f"{HOST}/workspaces/7", "/work"),
        ("bind", f"{HOST}/cache/example", "/cache"),
    ]
    assert not host.get("Binds")
    assert host["SecurityOpt"] == ["no-new-privileges"]
    assert host["Tmpfs"] == {"/tmp": "size=2g,mode=1777,exec"}
    assert host["LogConfig"] == {
        "Type": "json-file",
        "Config": {"max-size": "500m", "max-file": "1"},
    }
    [container] = daemon.containers.values()
    assert container["State"]["Status"] == "running"


def test_a_warning_from_docker_is_logged_and_not_an_error(daemon, caplog):
    with caplog.at_level(logging.WARNING, logger=runner.__name__):
        docker_runner().start(7, 1, PROJECT, ["python"])
    [record] = caplog.records
    assert SWAP_WARNING in record.getMessage() and "build 7" in record.getMessage()


def test_a_missing_image_is_an_error_and_is_not_pulled(daemon):
    daemon.image = None
    with pytest.raises(RunnerError, match="project example: its image .* is not on this server"):
        docker_runner().start(7, 1, PROJECT, ["python"])
    assert not daemon.calls("POST", "/containers/create")
    assert not daemon.calls("POST", "/images/create")


def test_an_image_with_volumes_is_refused(daemon):
    daemon.image["Config"]["Volumes"] = {"/var/data": {}}
    with pytest.raises(RunnerError, match="project example: .*/var/data"):
        docker_runner().start(7, 1, PROJECT, ["python"])
    assert not daemon.containers


def test_what_cannot_be_allowed_is_refused_before_docker_is_asked(daemon):
    with pytest.raises(RunnerError, match="may not set PATH"):
        docker_runner().start(7, 1, replace(PROJECT, env={"PATH": "/x"}), ["python"])
    assert daemon.requests == []


def test_an_old_container_of_the_same_step_is_replaced(daemon):
    old = daemon.ours("dev", 7, 1)
    docker_runner("dev").start(7, 1, PROJECT, ["python"])
    assert old not in daemon.containers
    assert len(daemon.containers) == 1


@pytest.mark.parametrize(
    "labels",
    [
        {},
        {"localmason.instance": "", "localmason.build": "7", "localmason.step": "1"},
        {"localmason.instance": "dev", "localmason.build": "8", "localmason.step": "1"},
        {"localmason.instance": "dev", "localmason.build": "7", "localmason.step": "2"},
    ],
    ids=["unlabelled", "another instance", "another build", "another step"],
)
def test_a_name_taken_by_another_container_is_left_alone(daemon, labels):
    other = daemon.add("localmason-build-7-1-dev", labels)
    with pytest.raises(RunnerError, match="localmason-build-7-1-dev.* left alone"):
        docker_runner("dev").start(7, 1, PROJECT, ["python"])
    assert list(daemon.containers) == [other]
    assert not daemon.calls("DELETE", "")


def test_a_container_that_does_not_start_is_removed(daemon):
    daemon.errors["start"] = (500, "no such network")
    with pytest.raises(RunnerError, match="no such network"):
        docker_runner().start(7, 1, PROJECT, ["python"])
    assert not daemon.containers


def test_a_container_is_removed_if_the_reply_about_it_is_lost(daemon):
    daemon.drop_create_reply = True
    with pytest.raises(RunnerError, match="start step 1 of build 7"):
        docker_runner().start(7, 1, PROJECT, ["python"])
    assert not daemon.containers


@pytest.fixture
def removing(daemon):
    """An old container of the same step that Docker is still removing."""
    old = daemon.ours("dev", 7, 1, status="removing")
    daemon.errors[old] = (409, "removal of container is already in progress")
    return old


def test_the_name_of_an_old_container_is_waited_for(daemon, removing):
    refused = []

    def gone_after_two():
        refused.append(1)
        if len(refused) == 2:
            del daemon.containers[removing]

    daemon.name_taken = gone_after_two
    docker_runner("dev").start(7, 1, PROJECT, ["python"])
    [container] = daemon.containers.values()
    assert container["Id"] != removing and container["State"]["Status"] == "running"


def test_an_old_container_that_stays_is_named_as_such(daemon, removing, monkeypatch):
    monkeypatch.setattr(runner, "NAME_WAIT", 0.3)
    with pytest.raises(RunnerError, match="localmason-build-7-1-dev.* still being removed"):
        docker_runner("dev").start(7, 1, PROJECT, ["python"])
    assert list(daemon.containers) == [removing]


# Finding, stopping and removing only its own


@pytest.mark.parametrize(
    ("status", "found"),
    [
        ("running", "running"),
        ("paused", "running"),
        ("restarting", "running"),
        ("exited", "exited"),
        ("dead", "exited"),
        ("created", None),  # it never ran, so it has no result
        ("removing", None),
    ],
)
def test_find(daemon, status, found):
    daemon.ours("", 7, 1, status=status)
    assert docker_runner().find(7, 1) == found


def test_every_selection_is_by_instance_build_and_step(daemon):
    mine = daemon.ours("dev", 7, 1, status="running")
    second = daemon.ours("dev", 7, 2, status="running")
    others = [
        daemon.ours("", 7, 1, status="running"),
        daemon.ours("live", 7, 1, status="running"),
        daemon.ours("dev", 8, 1, status="running"),
        daemon.add("no-step", {"localmason.instance": "dev", "localmason.build": "7"}),
        daemon.add("localmason-build-9-1-dev", {}),
    ]
    dev = docker_runner("dev")
    assert dev.labelled() == {7, 8}
    assert dev.find(9, 1) is None
    dev.stop(7)
    assert {r[1].split("/")[2] for r in daemon.calls("POST", "/stop")} == {mine, second}
    dev.remove(7)
    assert list(daemon.containers) == others
    assert dev.labelled() == {8}


def test_an_unnamed_server_never_matches_a_named_one(daemon):
    daemon.ours("dev", 7, 1, status="running")
    unnamed = docker_runner()
    assert unnamed.labelled() == set() and unnamed.find(7, 1) is None
    unnamed.stop(7)
    unnamed.remove(7)
    assert len(daemon.containers) == 1
    assert not daemon.calls("POST", "/stop") and not daemon.calls("DELETE", "")


def test_stop_gives_ten_seconds_and_outlasts_them(daemon, monkeypatch):
    monkeypatch.setattr(runner, "CLIENT_TIMEOUT", 1)
    daemon.ours("", 7, 1, status="running")
    daemon.delay["stop"] = 2
    docker_runner().stop(7)
    [(_, _, query, _)] = daemon.calls("POST", "/stop")
    assert query["t"] == "10"


def test_remove_forces_and_takes_anonymous_volumes(daemon):
    daemon.ours("", 7, 1, status="running")
    docker_runner().remove(7)
    [(_, _, query, _)] = daemon.calls("DELETE", "")
    assert query["force"] == "True" and query["v"] == "True"


@pytest.mark.parametrize(
    ("call", "path"), [("stop", "stop"), ("remove", "{id}")], ids=["stop", "remove"]
)
def test_a_container_that_is_already_gone_is_not_an_error(daemon, call, path):
    container_id = daemon.ours("", 7, 1, status="running")
    daemon.errors[path.format(id=container_id)] = (404, "No such container")
    getattr(docker_runner(), call)(7)


@pytest.mark.parametrize("call", ["stop", "remove"])
def test_one_container_that_fails_does_not_keep_the_others(daemon, call):
    ids = [daemon.ours("", 7, step, status="running") for step in (1, 2, 3)]
    fail = daemon.errors if call == "remove" else daemon.stop_errors
    fail[ids[0]] = (500, "first trouble")
    fail[ids[1]] = (500, "second trouble")
    with pytest.raises(RunnerError, match="first trouble"):
        getattr(docker_runner(), call)(7)
    if call == "remove":
        assert list(daemon.containers) == ids[:2]
    else:
        states = [daemon.containers[i]["State"]["Status"] for i in ids]
        assert states == ["running", "running", "exited"]


# Results


FINISHED = "2026-12-31T10:20:30Z"


@pytest.mark.parametrize(("code", "oom"), [(0, False), (3, False), (137, True)])
def test_wait(daemon, code, oom):
    daemon.ours("", 7, 1, status="running", exit_code=code, oom=oom)
    assert docker_runner().wait(7, 1) == StepResult(code, oom)


def test_docker_may_tell_late_that_memory_ran_out(daemon):
    daemon.ours("", 7, 1, status="running", exit_code=137)
    asked = []

    def before_inspect(container):
        if container["State"]["Status"] == "exited":
            asked.append(container)
            container["State"]["OOMKilled"] = len(asked) > 2

    daemon.before_inspect = before_inspect
    assert docker_runner().wait(7, 1) == StepResult(137, True)


@pytest.mark.parametrize(("code", "again"), [(0, False), (1, False), (143, False), (137, True)])
def test_only_after_a_kill_is_docker_asked_again_about_memory(daemon, monkeypatch, code, again):
    monkeypatch.setattr(runner, "OOM_WAIT", 0.3)
    daemon.ours("", 7, 1, status="running", exit_code=code)
    assert docker_runner().wait(7, 1) == StepResult(code, False)
    inspections = daemon.calls("GET", "/json")
    assert (len([r for r in inspections if r[1] != "/containers/json"]) > 2) == again


def test_an_error_while_docker_is_asked_again_keeps_the_result(daemon):
    container_id = daemon.ours("", 7, 1, status="running", exit_code=137, finished=FINISHED)
    asked = []

    def before_inspect(container):
        if container["State"]["Status"] == "exited":
            asked.append(container)
        if len(asked) == 2:
            daemon.inspect_error = (500, "try again")

    daemon.before_inspect = before_inspect
    result = docker_runner().wait(7, 1)
    assert container_id in daemon.containers and len(asked) == 2
    assert (result.exit_code, result.oom) == (137, False)
    assert result.finished_at == datetime(2026, 12, 31, 10, 20, 30, 0, UTC)


def test_a_reason_that_is_known_at_once_needs_no_other_connection(daemon, monkeypatch):
    daemon.ours("", 7, 1, status="running", exit_code=137, oom=True)
    asked = docker_runner()
    asked._client()
    monkeypatch.setattr(runner.docker, "from_env", lambda **_: pytest.fail("connected again"))
    assert asked.wait(7, 1) == StepResult(137, True)


def test_a_slow_docker_is_asked_again_only_within_the_limit(daemon, monkeypatch):
    monkeypatch.setattr(runner, "OOM_WAIT", 0.5)
    daemon.ours("", 7, 1, status="running", exit_code=137)
    asked = []

    def before_inspect(container):
        if container["State"]["Status"] == "exited":
            asked.append(container)
            if len(asked) > 1:
                released.wait(10)

    released = threading.Event()
    daemon.before_inspect = before_inspect
    begin = time.monotonic()
    try:
        assert docker_runner().wait(7, 1) == StepResult(137, False)
        assert time.monotonic() - begin < 5
        assert len(asked) == 2
    finally:
        released.set()


def test_a_killed_container_that_goes_while_docker_is_asked_again_keeps_its_result(daemon):
    container_id = daemon.ours("", 7, 1, status="running", exit_code=137, finished=FINISHED)

    def before_inspect(container):
        if container["State"]["Status"] == "exited":
            daemon.containers.pop(container_id, None)

    daemon.before_inspect = before_inspect
    result = docker_runner().wait(7, 1)
    assert (result.exit_code, result.oom) == (137, False)
    assert result.finished_at == datetime(2026, 12, 31, 10, 20, 30, 0, UTC)


@pytest.mark.parametrize(
    ("said", "expected"),
    [
        ("2026-12-31T10:20:30.123456789Z", datetime(2026, 12, 31, 10, 20, 30, 123456, UTC)),
        ("2026-12-31T10:20:30.5Z", datetime(2026, 12, 31, 10, 20, 30, 500000, UTC)),
        ("2026-12-31T10:20:30Z", datetime(2026, 12, 31, 10, 20, 30, 0, UTC)),
        ("2026-12-31T12:20:30.123456789+02:00", datetime(2026, 12, 31, 10, 20, 30, 123456, UTC)),
        (NEVER, None),
    ],
)
def test_wait_tells_when_the_container_finished(daemon, said, expected):
    daemon.ours("", 7, 1, finished=said)
    assert docker_runner().wait(7, 1).finished_at == expected


def test_a_finish_time_that_makes_no_sense_is_an_error(daemon):
    daemon.ours("", 7, 1, finished="yesterday")
    with pytest.raises(RunnerError, match="yesterday"):
        docker_runner().wait(7, 1)


def test_wait_outlasts_the_clients_timeout(daemon, monkeypatch):
    monkeypatch.setattr(runner, "CLIENT_TIMEOUT", 1)
    daemon.ours("", 7, 1, status="running", exit_code=5)
    daemon.delay["wait"] = 2.5
    assert docker_runner().wait(7, 1).exit_code == 5


def test_a_container_that_never_started_has_no_result(daemon):
    daemon.ours("", 7, 1, status="created")  # Docker's wait answers 0 for it
    with pytest.raises(RunnerError, match="never started"):
        docker_runner().wait(7, 1)


@pytest.mark.parametrize("call", ["wait", "output"])
def test_no_container_to_read_is_an_error(daemon, call):
    daemon.ours("dev", 7, 1)
    with pytest.raises(RunnerError, match="no container for build 7 step 1"):
        result = getattr(docker_runner(), call)(7, 1)
        list(result)


# Output


def test_output_is_the_bytes_as_they_are(daemon):
    daemon.ours("", 7, 1)
    daemon.logs = [[b"one\n", b"\xff\xfe", b"no newline"]]
    assert list(docker_runner().output(7, 1)) == [b"one\n", b"\xff\xfe", b"no newline"]
    [(_, _, query, _)] = daemon.calls("GET", "/logs")
    assert query["follow"] == "1" and query["tail"] == "all"
    assert query["stdout"] == query["stderr"] == "1"


@pytest.mark.parametrize("before_exit", [[b"one\n"], [b"one\n", b"two\nthree\n"]])
def test_output_is_complete_if_the_container_exits_as_the_stream_ends(daemon, before_exit):
    """The end of the stream does not say whether the connection broke before the exit."""
    daemon.ours("", 7, 1, status="running")
    daemon.logs = [before_exit, [b"one\n", b"two\nthree\n"]]
    daemon.after_logs = lambda container: container["State"].update(Status="exited")
    assert b"".join(docker_runner().output(7, 1)) == b"one\ntwo\nthree\n"
    assert len(daemon.calls("GET", "/logs")) == 2


def test_output_goes_on_if_the_stream_ends_before_the_container(daemon):
    daemon.ours("", 7, 1, status="running")
    full = [b"one\n", b"two\n", b"three\n"]
    daemon.logs = [[b"one\n", b"tw"], full, full]
    seen = []

    def exit_on_second(container):
        seen.append(1)
        if len(seen) == 2:
            container["State"]["Status"] = "exited"

    daemon.after_logs = exit_on_second
    assert b"".join(docker_runner().output(7, 1)) == b"one\ntwo\nthree\n"


def test_output_ends_if_the_container_is_removed(daemon):
    daemon.ours("", 7, 1, status="running")
    daemon.logs = [[b"one\n"]]
    removed = threading.Event()
    daemon.after_logs = lambda container: removed.wait(5)
    output = docker_runner().output(7, 1)
    assert next(output) == b"one\n"
    daemon.containers.clear()
    removed.set()
    assert list(output) == []


@pytest.mark.parametrize("status", ["dead", "removing", "gone"])
def test_output_ends_if_the_container_is_being_removed_as_it_reconnects(daemon, status):
    daemon.ours("", 7, 1, status="running")
    daemon.logs = [[b"one\n"]]

    def remove(container):
        # Docker still says running when asked, and refuses the logs right after.
        daemon.logs_refused = MARKED
        daemon.after_refusal = lambda: (
            daemon.containers.clear()
            if status == "gone"
            else container["State"].update(Status=status)
        )

    daemon.after_logs = remove
    assert list(docker_runner().output(7, 1)) == [b"one\n"]
    assert len(daemon.calls("GET", "/logs")) == 2


def test_another_conflict_over_the_output_is_an_error(daemon):
    daemon.ours("", 7, 1, status="running")
    daemon.logs_refused = "some other conflict"
    with pytest.raises(RunnerError, match="some other conflict"):
        list(docker_runner().output(7, 1))


@pytest.mark.parametrize("ending", ["closed early", "read to the end"])
def test_output_leaves_nothing_to_fail_when_collected(daemon, monkeypatch, ending):
    """The SDK ties each reply into a reference cycle, so a reply left open is closed by the
    garbage collector. If that closes the reader first, closing the reply then raises "I/O
    operation on closed file". The order varies, so the test closes the reader first itself."""
    readers = []
    take_socket = docker.APIClient._get_raw_response_socket

    def keeping_the_reader(client, response):
        readers.append(response.raw._fp.fp)
        return take_socket(client, response)

    monkeypatch.setattr(docker.APIClient, "_get_raw_response_socket", keeping_the_reader)
    ignored = []
    monkeypatch.setattr(sys, "unraisablehook", lambda u: ignored.append(repr(u.exc_value)))
    daemon.ours("", 7, 1, status="running" if ending == "closed early" else "exited")
    daemon.logs = [[b"one\n"]]
    released = threading.Event()
    if ending == "closed early":
        daemon.after_logs = lambda container: released.wait(10)  # it is still running
    output = docker_runner().output(7, 1)
    assert next(output) == b"one\n"
    began = time.monotonic()
    if ending == "closed early":
        output.close()
    else:
        assert list(output) == []
    assert time.monotonic() - began < 5
    released.set()
    [reader] = readers
    reader.close()
    readers.clear()
    del output, reader  # the reader too would keep the cycle from being collected
    gc.collect()
    assert ignored == []


# The network of builds


ICC = "com.docker.network.bridge.enable_icc"


@pytest.mark.parametrize(
    ("options", "is_open"),
    [({}, True), (None, True), ({ICC: "true"}, True), ({ICC: "false"}, False)],
)
def test_whether_builds_can_reach_each_other(daemon, options, is_open):
    daemon.networks["builds"] = {
        "IPAM": {"Config": [{"Subnet": "172.30.0.0/16", "Gateway": "172.30.0.1"}]},
        "Options": options,
    }
    assert docker_runner().network() == BuildNetwork(("172.30.0.0/16",), is_open)


def test_a_network_with_two_subnets(daemon):
    daemon.networks["builds"] = {
        "IPAM": {"Config": [{"Subnet": "172.30.0.0/16"}, {"Subnet": "fd00:1::/64"}]},
        "Options": {ICC: "false"},
    }
    assert docker_runner().network().subnets == ("172.30.0.0/16", "fd00:1::/64")


@pytest.mark.parametrize("config", [None, []])
def test_a_network_without_subnets(daemon, config):
    daemon.networks["builds"] = {"IPAM": {"Config": config}, "Options": {}}
    assert docker_runner().network().subnets == ()


def test_a_missing_network(daemon):
    with pytest.raises(RunnerError, match="look at the network builds.*network builds not found"):
        docker_runner().network()


# Trouble with Docker


CALLS = {
    "start": lambda r: r.start(7, 1, PROJECT, ["python"]),
    "find": lambda r: r.find(7, 1),
    "output": lambda r: list(r.output(7, 1)),
    "wait": lambda r: r.wait(7, 1),
    "stop": lambda r: r.stop(7),
    "remove": lambda r: r.remove(7),
    "labelled": lambda r: r.labelled(),
    "network": lambda r: r.network(),
}


@pytest.mark.parametrize("call", CALLS)
def test_docker_cannot_be_reached(call, monkeypatch):
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))  # bound and not listening
        monkeypatch.setenv("DOCKER_HOST", f"tcp://127.0.0.1:{closed.getsockname()[1]}")
        with pytest.raises(RunnerError, match="Docker"):
            CALLS[call](docker_runner())


@pytest.mark.parametrize("call", CALLS)
def test_an_error_from_docker_is_a_runner_error(daemon, call):
    daemon.ours("", 7, 1, status="running")
    daemon.errors["json"] = (500, "the daemon is unwell")  # lists and inspections
    daemon.errors["builds"] = daemon.errors["json"]  # the network
    with pytest.raises(RunnerError, match="the daemon is unwell"):
        CALLS[call](docker_runner())


def test_a_silent_daemon_is_a_runner_error(daemon, monkeypatch):
    monkeypatch.setattr(runner, "CLIENT_TIMEOUT", 0.5)
    daemon.delay["json"] = 1.5
    with pytest.raises(RunnerError, match="Docker"):
        docker_runner().labelled()


def test_healthy(daemon):
    assert docker_runner().healthy()
    daemon.errors["_ping"] = (500, "unwell")
    assert not docker_runner().healthy()


def test_health_does_not_wait_for_another_connection(daemon):
    """The first connection can hold its lock for minutes while Docker hangs."""
    made, answers = docker_runner(), []
    asking = threading.Thread(target=lambda: answers.append(made.healthy()))
    with made._connecting:
        asking.start()
        asking.join(10)
        assert answers == [True]


@pytest.mark.parametrize("call", ["version", "_ping"])
def test_a_daemon_that_hangs_is_not_healthy(daemon, monkeypatch, call):
    monkeypatch.setattr(runner, "HEALTH_TIMEOUT", 0.2)
    daemon.delay[call] = 4
    began = time.monotonic()
    assert not docker_runner().healthy()
    assert time.monotonic() - began < 3.5


def test_not_healthy_without_docker():
    assert not docker_runner().healthy()


def test_the_client_waits_at_least_five_minutes():
    assert runner.CLIENT_TIMEOUT >= 300


@pytest.mark.parametrize(("set_to", "first"), [(None, 900001), ("", 900001), ("910000", 910000)])
def test_the_docker_tests_can_be_given_their_first_build_id(monkeypatch, set_to, first):
    """So that several runs of them at once do not use the same build."""
    if set_to is None:
        monkeypatch.delenv("LOCALMASON_TEST_FIRST_ID", raising=False)
    else:
        monkeypatch.setenv("LOCALMASON_TEST_FIRST_ID", set_to)
    tests = runpy.run_path(str(Path(__file__).parent / "docker" / "test_runner_docker.py"))
    assert next(tests["BUILD_IDS"]) == first


def test_importing_and_making_a_runner_do_not_connect(daemon):
    code = "from localmason.server import runner; runner.DockerRunner(config=None)"
    subprocess.run([sys.executable, "-c", code], check=True)
    assert daemon.requests == []

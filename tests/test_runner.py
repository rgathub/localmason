"""DockerRunner is tested with the real Docker SDK against a stand-in daemon on 127.0.0.1.

No test here reaches a Docker daemon: DOCKER_HOST always points at the stand-in or at a
closed port. What only a real daemon can show is in tests/docker/.
"""

import gc
import ipaddress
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

from localmason.server import netrules, runner, storage
from localmason.server.config import GIB, MIB, PACKAGES_HOST, Config, Project
from localmason.server.runner import (
    BuildNetwork,
    DockerRunner,
    RunnerError,
    StepResult,
    container_options,
)
from localmason.server.signin import refused_from

HOST = "/srv/localmason"
IMAGE = "sha256:" + "a" * 64
SERVER_IMAGE = "sha256:" + "b" * 64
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
        self.images = []  # as Docker lists them
        self.built_on = {}  # what Docker says instead of deleting an image, by its ID
        self.health = "healthy"  # of the package cache, once it runs
        self.rules_exit = 0  # the exit code of a container that sets rules
        self.wait_breaks = None  # "lost" or "silent": what comes after the head of the reply
        self._next = 0

    def add(self, name, labels, status="exited", exit_code=0, oom=False, finished=NEVER):
        self._next += 1
        container_id = f"{self._next:064x}"
        state = {
            "Status": status,
            "ExitCode": exit_code,
            "OOMKilled": oom,
            "StartedAt": f"start {self._next}",
            "FinishedAt": finished,
        }
        self.containers[container_id] = {
            "Id": container_id,
            "Name": "/" + name,
            "Image": IMAGE,
            "Config": {"Labels": labels, "Tty": False},
            "State": state,
            "NetworkSettings": {"Networks": {}},
        }
        return container_id

    def ours(self, instance, build_id, step, **state):
        o = options(instance=instance, build_id=build_id, step=step)
        return self.add(o["name"], o["labels"], **state)

    def add_image(self, *names, kind=None, created=1, digests=()):
        """An image with these names, and with the label of LocalMason's if it has a kind."""
        image_id = f"sha256:{len(self.images) + 0xC00:064x}"
        self.images.append(
            {
                "Id": image_id,
                "RepoTags": list(names),
                "RepoDigests": list(digests),
                "Created": created,
                "Size": 1000,
                "Labels": {"localmason.image": kind} if kind else None,
            }
        )
        return image_id

    def image_of(self, reference):
        for image in self.images:
            if reference in (image["Id"], *image["RepoTags"]):
                return image
        return None

    def delete_image(self, reference):
        """What Docker does without force. Returns why it refuses, if so."""
        image = self.image_of(reference)
        names = image["RepoTags"]
        if reference in names and len(names) > 1:
            names.remove(reference)
            return None
        if len(names) > 1:
            return "conflict: unable to delete: image is referenced in multiple repositories"
        if image["Id"] in self.built_on:
            return self.built_on[image["Id"]]
        self.images.remove(image)
        return None

    def find(self, name):
        """A container by its name, its ID or the beginning of that, as Docker takes them."""
        for c in self.containers.values():
            if c["Name"] == "/" + name or c["Id"].startswith(name):
                return c
        return None

    def network(self, name):
        """A network by its name or its ID."""
        by_id = {each.get("Id"): each for each in self.networks.values()}
        return self.networks.get(name) or by_id.get(name)

    def add_network(self, name, subnets=("198.51.100.0/24",), labels=None, internal=True):
        self.networks[name] = {
            "Name": name,
            "Id": f"id-of-{name}",
            "Labels": labels or {},
            "Internal": internal,
            "IPAM": {
                "Config": [
                    {"Subnet": subnet, "Gateway": str(ipaddress.ip_network(subnet)[1])}
                    for subnet in subnets
                ]
            },
            "Options": {},
        }
        return self.networks[name]

    def role(self, role):
        """The containers with a role in a build's network."""
        return self.matching({"label": [f"localmason.role={role}"]})

    def created(self, part=""):
        """What was asked for each new container whose name has this in it, in order."""
        made = self.calls("POST", "/containers/create")
        return [(query["name"], body) for _, _, query, body in made if part in query["name"]]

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
        if path == "/images/json":
            return self.reply(200, daemon.images)
        if path.startswith("/images/") and (self.command == "DELETE" or daemon.images):
            reference = path.removeprefix("/images/").removesuffix("/json")
            if daemon.image_of(reference) is None:
                return self.reply(404, {"message": f"No such image: {reference}"})
            if self.command == "GET":
                return self.reply(200, daemon.image_of(reference))
            if refusal := daemon.delete_image(reference):
                return self.reply(409, {"message": refusal})
            return self.reply(200, [])
        if path.startswith("/images/"):
            if daemon.image is None:
                return self.reply(404, {"message": f"No such image: {IMAGE}"})
            return self.reply(200, daemon.image)
        if path.startswith("/networks/"):
            return self.answer_network(daemon, path.removeprefix("/networks/"), body)
        if path == "/containers/create":
            names = {c["Name"] for c in daemon.containers.values()}
            if "/" + query["name"] in names:
                daemon.name_taken()
                return self.reply(409, {"message": "Conflict. The name is already in use"})
            container_id = daemon.add(query["name"], body["Labels"], status="created")
            if body["Labels"].get("localmason.role") == "rules":
                daemon.containers[container_id]["State"]["ExitCode"] = daemon.rules_exit
            if daemon.drop_create_reply:
                self.close_connection = True
                return None
            return self.reply(201, {"Id": container_id, "Warnings": [SWAP_WARNING]})
        if path == "/containers/json":
            found = daemon.matching(json.loads(query.get("filters", "{}")))
            return self.reply(
                200,
                [
                    {
                        "Id": c["Id"],
                        "Labels": c["Config"]["Labels"],
                        "State": c["State"]["Status"],
                        "ImageID": c["Image"],
                        "Image": c["Image"],
                        "Command": c.get("Command", "sleep infinity"),
                        "Mounts": c.get("Mounts", []),
                    }
                    for c in found
                ],
            )

        container_id, _, action = path.removeprefix("/containers/").partition("/")
        container = daemon.find(container_id)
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
            if container["Config"]["Labels"].get("localmason.role") == "packages":
                container["State"]["Health"] = {"Status": daemon.health}
            return self.reply(204)
        if action == "stop" and container_id in daemon.stop_errors:
            status, message = daemon.stop_errors[container_id]
            return self.reply(status, {"message": message})
        if action == "stop":
            container["State"].update(Status="exited", ExitCode=143)
            return self.reply(204)
        if action == "wait" and daemon.wait_breaks:
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.flush()
            time.sleep(2 if daemon.wait_breaks == "silent" else 0)
            self.close_connection = True
            return None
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

    def answer_network(self, daemon, path, body):
        if path == "create":
            name = body["Name"]
            if name in daemon.networks:
                return self.reply(409, {"message": f"network with name {name} already exists"})
            made = daemon.add_network(name, labels=body["Labels"], internal=body["Internal"])
            return self.reply(201, {"Id": made["Id"]})
        name, _, action = path.partition("/")
        network = daemon.network(name)
        if network is None:
            return self.reply(404, {"message": f"network {name} not found"})
        if action == "connect":
            joined = daemon.find(body["Container"])["NetworkSettings"]["Networks"]
            joined[network["Name"]] = body["EndpointConfig"]
            return self.reply(200)
        if self.command == "DELETE":
            del daemon.networks[network["Name"]]
            return self.reply(204)
        return self.reply(200, network)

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


def docker_runner(instance="", **settings):
    """Without the block of the home network, which has tests of its own."""
    return DockerRunner(replace(config(instance), **{"block_home_network": False, **settings}))


def blocking_runner(instance="", **settings):
    settings = {"server_image": SERVER_IMAGE, "block_home_network": True, **settings}
    return docker_runner(instance, **settings)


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


# The home network


def test_steps_join_the_helpers_network(daemon):
    made = blocking_runner("dev")
    made.start(7, 1, PROJECT, ["python", "-V"])
    made.start(7, 2, PROJECT, ["python", "-V"])
    [helper] = daemon.role("network")
    assert helper["Name"] == "/localmason-build-7-net-dev"
    assert helper["State"]["Status"] == "running"
    [(_, first), (_, second)] = [daemon.created(f"-7-{step}-dev")[0] for step in (1, 2)]
    for step in (first, second):
        assert step["HostConfig"]["NetworkMode"] == f"container:{helper['Id']}"
        # Docker refuses these together with the network of another container.
        assert not step.get("Hostname") and not step.get("ExposedPorts")
        assert not step["HostConfig"].get("PortBindings") and not step["HostConfig"].get("Links")
    assert [name for name, _ in daemon.created()] == [
        "localmason-build-7-net-dev",
        "localmason-build-7-rules-dev",
        "localmason-build-7-1-dev",
        "localmason-build-7-2-dev",
    ]


def test_each_build_has_a_helper_of_its_own(daemon):
    made = blocking_runner()
    made.start(7, 1, PROJECT, ["python"])
    made.start(8, 1, PROJECT, ["python"])
    helpers = [h["Id"] for h in daemon.role("network")]
    modes = [daemon.created(f"-{b}-1")[0][1]["HostConfig"]["NetworkMode"] for b in (7, 8)]
    assert len(set(helpers)) == 2 and modes == [f"container:{h}" for h in helpers]


def test_the_helper_has_no_rights(daemon):
    blocking_runner("dev").start(7, 1, PROJECT, ["python"])
    [(name, body)] = daemon.created("-net")
    assert name == "localmason-build-7-net-dev"
    assert body["Labels"] == {
        "localmason.instance": "dev",
        "localmason.build": "7",
        "localmason.role": "network",
    }
    assert body["Image"] == SERVER_IMAGE and body["User"] == "64000:64000"
    assert body["Entrypoint"] == ["sleep"] and body["Cmd"] == ["infinity"]
    assert body["Healthcheck"]["Test"] == ["NONE"]
    host = body["HostConfig"]
    assert host["CapDrop"] == ["ALL"] and not host.get("CapAdd") and not host.get("Privileged")
    assert host["SecurityOpt"] == ["no-new-privileges"] and host["ReadonlyRootfs"] and host["Init"]
    assert host["NanoCpus"] == 50_000_000 and host["CpuShares"] == 256
    assert host["Memory"] == host["MemorySwap"] == 32 * MIB and host["PidsLimit"] == 16
    assert host["NetworkMode"] == "builds"
    assert not host.get("RestartPolicy") and not host.get("Mounts") and not host.get("Binds")


def test_only_the_rules_container_may_change_the_network(daemon):
    blocking_runner("dev", allow=(("192.0.2.5", 5432),)).start(7, 1, PROJECT, ["python"])
    with_rights = {n: b["HostConfig"].get("CapAdd") for n, b in daemon.created()}
    assert with_rights == {
        "localmason-build-7-net-dev": None,
        "localmason-build-7-rules-dev": ["NET_ADMIN"],
        "localmason-build-7-1-dev": None,
    }
    [(_, body)] = daemon.created("-rules")
    assert body["Labels"] == {
        "localmason.instance": "dev",
        "localmason.build": "7",
        "localmason.role": "rules",
    }
    assert body["Image"] == SERVER_IMAGE and body["User"] == "0:0"
    [*command, plan] = body["Entrypoint"] + body["Cmd"]
    assert command == ["python", "-m", "localmason.server.netrules"]
    assert netrules.Plan.from_json(plan) == netrules.Plan(True, (), (), (), (("192.0.2.5", 5432),))
    host = body["HostConfig"]
    [helper] = daemon.role("network")
    assert host["NetworkMode"] == f"container:{helper['Id']}"
    assert host["CapDrop"] == ["ALL"] and not host.get("Privileged")
    assert host["SecurityOpt"] == ["no-new-privileges"] and host["ReadonlyRootfs"]
    assert host["Tmpfs"] == {"/tmp": "size=1m", "/run": "size=1m"}
    assert host["Memory"] == host["MemorySwap"] == 128 * MIB and host["NanoCpus"] == 500_000_000
    assert not host.get("Mounts") and not host.get("Binds")
    assert daemon.role("rules") == []  # it is removed once it is done


def test_rules_are_set_once_for_each_helper(daemon):
    made = blocking_runner()
    for step in 1, 2, 3:
        made.start(7, step, PROJECT, ["python"])
        made.remove_before(7, step)
    assert len(daemon.created("-net")) == len(daemon.created("-rules")) == 1


def test_rules_are_set_again_after_a_restart_of_the_server(daemon):
    """The former server may have ended before it set them."""
    blocking_runner().start(7, 1, PROJECT, ["python"])
    [helper] = daemon.role("network")
    blocking_runner().start(7, 2, PROJECT, ["python"])
    assert daemon.role("network") == [helper]
    assert len(daemon.created("-net")) == 1 and len(daemon.created("-rules")) == 2


def test_what_sets_the_rules_is_replaced_after_a_restart_of_the_server(daemon):
    blocking_runner().start(7, 1, PROJECT, ["python"])
    [(name, body)] = daemon.created("-rules")
    old = daemon.add(name, body["Labels"], status="running")
    blocking_runner().start(7, 2, PROJECT, ["python"])
    assert old not in daemon.containers and len(daemon.created("-rules")) == 2


def test_rules_are_set_again_if_somebody_restarted_the_helper(daemon):
    """It has the same ID and a new network."""
    made = blocking_runner()
    made.start(7, 1, PROJECT, ["python"])
    [helper] = daemon.role("network")
    helper["State"]["StartedAt"] = "later"
    made.start(7, 2, PROJECT, ["python"])
    assert len(daemon.created("-rules")) == 2


@pytest.mark.parametrize("step", [1, 2])
def test_a_step_does_not_go_on_if_its_helper_was_restarted_meanwhile(daemon, step):
    """It may be in the new network, which has no rules."""
    made = blocking_runner()
    if step == 2:
        made.start(7, 1, PROJECT, ["python"])

    def restart(container):
        steps = daemon.matching({"label": [f"localmason.step={step}"]})
        runs = any(each["State"]["Status"] == "running" for each in steps)
        if runs and container in daemon.role("network"):
            container["State"]["StartedAt"] = "later"

    daemon.before_inspect = restart
    with pytest.raises(RunnerError, match="network of build 7 was restarted"):
        made.start(7, step, PROJECT, ["python"])
    assert len(daemon.created(f"-7-{step}")) == 1 and made.find(7, step) is None


class Stop(Exception):
    pass


@pytest.mark.parametrize("make", [docker_runner, blocking_runner])
def test_a_build_that_is_to_stop_gets_no_step(daemon, make):
    """Setting the rules takes seconds, in which it may have been cancelled."""
    made, roles = make(), []

    def check():
        roles.extend(name for name, _ in daemon.created())
        raise Stop

    with pytest.raises(Stop):
        made.start(7, 1, PROJECT, ["python"], check=check)
    helpers = ["localmason-build-7-net", "localmason-build-7-rules"]
    assert roles == (helpers if make is blocking_runner else [])
    assert made.find(7, 1) is None and daemon.created("-7-1") == []
    made.remove(7)
    assert daemon.containers == {}


@pytest.mark.parametrize("status", ["exited", "created", "paused", "restarting", "dead"])
def test_a_stopped_helper_is_replaced(daemon, status):
    made = blocking_runner()
    made.start(7, 1, PROJECT, ["python"])
    [old] = daemon.role("network")
    old["State"]["Status"] = status
    made.start(7, 2, PROJECT, ["python"])
    [new] = daemon.role("network")
    assert new["Id"] != old["Id"] and len(daemon.created("-rules")) == 2
    [(_, step)] = daemon.created("-7-2")
    assert step["HostConfig"]["NetworkMode"] == f"container:{new['Id']}"


def test_no_step_starts_if_the_rules_fail(daemon):
    daemon.rules_exit = 1
    daemon.logs = [[b"a warning\n", b"cannot set the network rules: no iptables\n"]]
    with pytest.raises(RunnerError, match=r"build 7.*: cannot set the network rules: no iptables$"):
        blocking_runner().start(7, 1, PROJECT, ["python"])
    assert daemon.containers == {} and daemon.created("-7-1") == []


def test_rules_that_fail_without_a_word(daemon):
    daemon.rules_exit = 137
    with pytest.raises(RunnerError, match="exit code 137"):
        blocking_runner().start(7, 1, PROJECT, ["python"])
    assert daemon.containers == {}


def test_no_step_starts_if_the_rules_take_too_long(daemon, monkeypatch):
    monkeypatch.setattr(runner, "RULES_TIMEOUT", 0.3)
    daemon.delay["wait"] = 2
    with pytest.raises(RunnerError, match="network rules of build 7 were not set within 0.3 s"):
        blocking_runner().start(7, 1, PROJECT, ["python"])
    assert daemon.containers == {} and daemon.created("-7-1") == []


@pytest.mark.parametrize(
    ("breaks", "message"),
    [
        ("silent", "network rules of build 7 were not set within 0.3 s"),  # Docker's own way
        ("lost", "connection to Docker was lost while the network rules of build 7 were being set"),
    ],
)
def test_no_step_starts_if_docker_does_not_say_how_the_rules_went(
    daemon, monkeypatch, breaks, message
):
    monkeypatch.setattr(runner, "RULES_TIMEOUT", 0.3)
    daemon.wait_breaks = breaks
    with pytest.raises(RunnerError, match=message):
        blocking_runner().start(7, 1, PROJECT, ["python"])
    assert daemon.containers == {} and daemon.created("-7-1") == []


def test_a_rules_container_that_cannot_be_removed_holds_up_nothing(daemon, caplog):
    """Its rules are set, and it goes with the build."""
    made = blocking_runner()
    rules = f"{2:064x}"  # the second container that is made
    daemon.errors[rules] = (500, "the disk is slow")
    made.start(7, 1, PROJECT, ["python"])
    assert made.find(7, 1) == "running"
    assert [c["Id"] for c in daemon.role("rules")] == [rules]
    assert any("build 7" in m and "the disk is slow" in m for m in caplog.messages)
    daemon.errors.clear()
    made.remove(7)
    assert daemon.containers == {}


def test_no_step_starts_if_the_helper_does_not(daemon):
    daemon.errors["start"] = (500, "no such network")
    with pytest.raises(RunnerError, match="no such network"):
        blocking_runner().start(7, 1, PROJECT, ["python"])
    assert daemon.containers == {} and len(daemon.created()) == 1


def test_a_helper_is_removed_if_the_reply_about_it_is_lost(daemon):
    daemon.drop_create_reply = True
    with pytest.raises(RunnerError, match="start step 1 of build 7"):
        blocking_runner().start(7, 1, PROJECT, ["python"])
    assert daemon.containers == {}


def test_a_helpers_name_taken_by_another_container_is_left_alone(daemon):
    other = daemon.add("localmason-build-7-net", {})
    with pytest.raises(RunnerError, match="localmason-build-7-net.* left alone"):
        blocking_runner().start(7, 1, PROJECT, ["python"])
    assert list(daemon.containers) == [other]


def test_stop_leaves_the_helper(daemon):
    made = blocking_runner()
    made.start(7, 1, PROJECT, ["python"])
    made.stop(7)
    [helper] = daemon.role("network")
    assert helper["State"]["Status"] == "running"
    assert len(daemon.calls("POST", "/stop")) == 1 and made.find(7, 1) == "exited"


def test_remove_takes_the_helper_last(daemon):
    made = blocking_runner()
    made.start(7, 1, PROJECT, ["python"])
    made.start(7, 2, PROJECT, ["python"])
    made.start(8, 1, PROJECT, ["python"])
    [helper, _] = [h["Id"] for h in daemon.role("network")]
    steps = {i for i, c in daemon.containers.items() if "-build-7-" in c["Name"]} - {helper}
    rules = daemon.add("old-rules", {**daemon.created("-7-rules")[0][1]["Labels"]})
    before = len(daemon.calls("DELETE", ""))
    made.remove(7)
    *first, second_last, last = [
        r[1].removeprefix("/containers/") for r in daemon.calls("DELETE", "")[before:]
    ]
    assert set(first) == steps and (second_last, last) == (rules, helper)
    assert made.labelled() == {8}


def test_a_role_that_is_not_known_holds_up_nothing(daemon):
    made = blocking_runner()
    made.start(7, 1, PROJECT, ["python"])
    [helper] = daemon.role("network")
    daemon.add("new", {**helper["Config"]["Labels"], "localmason.role": "of a later version"})
    assert made.labelled() == {7}
    made.remove(7)
    assert daemon.containers == {}
    assert daemon.calls("DELETE", "")[-1][1].endswith(helper["Id"])


def test_a_helper_alone_is_labelled(daemon):
    """Or it would stay for ever if the server ended before the first step."""
    made = blocking_runner()
    made.start(7, 1, PROJECT, ["python"])
    for container in daemon.matching({"label": ["localmason.step"]}):
        del daemon.containers[container["Id"]]
    assert made.labelled() == {7} and made.find(7, 1) is None
    made.remove(7)
    assert daemon.containers == {} and made.labelled() == set()


def test_without_the_block_steps_are_on_the_network_itself(daemon):
    docker_runner().start(7, 1, PROJECT, ["python"])
    [(name, body)] = daemon.created()
    assert name == "localmason-build-7-1" and body["HostConfig"]["NetworkMode"] == "builds"


def in_container(daemon, monkeypatch, hostname=None):
    """As if this ran in a container of the server's image, with the hostname that Docker gives."""
    own = daemon.add("localmason", {"localmason.image": "server"})
    daemon.containers[own]["Image"] = SERVER_IMAGE
    monkeypatch.setattr(runner.socket, "gethostname", lambda: hostname or own[:12])


def test_the_server_finds_its_own_image(daemon, monkeypatch):
    in_container(daemon, monkeypatch)
    made = blocking_runner(server_image=None)
    assert made.own_image() == SERVER_IMAGE
    asked = len(daemon.requests)
    assert made.own_image() == SERVER_IMAGE and len(daemon.requests) == asked


def test_the_configured_image_comes_first(daemon, monkeypatch):
    in_container(daemon, monkeypatch)
    assert blocking_runner(server_image=IMAGE).own_image() == IMAGE
    assert daemon.requests == []


# The second is the name of a container, which says nothing about who runs in it. The last is an ID
# that no container has.
@pytest.mark.parametrize("hostname", ["my-pc", "localmason", "0", "c" * 12])
def test_a_server_that_does_not_find_its_image_says_so(daemon, monkeypatch, hostname):
    in_container(daemon, monkeypatch, hostname)
    with pytest.raises(
        RunnerError,
        match="^cannot tell which image this server runs: set server_image in the configuration$",
    ):
        blocking_runner(server_image=None).start(7, 1, PROJECT, ["python"])
    assert daemon.created() == []


@pytest.mark.parametrize("labels", [{}, None, {"localmason.image": "build"}])
def test_the_image_of_another_container_is_not_taken(daemon, monkeypatch, labels):
    """A server that shares the network of another container has that one's hostname."""
    in_container(daemon, monkeypatch)
    [other] = daemon.containers.values()
    other["Config"]["Labels"] = labels
    with pytest.raises(RunnerError, match="set server_image in the configuration"):
        blocking_runner(server_image=None).own_image()


def test_builds_with_helpers_cannot_reach_each_other(daemon):
    """Whatever the network allows, as the rules let nothing in."""
    daemon.networks["builds"] = {"IPAM": {"Config": [{"Subnet": "172.30.0.0/16"}]}, "Options": {}}
    assert blocking_runner().network() == BuildNetwork(("172.30.0.0/16",), False)


# The package cache


CACHE = "localmason-packages-dev"
PORTS = (8101, 8102, 8103)


def caching_runner(**settings):
    return blocking_runner("dev", **{"packages_limit": 50 * GIB, **settings})


def cached(daemon):
    """A runner whose package cache runs."""
    made = caching_runner()
    assert not made.ensure_packages()  # it has just been started
    assert made.ensure_packages()
    return made


def test_the_cache_is_started_once(daemon):
    cached(daemon)
    [(name, body)] = daemon.created()
    assert name == CACHE and body["Image"] == SERVER_IMAGE
    labels = body["Labels"]
    assert len(labels.pop("localmason.settings")) == 64
    assert labels == {"localmason.instance": "dev", "localmason.role": "packages"}
    assert body["Entrypoint"] + body["Cmd"] == ["python", "-m", "localmason.server.packages"]
    assert body["Env"] == [f"LOCALMASON_PACKAGES_LIMIT={50 * GIB}"]
    health = body["Healthcheck"]
    assert health["Test"][:3] == ["CMD", "python", "-c"] and health["Interval"] == 5 * 10**9
    assert "8101" in health["Test"][3] and "/health" in health["Test"][3]
    [container] = daemon.containers.values()
    assert container["State"]["Status"] == "running"


def test_the_proxy_gets_neither_socket_nor_data(daemon):
    cached(daemon)
    [(_, body)] = daemon.created()
    host = body["HostConfig"]
    assert [(m["Type"], m["Source"], m["Target"]) for m in host["Mounts"]] == [
        ("bind", f"{HOST}/packages", "/packages")
    ]
    assert not host.get("Binds") and not host.get("PortBindings")
    assert body["User"] == "64001:64001"
    assert host["CapDrop"] == ["ALL"] and not host.get("CapAdd") and not host.get("Privileged")
    assert host["SecurityOpt"] == ["no-new-privileges"] and host["ReadonlyRootfs"]
    assert host["Tmpfs"] == {"/tmp": "size=64m"}
    assert host["NanoCpus"] == 500_000_000
    assert host["Memory"] == host["MemorySwap"] == 512 * MIB
    assert host["RestartPolicy"]["Name"] == "unless-stopped"


def test_the_cache_is_on_two_networks(daemon):
    """The one of builds, which leads to the internet, and one that leads nowhere."""
    cached(daemon)
    [container] = daemon.role("packages")
    [(_, body)] = daemon.created()
    assert body["HostConfig"]["NetworkMode"] == "builds"
    joined = container["NetworkSettings"]["Networks"]
    assert joined[CACHE]["Aliases"] == ["localmason-package-cache"]
    assert body.get("NetworkingConfig") is None  # so on the other network it has no alias
    network = daemon.networks[CACHE]
    assert network["Internal"] is True and network["Labels"] == {"localmason.instance": "dev"}
    order = [path.rsplit("/", 1)[-1] for method, path, *_ in daemon.requests if method == "POST"]
    assert order == ["create", "create", "connect", "start"]


@pytest.mark.parametrize("health", ["starting", "unhealthy"])
def test_a_cache_that_is_not_healthy_is_left_alone(daemon, health):
    """It may be busy with what builds want of it."""
    daemon.health = health
    made = caching_runner()
    assert [made.ensure_packages() for _ in range(3)] == [False] * 3
    assert len(daemon.created()) == 1


def test_a_cache_goes_on_over_a_restart_of_the_server(daemon):
    cached(daemon)
    assert caching_runner().ensure_packages()
    assert len(daemon.created()) == 1


@pytest.mark.parametrize(
    "settings", [{"packages_limit": 9 * GIB}, {"server_image": IMAGE}, {"network": "other"}]
)
def test_a_proxy_with_old_settings_is_replaced(daemon, settings):
    cached(daemon)
    [old] = daemon.role("packages")
    made = caching_runner(**settings)
    assert not made.ensure_packages()
    [new] = daemon.role("packages")
    assert new["Id"] != old["Id"] and made.ensure_packages()


@pytest.mark.parametrize("status", ["created", "exited", "dead", "paused"])
def test_a_cache_that_does_not_run_is_replaced(daemon, status):
    made = cached(daemon)
    [old] = daemon.role("packages")
    old["State"]["Status"] = status
    assert not made.ensure_packages()
    [new] = daemon.role("packages")
    assert new["Id"] != old["Id"]


def test_a_cache_can_be_made_anew(daemon):
    made = cached(daemon)
    [old] = daemon.role("packages")
    assert not made.ensure_packages(anew=True)
    [new] = daemon.role("packages")
    assert new["Id"] != old["Id"] and made.ensure_packages()


@pytest.mark.parametrize("instance", ["", "dev", "cache"])
def test_no_container_has_the_name_that_builds_look_up(daemon, instance):
    """Docker gives the address of a container for its name on every network that it is on. One that
    builds cannot reach could then come before that of the cache on its own network."""
    made = blocking_runner(instance, packages_limit=GIB)
    made.ensure_packages()
    made.start(7, 1, PROJECT, ["python"], packages=True)
    names = [name for name, _ in daemon.created()]
    assert len(names) == 4  # the cache, and the helper, the rules and the step of a build
    assert PACKAGES_HOST not in names
    for name in names:
        assert name.startswith(("localmason-packages", "localmason-build-"))
    assert not PACKAGES_HOST.startswith(("localmason-packages", "localmason-build-"))


def test_a_cache_with_another_alias_is_replaced(daemon, monkeypatch):
    cached(daemon)
    monkeypatch.setattr(runner, "PACKAGES_HOST", "another-name")
    assert not caching_runner().ensure_packages() and len(daemon.created()) == 2


def test_a_cache_that_docker_is_restarting_is_left_alone(daemon):
    made = cached(daemon)
    [container] = daemon.role("packages")
    container["State"]["Status"] = "restarting"
    assert not made.ensure_packages() and len(daemon.created()) == 1


def test_a_cache_that_lost_its_network_is_replaced(daemon):
    made = cached(daemon)
    [container] = daemon.role("packages")
    container["NetworkSettings"]["Networks"].clear()
    assert not made.ensure_packages()
    assert len(daemon.created()) == 2


def test_the_cache_is_not_a_build(daemon):
    made = cached(daemon)
    assert made.labelled() == set()
    made.start(7, 1, PROJECT, ["python"], packages=True)
    assert made.labelled() == {7}
    made.stop(7)
    made.remove(7)
    assert [c["Name"] for c in daemon.containers.values()] == [f"/{CACHE}"]
    assert daemon.role("packages")[0]["State"]["Status"] == "running"


@pytest.mark.parametrize("labels", [{}, {"localmason.instance": ""}])
def test_a_network_of_somebody_else_is_not_used(daemon, labels):
    daemon.add_network(CACHE, labels=labels)
    daemon.add_network("builds", ("192.0.2.0/24",))
    made = caching_runner()
    with pytest.raises(RunnerError, match="network with name .* already exists"):
        made.ensure_packages()
    assert made.network().subnets == ("192.0.2.0/24",)
    made.stop_packages()
    assert CACHE in daemon.networks and daemon.containers == {}


def test_a_network_that_leads_out_is_not_used(daemon):
    """Or the default route of a build could go through it."""
    daemon.add_network(CACHE, labels={"localmason.instance": "dev"}, internal=False)
    with pytest.raises(RunnerError, match="already exists"):
        caching_runner().ensure_packages()


def test_a_cache_that_is_switched_off_goes_with_its_network(daemon):
    cached(daemon)
    other = daemon.add("other", {"localmason.instance": "", "localmason.role": "packages"})
    off = blocking_runner("dev")
    off.stop_packages()
    assert list(daemon.containers) == [other] and daemon.networks == {}
    off.stop_packages()  # nothing is there any more


def test_a_build_with_the_cache_is_on_its_network(daemon):
    cached(daemon).start(7, 1, PROJECT, ["python"], packages=True)
    [helper] = daemon.role("network")
    assert list(helper["NetworkSettings"]["Networks"]) == [CACHE]
    assert not helper["NetworkSettings"]["Networks"][CACHE].get("Aliases")
    [(_, body)] = daemon.created("-7-net")
    assert body["HostConfig"]["NetworkMode"] == "builds"  # which leads to the internet
    [(_, rules)] = daemon.created("-7-rules")
    plan = netrules.Plan.from_json(rules["Cmd"][-1])
    assert plan == netrules.Plan(True, ("198.51.100.0/24",), ("198.51.100.1",), PORTS, ())
    # The rules name the subnet, and a helper that runs is connected.
    posts = [path for method, path, *_ in daemon.requests if method == "POST"]
    joined = posts.index(f"/networks/id-of-{CACHE}/connect", posts.index("/containers/create") + 2)
    assert posts[joined - 1 : joined + 3] == [
        "/containers/create",
        f"/networks/id-of-{CACHE}/connect",
        f"/containers/{helper['Id']}/start",
        "/containers/create",
    ]


def test_only_ipv4_gets_into_the_rules(daemon):
    made = cached(daemon)
    subnets = daemon.networks[CACHE]["IPAM"]["Config"]
    subnets.append({"Subnet": "2001:db8::/64"})
    made.start(7, 1, PROJECT, ["python"], packages=True)
    [(_, rules)] = daemon.created("-7-rules")
    assert netrules.Plan.from_json(rules["Cmd"][-1]).packages == ("198.51.100.0/24",)


@pytest.mark.parametrize("gateway", ["198.51.100.1", "198.51.100.1/24"])
def test_the_rules_know_the_machine_on_the_network_of_the_cache(daemon, gateway):
    """Whatever listens on all of its addresses is there as well."""
    made = cached(daemon)
    daemon.networks[CACHE]["IPAM"]["Config"][0]["Gateway"] = gateway
    made.start(7, 1, PROJECT, ["python"], packages=True)
    [(_, rules)] = daemon.created("-7-rules")
    assert netrules.Plan.from_json(rules["Cmd"][-1]).hosts == ("198.51.100.1",)


@pytest.mark.parametrize("gateway", [None, "", "2001:db8::1", "somewhere"])
def test_the_cache_is_not_used_if_the_machine_is_not_known_there(daemon, gateway):
    made = cached(daemon)
    assert made.ensure_packages()
    [config] = daemon.networks[CACHE]["IPAM"]["Config"]
    config["Gateway"] = gateway
    if gateway is None:
        del config["Gateway"]
    with pytest.raises(RunnerError, match="address of this machine"):
        made.ensure_packages()  # so that builds run without it
    with pytest.raises(RunnerError, match="address of this machine"):
        made.start(7, 1, PROJECT, ["python"], packages=True)
    assert daemon.created("-7-1") == [] and daemon.role("network") == []
    off = caching_runner(block_home_network=False)  # as builds reach the machine anyway
    assert off.ensure_packages()
    off.start(7, 1, PROJECT, ["python"], packages=True)


def test_without_the_block_a_build_with_the_cache_has_rules_too(daemon):
    """They keep the builds on that network apart."""
    cached(daemon)
    made = caching_runner(block_home_network=False)
    made.start(7, 1, PROJECT, ["python"], packages=True)
    made.start(8, 1, PROJECT, ["python"])
    assert daemon.created("-8-net") == [] and len(daemon.created("-7-net")) == 1
    [(_, rules)] = daemon.created("-7-rules")
    assert netrules.Plan.from_json(rules["Cmd"][-1]).block is False
    [helper] = daemon.role("network")
    [(_, step)] = daemon.created("-7-1")
    assert step["HostConfig"]["NetworkMode"] == f"container:{helper['Id']}"


def test_a_build_without_the_cache_is_not_on_its_network(daemon):
    cached(daemon).start(7, 1, PROJECT, ["python"])
    [helper] = daemon.role("network")
    assert helper["NetworkSettings"]["Networks"] == {}
    [(_, rules)] = daemon.created("-7-rules")
    assert netrules.Plan.from_json(rules["Cmd"][-1]) == netrules.Plan(True, (), (), (), ())
    [(_, step)] = daemon.created("-7-1")
    assert not any(variable.startswith("PIP_INDEX_URL") for variable in step["Env"])


def test_no_step_starts_if_the_network_of_the_cache_is_gone(daemon):
    with pytest.raises(RunnerError, match="the network of the package cache is gone"):
        caching_runner().start(7, 1, PROJECT, ["python"], packages=True)
    assert daemon.containers == {}


def environment(**env):
    project = replace(PROJECT, env=env)
    made = container_options(config(), project, 7, 1, ["python"], packages=True)
    return made["environment"]


def test_pip_asks_the_cache():
    env = environment()
    assert env["PIP_INDEX_URL"] == "http://localmason-package-cache:8101/simple/"
    assert env["PIP_TRUSTED_HOST"] == "localmason-package-cache"
    assert not any(name.startswith("UV_") and name != "UV_CACHE_DIR" for name in env)


@pytest.mark.parametrize(
    ("theirs", "expected"),
    [
        ("packages.example", "packages.example localmason-package-cache"),
        ("", "localmason-package-cache"),
        ("a.example localmason-package-cache", "a.example localmason-package-cache"),
    ],
)
def test_pip_trusts_the_cache_beside_the_projects_own_hosts(theirs, expected):
    """Or it would ignore the cache, which has no HTTPS."""
    assert environment(PIP_TRUSTED_HOST=theirs)["PIP_TRUSTED_HOST"] == expected


@pytest.mark.parametrize("env", [{}, {"PIP_TRUSTED_HOST": "packages.example"}])
def test_without_the_cache_pip_is_told_nothing(env):
    made = options(project=replace(PROJECT, env=env))["environment"]
    assert "PIP_INDEX_URL" not in made
    assert made.get("PIP_TRUSTED_HOST") == env.get("PIP_TRUSTED_HOST")


def test_the_projects_own_index_wins():
    env = environment(PIP_INDEX_URL="https://packages.example/simple/", PIP_TRUSTED_HOST="")
    assert env["PIP_INDEX_URL"] == "https://packages.example/simple/"
    assert env["PIP_TRUSTED_HOST"] == ""


def test_nobody_signs_in_from_the_package_network(daemon):
    daemon.add_network("builds", ("192.0.2.0/24",))
    made = cached(daemon)
    found = made.network()
    assert found.subnets == ("192.0.2.0/24", "198.51.100.0/24")
    for address in ("192.0.2.9", "198.51.100.9"):
        why = refused_from(address, found, frozenset(), False)
        assert why == "nobody can sign in from the network of the builds"
    assert refused_from("203.0.113.9", found, frozenset(), False) is None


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


# LocalMason's own images


SERVER = "python -m localmason.server.app"


@pytest.fixture
def host(daemon, monkeypatch):
    """A machine where this server runs in an image of its own."""
    in_container(daemon, monkeypatch)
    [own] = daemon.containers.values()
    daemon.own = own["Image"] = daemon.add_image("localmason:2", kind="server", created=50)
    return daemon


def listed(**settings):
    return {image.names: image for image in docker_runner(**settings).images().images}


def reasons(**settings):
    """Why each image is kept, by its first name."""
    made = docker_runner(**settings)
    found = made.images()
    kept = storage.kept_because(found, made._config.projects)
    return {image.names[0] if image.names else None: kept[image.id] for image in found.images}


def deletions(daemon):
    return [unquote(path.rpartition("/images/")[2]) for _, path, *_ in daemon.calls("DELETE", "")]


def refused(image_id, **settings):
    with pytest.raises(storage.ImageKept) as kept:
        docker_runner(**settings).delete_image(image_id)
    return str(kept.value)


def test_what_is_told_of_an_image(host):
    host.add_image("localmason-java:latest", "localmason-java:25", kind="build", created=9)
    found = docker_runner().images()
    assert found.own == host.own and not found.other_server
    image = listed()["localmason-java:latest", "localmason-java:25"]
    assert (image.size, image.kind, image.used) == (1000, "build", False)
    assert image.created_at == datetime(1970, 1, 1, 0, 0, 9, tzinfo=UTC)


FOREIGN = [
    ["panelglide-dev:cuda"],
    ["registry.example.com/me/panelglide:1"],
    ["registry.example.com/localmason-java:1"],
    ["localmason/java:1"],
    ["localmason-tools/java:1"],
    ["localmason-nas:5000/java:1"],
    ["localmasonry:1"],
    ["python:3.13-slim"],
    [],
    ["<none>:<none>"],
    ["localmason-java:1", "panelglide-dev:cuda"],  # which is somebody's too
]


@pytest.mark.parametrize("names", FOREIGN)
def test_a_foreign_image_is_never_listed(host, names):
    foreign = host.add_image(*names)
    assert set(listed()) == {("localmason:2",)}
    with pytest.raises(KeyError):
        docker_runner().delete_image(foreign)
    assert deletions(host) == []


def test_what_somebody_built_on_an_image_for_builds_is_theirs(host):
    """It inherits the label."""
    foreign = host.add_image("panelglide-dev:cuda", kind="build")
    assert set(listed()) == {("localmason:2",)}
    with pytest.raises(KeyError):
        docker_runner().delete_image(foreign)
    assert deletions(host) == []


def test_which_images_are_localmasons(host):
    host.add_image("localmason", created=1)
    host.add_image("localmason-panelglide:latest")
    host.add_image("registry.example.com/x/localmason:1", kind="server")
    host.add_image("<none>:<none>", kind="build")
    host.add_image(digests=["registry.example.com/x/y@sha256:" + "d" * 64], kind="server")
    kinds = {names: image.kind for names, image in listed().items()}
    assert kinds == {
        ("localmason:2",): "server",
        ("localmason",): "server",  # from before there was the label
        ("localmason-panelglide:latest",): None,
        ("registry.example.com/x/localmason:1",): "server",
        (): "build",
        ("registry.example.com/x/y@sha256:" + "d" * 64,): "server",
    }


def test_the_image_that_the_server_runs_is_kept(host):
    assert refused(host.own) == "the server runs it"
    assert deletions(host) == []


def test_the_way_back_is_kept(host):
    old = host.add_image("localmason:0", kind="server", created=10)
    back = host.add_image("localmason:1", created=20)  # from before there was the label
    assert refused(back) == "the way back to the version before"
    docker_runner().delete_image(old)
    assert deletions(host) == [old]


def test_an_image_of_a_project_is_kept(host):
    image = host.add_image("localmason-java:1", kind="build")
    host.add("localmason-build-1-1", {}, status="running")
    projects = {name: replace(PROJECT, name=name, image=image) for name in ("other", "java")}
    assert refused(image, projects=projects) == "project java uses it"
    assert deletions(host) == []


@pytest.mark.parametrize("status", ["running", "exited", "created", "paused"])
def test_an_image_of_any_container_is_kept(host, status):
    image = host.add_image("localmason-java:1", kind="build")
    container = host.add("somebodys", {}, status=status)
    host.containers[container]["Image"] = image
    assert refused(image) == "a container uses it"
    assert deletions(host) == []


@pytest.mark.parametrize(
    "other",
    [
        {"labels": {"localmason.image": "server"}},
        {"labels": {}, "Command": SERVER},
        {"labels": {}, "Command": f"/sbin/tini -- {SERVER}"},
        {"labels": {}, "Image": "own"},
    ],
)
@pytest.mark.parametrize("status", ["running", "exited"])
def test_with_another_server_every_image_is_kept(host, other, status):
    image = host.add_image("localmason-java:1", kind="build")
    added = host.add("localmason-dev", other["labels"], status=status)
    more = {key: value for key, value in other.items() if key != "labels"}
    if "Image" in more:
        more["Image"] = host.own
    host.containers[added].update(more)
    assert docker_runner().images().other_server
    assert set(reasons().values()) == {"another LocalMason server runs here"}
    assert refused(image) == "another LocalMason server runs here"
    assert deletions(host) == []


def test_helpers_are_no_other_server(host):
    """They are containers of the server's own image."""
    for role in ("network", "rules", "packages"):
        labels = {"localmason.image": "server", "localmason.role": role}
        host.containers[host.add(role, labels)]["Image"] = host.own
    assert not docker_runner().images().other_server


@pytest.mark.parametrize("instance", ["", "dev"])
def test_a_build_that_runs_the_server_is_no_other_server(host, instance):
    """As one of LocalMason itself does. One of another server's builds tells of that server."""
    labels = {"localmason.instance": instance, "localmason.build": "1", "localmason.step": "1"}
    added = host.add("localmason-build-1-1", labels, status="running")
    host.containers[added]["Command"] = SERVER
    assert not docker_runner(instance=instance).images().other_server
    assert docker_runner(instance="another").images().other_server
    del labels["localmason.build"]  # not a build
    assert docker_runner(instance=instance).images().other_server


def test_an_image_that_the_running_server_has_loaded_is_kept(host):
    """It is asked after the images are listed, as that can take long."""
    image, free = (host.add_image(f"localmason-java:{n}", kind="build") for n in (1, 2))
    made = docker_runner()
    with pytest.raises(storage.ImageKept, match="^the running server uses it until"):
        made.delete_image(image, lambda: {image})
    with pytest.raises(storage.ImageKept, match=f"^{re.escape(storage.NEVER_STARTED)}$"):
        made.delete_image(image, lambda: None)
    assert deletions(host) == []
    made.delete_image(free, lambda: {image})
    assert deletions(host) == [free]


def test_without_its_own_image_every_image_is_kept(host):
    image = host.add_image("localmason-java:1", kind="build")
    host.containers.clear()
    assert refused(image) == storage.UNKNOWN_SERVER
    gone = "sha256:" + "e" * 64
    assert refused(image, server_image=gone) == storage.UNKNOWN_SERVER
    assert deletions(host) == []


def test_a_server_with_a_hostname_of_its_own_knows_itself_by_its_folder(host, monkeypatch):
    image = host.add_image("localmason-java:1", kind="build")
    monkeypatch.setattr(runner.socket, "gethostname", lambda: "builds")
    settings = {"server_image": host.own}
    [own] = host.containers.values()
    own["State"]["Status"] = "running"
    assert refused(image, **settings) == "another LocalMason server runs here"
    own["Mounts"] = [{"Source": "/srv/other"}]
    assert refused(image, **settings) == "another LocalMason server runs here"
    own["Mounts"].append({"Source": HOST})
    assert not docker_runner(**settings).images().other_server
    second = host.add("localmason-dev", {"localmason.image": "server"}, status="running")
    assert refused(image, **settings) == "another LocalMason server runs here"
    del host.containers[second]
    docker_runner(**settings).delete_image(image)
    assert deletions(host) == [image]


def test_an_image_with_two_names_goes(host):
    image = host.add_image("localmason-java:latest", "localmason-java:25", kind="build")
    docker_runner().delete_image(image)
    assert [each["Id"] for each in host.images] == [host.own]
    assert deletions(host) == ["localmason-java:latest", image]
    for _, _, query, _ in host.calls("DELETE", ""):  # nor does anything go that it was built on
        assert query == {"force": "False", "noprune": "True"}


def test_a_name_that_a_newer_image_has_by_now_is_left_alone(host, monkeypatch):
    old = host.add_image("localmason-java:latest", "localmason-java:25", kind="build")
    decide = runner.kept_because

    def build_again(*args):
        new = host.add_image("localmason-java:latest", kind="build")
        host.image_of(old)["RepoTags"].remove("localmason-java:latest")
        host.new = new
        return decide(*args)

    monkeypatch.setattr(runner, "kept_because", build_again)
    docker_runner().delete_image(old)
    assert [each["Id"] for each in host.images] == [host.own, host.new]
    assert host.image_of("localmason-java:latest")["Id"] == host.new


def test_dockers_refusal_is_told(host):
    image = host.add_image("localmason-java:1", kind="build")
    host.built_on[image] = "conflict: image has dependent child images"
    assert refused(image) == (
        "Docker refuses to delete it: conflict: image has dependent child images"
    )
    assert host.image_of("localmason-java:1")  # it can still be found


def test_nothing_goes_if_docker_does_not_say_what_containers_use(host):
    image = host.add_image("localmason-java:1", kind="build")
    host.containers[host.add("odd", {})]["Image"] = ""
    with pytest.raises(RunnerError, match="does not say which image"):
        docker_runner().delete_image(image)
    assert deletions(host) == []


def test_an_image_that_is_gone(host):
    with pytest.raises(KeyError):
        docker_runner().delete_image("sha256:" + "e" * 64)


# Trouble with Docker


CALLS = {
    "images": lambda r: r.images(),
    "delete_image": lambda r: r.delete_image(IMAGE),
    "start": lambda r: r.start(7, 1, PROJECT, ["python"]),
    "find": lambda r: r.find(7, 1),
    "output": lambda r: list(r.output(7, 1)),
    "wait": lambda r: r.wait(7, 1),
    "stop": lambda r: r.stop(7),
    "remove": lambda r: r.remove(7),
    "labelled": lambda r: r.labelled(),
    "network": lambda r: r.network(),
    "ensure_packages": lambda r: r.ensure_packages(),
    "stop_packages": lambda r: r.stop_packages(),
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
    daemon.errors["builds"] = daemon.errors["json"]  # the networks
    daemon.errors["localmason-packages"] = daemon.errors["json"]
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
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)  # which has IDs of its own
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

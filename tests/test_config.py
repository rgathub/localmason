import json
import math
import os
import tomllib
from pathlib import Path

import pytest

from localmason.server.config import (
    MAX_FILES,
    MAX_NAMES,
    ConfigError,
    check_own_limits,
    load_config,
    zip_size_at_most,
)

EXAMPLE = Path(__file__).parent.parent / "examples" / "localmason.toml"
GIB = 1024**3
MIB = 1024**2


def toml_value(value):
    if isinstance(value, dict):
        return "{" + ", ".join(f"{json.dumps(k)} = {toml_value(v)}" for k, v in value.items()) + "}"
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)  # TOML writes nan and inf, not JSON's NaN and Infinity
    return json.dumps(value)


def write(tmp_path, *, top=None, limits=None, project=None, name="example"):
    """Write the example configuration with some settings changed."""
    data = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    projects = data.pop("projects")
    settings = projects["example"] | (project or {})
    tables = {
        "limits": data.pop("limits") | (limits or {}),
        f"projects.{toml_value(name)}": settings,
    }
    lines = [f"{k} = {toml_value(v)}" for k, v in (data | (top or {})).items()]
    for table, values in tables.items():
        lines.append(f"[{table}]")
        lines += [f"{k} = {toml_value(v)}" for k, v in values.items()]
    path = tmp_path / "localmason.toml"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def test_example_loads():
    c = load_config(EXAMPLE)
    assert (c.build_cpus, c.build_memory, c.max_running) == (13, 30 * GIB, 2)
    example = c.projects["example"]
    assert (example.cpus, example.memory, example.timeout) == (6.5, 15 * GIB, 1800)
    assert (c.server_cpus, c.server_memory, c.min_free_disk) == (1, 2 * GIB, 50 * GIB)


def test_example_states_the_default_limits(tmp_path):
    data = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    path = tmp_path / "minimal.toml"
    path.write_text(f"host_data_dir = {toml_value(data['host_data_dir'])}", encoding="utf-8")
    minimal, example = load_config(path), load_config(EXAMPLE)
    names = (
        "build_cpus build_memory server_cpus server_memory max_running min_free_disk "
        "workspace_limit cache_limit log_cap upload_limit unpacked_limit keep_days "
        "max_queued max_queued_each "
        "artifacts_dir artifact_limit artifacts_total artifacts_keep_days cache_keep_days"
    ).split()
    assert {n: getattr(minimal, n) for n in names} == {n: getattr(example, n) for n in names}
    assert (minimal.instance, minimal.data_dir, minimal.network) == ("", Path("/data"), "bridge")
    assert minimal.projects == {}
    assert (minimal.max_queued, minimal.max_queued_each) == (200, 50)
    assert (minimal.block_home_network, minimal.allow, minimal.server_image) == (True, (), None)
    assert (example.block_home_network, example.allow, example.server_image) == (True, (), None)
    assert (minimal.workspace_limit, minimal.cache_limit) == (20 * GIB, 20 * GIB)
    assert (minimal.log_cap, minimal.upload_limit) == (200 * MIB, 500 * MIB)
    assert (minimal.unpacked_limit, minimal.keep_days) == (2 * GIB, 30)
    assert (minimal.artifacts_dir, minimal.artifacts_keep_days) == (None, 7)
    assert minimal.cache_keep_days == 60
    assert (minimal.artifact_limit, minimal.artifacts_total) == (GIB, 20 * GIB)
    assert minimal.packages_limit is None and example.packages_limit is None


def test_the_cache_takes_its_share(tmp_path):
    c = load_config(write(tmp_path, top={"packages": {"enabled": True}}))
    assert c.packages_limit == 50 * GIB
    assert (c.build_cpus, c.build_memory) == (12.5, 29.5 * GIB)
    assert (c.server_cpus, c.server_memory) == (1, 2 * GIB)
    off = load_config(write(tmp_path, top={"packages": {"limit": "10g"}}))
    assert off.packages_limit is None
    assert (off.build_cpus, off.build_memory) == (13, 30 * GIB)
    smaller = load_config(write(tmp_path, top={"packages": {"enabled": True, "limit": "10g"}}))
    assert smaller.packages_limit == 10 * GIB


def test_a_project_has_to_fit_beside_the_cache(tmp_path):
    top, project = {"packages": {"enabled": True}}, {"cpus": 13}
    assert load_config(write(tmp_path, project=project)).projects["example"].cpus == 13
    with pytest.raises(ConfigError, match="project example asks for more CPU than builds may use"):
        load_config(write(tmp_path, top=top, project=project))


@pytest.mark.parametrize(
    "limits",
    [
        {"total_cpus": 1.5, "server_cpus": 1},
        {"total_memory": "2560m", "server_memory": "2g"},
    ],
)
def test_the_cache_has_to_leave_something_for_builds(tmp_path, limits):
    path = write(tmp_path, top={"packages": {"enabled": True}}, limits=limits)
    with pytest.raises(ConfigError, match="the package cache's share leaves nothing for builds"):
        load_config(path)


@pytest.mark.parametrize("setting", [{"limit": 0}, {"limit": "much"}, {"enabled": 1}, {"on": True}])
def test_a_bad_setting_of_the_cache_is_refused(tmp_path, setting):
    with pytest.raises(ConfigError, match=f"packages.{next(iter(setting))}: "):
        load_config(write(tmp_path, top={"packages": setting}))


def test_signing_in_from_the_docker_host_has_to_be_allowed(tmp_path):
    assert load_config(EXAMPLE).sign_in_from_host is False
    assert load_config(write(tmp_path, top={"sign_in_from_host": True})).sign_in_from_host is True
    with pytest.raises(ConfigError, match="sign_in_from_host"):
        load_config(write(tmp_path, top={"sign_in_from_host": "yes"}))


def test_the_home_network_can_be_opened(tmp_path):
    image = "sha256:" + "a" * 64
    top = {"block_home_network": False, "allow": ["192.0.2.5:5432", "198.51.100.1:65535"]}
    c = load_config(write(tmp_path, top=top | {"server_image": image}))
    assert (c.block_home_network, c.server_image) == (False, image)
    assert c.allow == (("192.0.2.5", 5432), ("198.51.100.1", 65535))


@pytest.mark.parametrize(
    "setting, value",
    [
        ("allow", [entry])
        for entry in (
            "example.com:1",
            "192.0.2.5",
            "192.0.2.5:0",
            "192.0.2.5:65536",
            "192.0.2.5:+1",
            "192.0.2.5:1\n",
            "192.0.2.0/24:1",
            "[2001:db8::1]:1",
            ":1",
        )
    ]
    + [
        ("allow", "192.0.2.5:5432"),
        ("block_home_network", "yes"),
        ("server_image", "localmason:latest"),
    ],
)
def test_bad_network_setting_rejected(tmp_path, setting, value):
    with pytest.raises(ConfigError, match=setting):
        load_config(write(tmp_path, top={setting: value}))


def test_a_folder_for_files(tmp_path):
    limits = {"artifact_limit": "1m", "artifacts_total": "50m", "artifacts_keep_days": 2}
    c = load_config(write(tmp_path, top={"artifacts_dir": "/artifacts"}, limits=limits))
    assert c.artifacts_dir == Path("/artifacts")
    assert (c.artifact_limit, c.artifacts_total, c.artifacts_keep_days) == (MIB, 50 * MIB, 2)


@pytest.mark.parametrize("folder", ["artifacts", "", "/data", "/data/artifacts", "/", "/data/"])
def test_a_bad_folder_for_files(tmp_path, folder):
    """The data folder is for builds, which get parts of it, and it is a mount as well."""
    with pytest.raises(ConfigError, match="artifacts_dir"):
        load_config(write(tmp_path, top={"artifacts_dir": folder}))


def test_the_files_of_one_build_have_to_fit(tmp_path):
    """As they can take more in a zip than before, if they cannot be packed."""
    for limit, total in (("2m", "1m"), ("1g", "1g"), ("1m", "40m")):
        limits = {"artifact_limit": limit, "artifacts_total": total}
        with pytest.raises(ConfigError, match="artifacts_total must be at least [0-9]+ bytes"):
            load_config(write(tmp_path, limits=limits))
    least = zip_size_at_most(GIB, MAX_FILES, MAX_NAMES)
    limits = {"artifact_limit": GIB, "artifacts_total": least}
    assert load_config(write(tmp_path, limits=limits)).artifacts_total == least
    with pytest.raises(ConfigError):
        load_config(write(tmp_path, limits=limits | {"artifacts_total": least - 1}))


def test_limits_can_be_changed(tmp_path):
    limits = {
        "max_running": 3,
        "max_queued": 9,
        "max_queued_each": 4,
        "min_free_disk": "1g",
        "workspace_limit": "2g",
        "cache_limit": "3g",
        "log_cap": "4m",
        "upload_limit": "5m",
        "unpacked_limit": 6000,
        "keep_days": 7,
        "cache_keep_days": 8,
    }
    c = load_config(write(tmp_path, limits=limits))
    assert (c.max_running, c.min_free_disk, c.workspace_limit) == (3, GIB, 2 * GIB)
    assert (c.cache_limit, c.log_cap, c.upload_limit) == (3 * GIB, 4 * MIB, 5 * MIB)
    assert (c.unpacked_limit, c.keep_days, c.cache_keep_days) == (6000, 7, 8)
    assert (c.max_queued, c.max_queued_each) == (9, 4)


@pytest.mark.parametrize(
    "change, message",
    [
        ({"cpus": 13.5}, "more CPU than builds may use"),
        ({"memory": "31g"}, "more memory than builds may use"),
        ({"image": "python:3.13"}, "must be an image ID"),
        ({"image": "sha256:" + "a" * 63}, "must be an image ID"),
        ({"setup": ["pip install x"]}, "list of lists"),
        ({"setup": "pip install x"}, "list of lists"),
        ({"setup": [[]]}, "list of lists"),
        ({"cpus": 0}, "projects.example.cpus"),
        ({"memory": "lots"}, "projects.example.memory"),
        ({"timeout": 0}, "projects.example.timeout"),
        ({"github": "https://github.com/owner/name"}, "owner/name"),
    ],
)
def test_bad_project_rejected(tmp_path, change, message):
    with pytest.raises(ConfigError, match=message):
        load_config(write(tmp_path, project=change))


def test_project_may_use_the_whole_build_share(tmp_path):
    c = load_config(write(tmp_path, project={"cpus": 13, "memory": "30g"}))
    assert (c.projects["example"].cpus, c.projects["example"].memory) == (13, 30 * GIB)


@pytest.mark.parametrize("name", ["..", "a/b", "-x", ""])
def test_unsafe_project_name_rejected(tmp_path, name):
    with pytest.raises(ConfigError, match="projects"):
        load_config(write(tmp_path, name=name))


@pytest.mark.parametrize("limits", [{"server_cpus": 14}, {"server_memory": "32g"}])
def test_server_share_must_leave_room_for_builds(tmp_path, limits):
    with pytest.raises(ConfigError, match="nothing for builds"):
        load_config(write(tmp_path, limits=limits))


def test_instance_name(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text('host_data_dir = "/srv/localmason"', encoding="utf-8")
    assert load_config(path).instance == ""
    assert load_config(write(tmp_path, top={"instance": "dev"})).instance == "dev"
    for bad in ["Dev x", "Dev", "a_b", "dev\n"]:
        with pytest.raises(ConfigError, match="instance"):
            load_config(write(tmp_path, top={"instance": bad}))


@pytest.mark.parametrize(
    "where, change",
    [
        ("top", {"netwrok": "bridge"}),
        ("limits", {"total_memroy": "64g"}),
        ("project", {"time_out": 60}),
    ],
)
def test_unknown_setting_rejected(tmp_path, where, change):
    with pytest.raises(ConfigError, match=next(iter(change))):
        load_config(write(tmp_path, **{where: change}))


@pytest.mark.parametrize("text", [None, "not = = toml", "", 'host_data_dir = "relative"'])
def test_unusable_file_rejected(tmp_path, text):
    path = tmp_path / "c.toml"
    if text is not None:
        path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


@pytest.mark.parametrize("value", [-1, 0, math.nan, math.inf, -math.inf, True])
@pytest.mark.parametrize(
    "where, setting",
    [
        ("limits", name)
        for name in (
            "total_cpus total_memory server_cpus server_memory max_running min_free_disk "
            "workspace_limit cache_limit log_cap upload_limit unpacked_limit keep_days "
            "artifact_limit artifacts_total artifacts_keep_days cache_keep_days "
            "max_queued max_queued_each"
        ).split()
    ]
    + [("project", name) for name in ("cpus", "memory", "timeout")],
)
def test_impossible_limit_rejected(tmp_path, where, setting, value):
    with pytest.raises(ConfigError, match=rf"\.{setting}: "):
        load_config(write(tmp_path, **{where: {setting: value}}))


@pytest.mark.parametrize(
    "where, setting",
    [("limits", "total_cpus"), ("limits", "server_cpus"), ("project", "cpus")],
)
def test_cpus_below_a_hundredth_rejected(tmp_path, where, setting):
    with pytest.raises(ConfigError, match=rf"\.{setting}: "):
        load_config(write(tmp_path, **{where: {setting: 1e-10}}))


def test_a_hundredth_of_a_cpu_is_allowed(tmp_path):
    c = load_config(write(tmp_path, project={"cpus": 0.01}))
    assert c.projects["example"].cpus == 0.01


@pytest.mark.parametrize(
    "size", ["9" * 200 + "g", "9" * 400 + "g", 10**30], ids=["finite", "infinite", "integer"]
)
def test_absurdly_large_size_rejected(tmp_path, size):
    with pytest.raises(ConfigError, match=r"limits\.log_cap: "):
        load_config(write(tmp_path, limits={"log_cap": size}))


@pytest.mark.parametrize("path", ["", "data", "./data", "../data", "C:data"])
def test_relative_data_dir_rejected(tmp_path, path):
    with pytest.raises(ConfigError, match="data_dir"):
        load_config(write(tmp_path, top={"data_dir": path}))


@pytest.mark.parametrize("path", ["/data", "/srv/localmason/data"])
def test_posix_data_dir_accepted(tmp_path, path):
    assert load_config(write(tmp_path, top={"data_dir": path})).data_dir == Path(path)


def test_windows_data_dir_accepted_only_on_windows(tmp_path):
    path = write(tmp_path, top={"data_dir": "C:\\localmason"})
    if os.name == "nt":
        assert load_config(path).data_dir == Path("C:\\localmason")
    else:
        with pytest.raises(ConfigError, match="data_dir"):
            load_config(path)


@pytest.mark.parametrize(
    "path",
    [
        "",
        "relative",
        "/",
        "//",
        "/.",
        "/data/..",
        "C:",
        "C:\\",
        "C:/",
        "C:data",
        "\\\\server\\share",
    ],
)
def test_unsafe_host_data_dir_rejected(tmp_path, path):
    with pytest.raises(ConfigError, match="host_data_dir"):
        load_config(write(tmp_path, top={"host_data_dir": path}))


@pytest.mark.parametrize("path", ["/srv/localmason", "C:\\localmason\\data", "d:/localmason"])
def test_host_data_dir_accepted(tmp_path, path):
    assert load_config(write(tmp_path, top={"host_data_dir": path})).host_data_dir == path


@pytest.mark.parametrize("network", ["", "host", "none", "container:abc", "a:b", "a b", "-x"])
def test_unsafe_network_rejected(tmp_path, network):
    with pytest.raises(ConfigError, match="network"):
        load_config(write(tmp_path, top={"network": network}))


@pytest.mark.parametrize("network", ["bridge", "localmason_dev.net-1"])
def test_network_accepted(tmp_path, network):
    assert load_config(write(tmp_path, top={"network": network})).network == network


@pytest.mark.parametrize("name", ["", "1A", "A-B", "A B", "A=B", "A\n"])
def test_bad_env_name_rejected(tmp_path, name):
    with pytest.raises(ConfigError, match=r"projects\.example\.env"):
        load_config(write(tmp_path, project={"env": {name: "x"}}))


def test_env_names_accepted(tmp_path):
    env = {"_A": "1", "lower_2": "2"}
    assert load_config(write(tmp_path, project={"env": env})).projects["example"].env == env


def test_project_name_length(tmp_path):
    assert list(load_config(write(tmp_path, name="a" * 64)).projects) == ["a" * 64]
    with pytest.raises(ConfigError, match="projects"):
        load_config(write(tmp_path, name="a" * 65))


def test_version_changes_with_image_setup_env_and_limits(tmp_path):
    def version(**change):
        return load_config(write(tmp_path, project=change)).projects["example"].version

    original = version()
    assert len(original) == 64
    assert version() == original
    changed = [
        version(image="sha256:" + "1" * 64),
        version(setup=[["true"]]),
        version(env={"MODE": "test"}),
        version(cpus=2),
        version(memory="1g"),
        version(timeout=60),
        version(github="owner/other"),
    ]
    assert len({original, *changed}) == len(changed) + 1


def test_own_limits(tmp_path):
    config = load_config(EXAMPLE)

    def check(cpu, memory):
        (tmp_path / "cpu.max").write_text(cpu + "\n")
        (tmp_path / "memory.max").write_text(memory + "\n")
        check_own_limits(config, tmp_path)

    check("100000 100000", str(2 * GIB))
    check("50000 100000", str(GIB))
    for cpu, memory in [
        ("max 100000", str(2 * GIB)),
        ("200000 100000", str(2 * GIB)),
        ("100000 100000", "max"),
        ("100000 100000", str(2 * GIB + 4096)),
        ("garbage", str(2 * GIB)),
    ]:
        with pytest.raises(ConfigError):
            check(cpu, memory)


def test_own_limits_without_cgroup_files(tmp_path):
    with pytest.raises(ConfigError, match="cgroup"):
        check_own_limits(load_config(EXAMPLE), tmp_path)

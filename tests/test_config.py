import json
import tomllib
from pathlib import Path

import pytest

from localmason.server.config import ConfigError, check_own_limits, load_config

EXAMPLE = Path(__file__).parent.parent / "examples" / "localmason.toml"
GIB = 1024**3
MIB = 1024**2


def toml_value(value):
    if isinstance(value, dict):
        return "{" + ", ".join(f"{json.dumps(k)} = {toml_value(v)}" for k, v in value.items()) + "}"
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
        "workspace_limit cache_limit log_cap upload_limit unpacked_limit keep_days"
    ).split()
    assert {n: getattr(minimal, n) for n in names} == {n: getattr(example, n) for n in names}
    assert (minimal.instance, minimal.data_dir, minimal.network) == ("", Path("/data"), "bridge")
    assert minimal.projects == {}
    assert (minimal.workspace_limit, minimal.cache_limit) == (20 * GIB, 20 * GIB)
    assert (minimal.log_cap, minimal.upload_limit) == (200 * MIB, 500 * MIB)
    assert (minimal.unpacked_limit, minimal.keep_days) == (2 * GIB, 30)


def test_limits_can_be_changed(tmp_path):
    limits = {
        "max_running": 3,
        "min_free_disk": "1g",
        "workspace_limit": "2g",
        "cache_limit": "3g",
        "log_cap": "4m",
        "upload_limit": "5m",
        "unpacked_limit": 6000,
        "keep_days": 7,
    }
    c = load_config(write(tmp_path, limits=limits))
    assert (c.max_running, c.min_free_disk, c.workspace_limit) == (3, GIB, 2 * GIB)
    assert (c.cache_limit, c.log_cap, c.upload_limit) == (3 * GIB, 4 * MIB, 5 * MIB)
    assert (c.unpacked_limit, c.keep_days) == (6000, 7)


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

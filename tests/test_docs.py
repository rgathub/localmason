"""What the documentation says is held to the code."""

import re
import shlex
import tomllib
from pathlib import Path

import pytest

from localmason.client import cli
from localmason.client.snapshot import NOT_SECRET, SECRET_NAMES
from localmason.server import admin
from localmason.server import config as settings
from localmason.server.artifacts import MAX_FILES
from localmason.server.config import GIB, MIB, load_config
from localmason.server.runner import PIDS_LIMIT, SHM_SIZE, container_options

ROOT = Path(__file__).parent.parent
PAGES = (ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md")))
EXAMPLE = ROOT / "examples" / "localmason.toml"


def blocks(page, language):
    return re.findall(rf"^ *```{language}\n(.*?)^ *```$", page.read_text("utf-8"), re.M | re.S)


SETTINGS = [(page.name, text) for page in PAGES for text in blocks(page, "toml")]
COMMANDS = {
    line.strip()
    for page in PAGES
    for text in blocks(page, "text")
    for line in text.splitlines()
    if re.match(r" *localmason (?!client|server)", line)
}
ADMIN_COMMANDS = {  # what follows the program's name, also behind "docker exec localmason"
    found[1].strip()
    for page in PAGES
    for text in blocks(page, "text")
    for found in re.finditer(r"\blocalmason-admin (.*)", text)
}


def load(tmp_path, text):
    path = tmp_path / "localmason.toml"
    if "host_data_dir" not in text:
        text = f'host_data_dir = "/data"\n{text}'
    path.write_text(text, encoding="utf-8")
    return load_config(path)


@pytest.mark.parametrize(("page", "text"), [*SETTINGS, ("example", EXAMPLE.read_text("utf-8"))])
def test_the_projects_can_be_used(tmp_path, page, text):
    config = load(tmp_path, text)
    assert config.projects
    for project in config.projects.values():
        for command in (*project.setup, ("test",)):
            container_options(config, project, 1, 1, command)  # refuses what it cannot run


def test_the_example_has_the_projects_of_the_guide():
    example = tomllib.loads(EXAMPLE.read_text("utf-8"))["projects"]
    guide = {}
    for page, text in SETTINGS:
        if page == "projects.md":
            guide |= tomllib.loads(text)["projects"]
    assert {name: guide.get(name) for name in example} == example


def test_the_guide_has_every_image_and_the_projects_that_use_the_new_ones():
    text = (ROOT / "docs" / "projects.md").read_text("utf-8")
    for folder in ROOT.glob("images/*"):
        assert f"images/{folder.name}" in text, folder.name
    guide = {}
    for page, settings_text in SETTINGS:
        if page == "projects.md":
            guide |= tomllib.loads(settings_text)["projects"]
    assert {"bookwright", "aesthete", "fehrust"} <= set(guide)
    # Cargo's downloads stay for the next build, and what it compiles is gone with the build.
    for name in ("aesthete", "fehrust"):
        assert guide[name]["env"] == {
            "CARGO_HOME": "/cache/cargo",
            "CARGO_TARGET_DIR": "/work/target",
        }


def rows(heading):
    """The cells of the table under a heading, without its first two lines."""
    text = (ROOT / "docs" / "projects.md").read_text("utf-8")
    table = text.split(f"\n## {heading}\n")[1].split("\n## ")[0]
    found = [line.strip("| ").split(" | ") for line in table.splitlines() if line[:2] == "| "]
    return found[2:]


def test_the_guide_has_the_defaults(tmp_path):
    config = load(tmp_path, f'[projects.x]\nimage = "sha256:{"0" * 64}"')
    project = config.projects["x"]
    options = container_options(config, project, 1, 1, ["test"])

    def gb(size):
        return f"{size / GIB:g} GB"

    def mb(size):
        return f"{size / MIB:g} MB"

    assert {row[0]: row[1] for row in rows("Limits")} == {
        "CPUs for one build": f"{project.cpus:g}",
        "Memory for one build": gb(project.memory),
        "Time for one build": f"{project.timeout // 60} minutes",
        "Workspace of one build": gb(config.workspace_limit),
        "Package cache of a project": gb(config.cache_limit),
        "Log of one build": mb(config.log_cap),
        "Builds at once": str(config.max_running),
        "Builds that wait": f"{config.max_queued}, and {config.max_queued_each} of one user",
        "Free disk space": gb(config.min_free_disk),
        "All builds together": f"{config.build_cpus:g} CPUs and {gb(config.build_memory)}",
        "Zip of uploaded files": mb(config.upload_limit),
        "Unpacked files": gb(config.unpacked_limit),
        "Files that one build [keeps](unraid.md#files-from-builds)": (
            f"{gb(config.artifact_limit)} and {MAX_FILES:,} files"
        ),
        "Processes of one build": str(PIDS_LIMIT),
        "Shared memory (`/dev/shm`)": gb(SHM_SIZE),
        "`/tmp`": f"{re.match(r'size=([0-9]+)g,', options['tmpfs']['/tmp'])[1]} GB",
    }
    defaults = {row[0].strip("`"): row[2] for row in rows("Settings of a project")}
    assert defaults == {name: "none" for name in settings._Project.model_fields} | {
        "image": "required",
        "cpus": f"{project.cpus:g}",
        "memory": f"{project.memory // GIB}g",
        "timeout": str(project.timeout),
    }


def test_the_guide_has_the_secret_names():
    text = (ROOT / "docs" / "projects.md").read_text("utf-8").split("**Secrets.**")[1]
    refused, allowed = text.split("are allowed")[0].split("It goes by")
    assert re.findall("`(.+?)`", refused) == list(SECRET_NAMES)
    assert re.findall("`(.+?)`", allowed) == list(NOT_SECRET)


def test_the_readme_has_the_exit_codes_of_the_client():
    table = (ROOT / "README.md").read_text("utf-8").split("## Exit codes")[1].split("\n## ")[0]
    assert dict(re.findall(r"^\| (\d+) \| (.{12})", table, re.M)) == {
        "0": "The build pa",
        str(cli.SERVER_TROUBLE): "The server c",
        str(cli.TIMED_OUT): "The build ti",
        str(cli.CANCELLED): "The build wa",
        str(cli.BAD_REQUEST): "Wrong usage,",
        str(cli.NOT_FINISHED): "The build is",
        str(cli.NOT_FETCHED): "The build pa",
        str(cli.INTERRUPTED): "You stopped ",
        str(cli.TERMINATED): "The system s",
    }


def test_the_commands_are_valid():
    assert len(COMMANDS) > 10
    for line in COMMANDS:
        options = shlex.split(line)[1:]
        command = None
        if "--" in options:
            split = options.index("--")
            options, command = options[:split], options[split + 1 :]
        cli._parse("localmason", options, command)


def test_the_admin_commands_are_valid():
    assert len(ADMIN_COMMANDS) > 10
    for line in ADMIN_COMMANDS:
        admin._parse(shlex.split(line))


def test_the_compose_file_names_this_version():
    """Or an upgrade would take the name from the old image, which is needed to go back."""
    version = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]["version"]
    text = (ROOT / "docker-compose.yml").read_text("utf-8")
    assert re.findall(r"^ *image: (\S+)", text, re.M) == [f"localmason:{version}"]


def test_the_guide_keeps_changes_for_compose_out_of_the_source():
    """An upgrade deletes that folder. So each command has to name the second file as well."""
    guide = ROOT / "docs" / "unraid.md"
    commands = [
        line.strip()
        for text in blocks(guide, "text")
        for line in text.splitlines()
        if "docker compose " in line
    ]
    both = "docker compose -f source/docker-compose.yml -f docker-compose.override.yml up -d"
    assert commands and all(line.startswith(both) for line in commands)
    assert "`docker compose up" not in guide.read_text("utf-8")
    version = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]["version"]
    examples = blocks(guide, "yaml")
    assert examples and all(f"image: localmason:{version}\n" in text for text in examples)


def test_links_between_the_pages():
    for page in PAGES:
        for target, anchor in re.findall(
            r"\]\((?!http)([^)#]*)#?([^)]*)\)", page.read_text("utf-8")
        ):
            other = (page.parent / target).resolve() if target else page
            assert other.exists(), f"{page.name}: {target}"
            if anchor:
                titles = re.findall(r"^#+ (.*)$", other.read_text("utf-8"), re.M)
                names = {re.sub(r"[^\w -]", "", t).lower().replace(" ", "-") for t in titles}
                assert anchor in names, f"{page.name}: {target}#{anchor}"

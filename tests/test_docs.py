"""What the documentation says is held to the code."""

import re
import shlex
import tomllib
from pathlib import Path

import pytest

from localmason.client import cli
from localmason.server.config import load_config
from localmason.server.runner import container_options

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


def test_the_readme_has_the_exit_codes_of_the_client():
    table = (ROOT / "README.md").read_text("utf-8").split("## Exit codes")[1].split("\n## ")[0]
    assert dict(re.findall(r"^\| (\d+) \| (.{12})", table, re.M)) == {
        "0": "The build pa",
        str(cli.SERVER_TROUBLE): "The server c",
        str(cli.TIMED_OUT): "The build ti",
        str(cli.CANCELLED): "The build wa",
        str(cli.BAD_REQUEST): "Wrong usage,",
        str(cli.NOT_FINISHED): "The build is",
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

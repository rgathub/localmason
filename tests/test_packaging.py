"""What gets into the packages, which may be published, and into the image."""

import re
import shutil
import socket
import subprocess
import tarfile
import tomllib
import zipfile
from pathlib import Path

import pytest

from localmason.server.pages import FILES

ROOT = Path(__file__).parent.parent
SETTINGS = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))
SENT = (
    *("src", "tests", "docs", "examples", "images"),
    *("README.md", "LICENSE", "uv.lock", "Dockerfile", ".dockerignore"),
)
ADDED = ("PKG-INFO", "pyproject.toml", ".gitignore")  # by hatchling itself
PRIVATE = (
    "server.env",
    "localmason.toml",
    "notes.txt",
    ".superpowers/notes.md",
    ".hidden/key.txt",
    "docs/server.env",
)


def build(folder, kind):
    """Build a package of a folder and return its path."""
    if shutil.which("uv") is None:
        pytest.skip("uv is not installed")
    try:
        socket.create_connection(("pypi.org", 443), 5).close()
    except OSError as error:
        pytest.skip(f"there is no network to get the build tool from: {error}")
    out = folder.parent / "out"
    command = ["uv", "build", f"--{kind}", "--out-dir", out, folder]
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == 0, result.stderr
    [package] = [path for path in out.iterdir() if path.suffix in (".gz", ".whl")]
    return package


def copy(names, folder):
    folder.mkdir()
    for name in names:
        if (ROOT / name).is_dir():
            shutil.copytree(
                ROOT / name, folder / name, ignore=shutil.ignore_patterns("__pycache__")
            )
        else:
            shutil.copy(ROOT / name, folder / name)


def test_the_source_package_holds_nothing_private(tmp_path):
    folder = tmp_path / "copy"
    copy((*SENT, "pyproject.toml", ".gitignore"), folder)
    for name in PRIVATE:
        path = folder / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("private\n")
    with tarfile.open(build(folder, "sdist")) as package:
        names = {name.partition("/")[2] for name in package.getnames()}
    assert names.isdisjoint(PRIVATE)
    assert {name.partition("/")[0] for name in names} == {*SENT, *ADDED}


def test_the_image_gets_all_that_the_package_is_made_from(tmp_path):
    """The image is built from what .dockerignore lets through and the Dockerfile copies."""
    allowed = {
        line[1:]
        for line in (ROOT / ".dockerignore").read_text("utf-8").splitlines()
        if line.startswith("!")
    }
    copied = {
        name
        for line in (ROOT / "Dockerfile").read_text("utf-8").splitlines()
        if line.startswith("COPY ") and "--from" not in line
        for name in line.split()[1:-1]
    }
    assert copied == allowed
    copy(copied, tmp_path / "context")
    with zipfile.ZipFile(build(tmp_path / "context", "wheel")) as package:
        [licence] = [name for name in package.namelist() if name.endswith("/licenses/LICENSE")]
        assert package.read(licence) == (ROOT / "LICENSE").read_bytes()
        [about] = [name for name in package.namelist() if name.endswith("/METADATA")]
        assert "License-Expression: MIT" in package.read(about).decode().splitlines()
    assert SETTINGS["project"]["readme"] in copied


def test_the_wheel_has_the_page(tmp_path):
    copy(("src", "pyproject.toml", "README.md", "LICENSE"), tmp_path / "copy")
    with zipfile.ZipFile(build(tmp_path / "copy", "wheel")) as package:
        for name, _ in FILES.values():
            path = f"localmason/server/page/{name}"
            assert package.read(path) == (ROOT / "src" / path).read_bytes()


def test_containers_are_recognized_by_their_names():
    """Docker would give one without a name two random words."""
    files = [*ROOT.glob("tools/*.sh"), *ROOT.glob("docs/*.md"), *ROOT.glob("*.md")]
    files += [*ROOT.glob(".github/workflows/*.yml"), *ROOT.glob("images/**/*.md")]
    found = []
    for file in files:
        text = file.read_text("utf-8").replace("\\\n", " ")
        for line in text.splitlines():
            if "docker run " in line or "docker create " in line:
                found.append(line)
                assert re.search(r'--name "?(localmason|\$name)', line), f"{file.name}: {line}"
    assert len(found) >= 4
    assert "\nname=localmason-" in (ROOT / "tools/check_image.sh").read_text("utf-8")
    assert "container_name: localmason\n" in (ROOT / "docker-compose.yml").read_text("utf-8")

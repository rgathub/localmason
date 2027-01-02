"""The fuzz targets in fuzz/ work, on every system: Atheris itself runs on Linux only."""

import importlib
import random
from pathlib import Path

import pytest

from localmason import source
from localmason.client import files

FOLDER = Path(__file__).parent.parent / "fuzz"
TARGETS = sorted(path.stem for path in FOLDER.glob("fuzz_*.py"))
RANDOM = 200


def changed(seed: bytes, chance: random.Random) -> bytes:
    """A seed with a few bytes replaced, added or left out, which gets further than noise."""
    data = bytearray(seed)
    for _ in range(chance.randint(1, 4)):
        start = chance.randrange(len(data) + 1)
        end = start + chance.choice((0, 1, 1, 2, 8))
        data[start:end] = chance.randbytes(chance.choice((0, 1, 1, 2)))
    return bytes(data)


def inputs(seeds: list[bytes]):
    yield b""
    yield from seeds
    chance = random.Random(0)  # the same inputs in every run
    for number in range(RANDOM):
        if number % 2:
            yield changed(chance.choice(seeds), chance)
        else:
            yield chance.randbytes(chance.randrange(200))


def test_there_are_targets():
    names = {"fuzz_files", "fuzz_gittree", "fuzz_packages", "fuzz_protocol", "fuzz_zip"}
    assert names <= set(TARGETS)


@pytest.mark.parametrize("kind", ["absolute", "climbing"])
def test_the_zip_target_notices_a_path_that_leads_outside(kind, tmp_path, monkeypatch):
    """Also one that would be written where the target does not look: it sees the name first."""
    monkeypatch.syspath_prepend(str(FOLDER))
    target = importlib.import_module("fuzz_zip")
    monkeypatch.setattr(source._Tree, "add", lambda *args: None)  # no check of any path
    outside = tmp_path / "outside"
    climbing = "../" * 5 + "localmason-fuzz-outside"  # past all the folders that it looks at
    name = outside.as_posix() if kind == "absolute" else climbing
    with pytest.raises(AssertionError, match="leads outside"):
        target.one_input(target._zip((name, 0o100644, b"x")))
    assert not outside.exists()


@pytest.mark.parametrize(
    "name",
    ["out/" + "../" * 8 + "localmason-fuzz-outside", "out/../keep.log", "out/.git/config"],
)
def test_the_files_target_notices_a_name_that_is_not_checked(name, monkeypatch):
    monkeypatch.syspath_prepend(str(FOLDER))
    target = importlib.import_module("fuzz_files")
    monkeypatch.setattr(files, "_check_name", lambda path: None)
    with pytest.raises(AssertionError, match="is not a name to write"):
        target.one_input(target._zip((name, b"x")))


@pytest.mark.parametrize("first, second", [('"demo"', "[]"), ("[]", '"demo"'), ("[]", "[]")])
def test_the_packages_target_takes_a_list_that_is_there_twice(first, second, monkeypatch):
    """Python reads the last one, and the proxy the first, which it may refuse."""
    monkeypatch.syspath_prepend(str(FOLDER))
    target = importlib.import_module("fuzz_packages")
    for name in ("files", "versions"):
        target.one_input(f'{{"{name}": {first}, "{name}": {second}}}'.encode())
    for page in (b"[]", b"1", b"null", b'"files"'):
        target.one_input(page)


@pytest.mark.parametrize("name", TARGETS)
def test_a_target_takes_its_inputs(name, monkeypatch):
    monkeypatch.syspath_prepend(str(FOLDER))  # for the targets and what they share
    target = importlib.import_module(name)
    assert target.SEEDS
    for data in inputs(target.SEEDS):
        try:
            target.one_input(data)
        except Exception as error:
            raise AssertionError(f"{name} failed on {data!r}") from error

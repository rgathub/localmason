"""What the fuzz targets share: how Atheris runs one of them.

A target has one_input(data), which raises only for a fault, and SEEDS, inputs that get far into
the code. tests/test_fuzz_targets.py runs both on every system. Atheris runs on Linux only:

    uv run --group fuzz python fuzz/fuzz_zip.py -max_total_time=120
"""

import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path


def run(one_input: Callable[[bytes], None], seeds: Sequence[bytes]) -> None:
    """Fuzz until libFuzzer ends the process. The arguments of the program are libFuzzer's."""
    import atheris  # not there on Windows, where the targets are still tested

    atheris.instrument_all()  # so that it learns from what an input reaches
    arguments = list(sys.argv)
    # A file is an input to run again, and libFuzzer takes no folder beside it.
    if not any(Path(argument).is_file() for argument in arguments[1:]):
        corpus = Path(tempfile.mkdtemp(prefix="corpus-"))  # where it also writes what it finds
        for number, seed in enumerate(seeds):
            (corpus / f"seed-{number}").write_bytes(seed)
        arguments.append(str(corpus))
    atheris.Setup(arguments, one_input)
    atheris.Fuzz()

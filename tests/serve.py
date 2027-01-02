"""Runs the server's own main() for test_app.py, without Docker and container limits.

A line on standard input stops it as the stop signal does, which Windows cannot send.
"""

import os
import signal
import sys
import threading
from functools import partial
from pathlib import Path

from fakes import FakeRunner

from localmason.server import app, workspace

HANG = bool(os.environ.get("TEST_HANG"))


class Runner(FakeRunner):
    def __init__(self, config):
        super().__init__()

    def labelled(self):
        if HANG:
            threading.Event().wait()
        return super().labelled()

    def healthy(self):
        if HANG:
            threading.Event().wait()
        return True


def stop_when_told():
    if sys.stdin.readline():
        signal.raise_signal(signal.SIGTERM)


if __name__ == "__main__":
    app.DockerRunner = Runner
    workspace._give = lambda path, owner=None: None  # which only root may do
    if cgroup := os.environ.get("TEST_CGROUP"):
        app.check_own_limits = partial(app.check_own_limits, cgroup=Path(cgroup))
    else:
        app.check_own_limits = lambda config: None
    threading.Thread(target=stop_when_told, daemon=True).start()
    sys.exit(app.main())

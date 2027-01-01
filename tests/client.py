"""Runs the client for test_cli.py in a process of its own, with shorter times.

With --interruptible as its first argument it runs the client as a child, sends it as many Ctrl+C
as a line on standard input says, and ends as it does.
"""

import json
import os
import signal
import subprocess
import sys
import threading
import time

from localmason.client import cli
from localmason.client.api import Timing


def send_interrupts():
    for _ in range(int(sys.stdin.readline() or 0)):
        if os.name == "nt":
            import ctypes

            ctypes.windll.kernel32.GenerateConsoleCtrlEvent(0, 0)  # to all of this console
        else:
            os.killpg(0, signal.SIGINT)
        time.sleep(0.02)


def run_child():
    """Needs a console or process group of its own, or others get the Ctrl+C as well."""
    if os.name == "nt":
        import ctypes

        ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)  # or it may be ignored
    signal.signal(signal.SIGINT, lambda *_: None)  # which the child does not inherit
    child = subprocess.Popen([sys.executable, __file__, *sys.argv[2:]], stdin=subprocess.DEVNULL)
    threading.Thread(target=send_interrupts, daemon=True).start()
    while True:
        try:
            return child.wait(0.05)
        except subprocess.TimeoutExpired:
            pass


if __name__ == "__main__":
    if sys.argv[1:2] == ["--interruptible"]:
        sys.stdout.flush()
        os._exit(run_child() & 0x7FFFFFFF)  # not held up by the thread that reads
    sys.argv[0] = os.environ.get("TEST_NAME", "localmason")
    cli.TIMING = Timing(**json.loads(os.environ.get("TEST_TIMING", "{}")))
    sys.exit(cli.main())

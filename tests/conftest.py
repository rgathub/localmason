"""For all tests: nothing is forced through to the disk.

That only matters when the power fails, which no test can try. With many tests at the same time
all of them would wait for the disk, and run into their time limits.
"""

import os

import pytest

from localmason.server import database


@pytest.fixture(autouse=True, scope="session")
def _no_waiting_for_the_disk():
    def checked_only(number):
        os.fstat(number)  # so that a closed file is still refused

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "fsync", checked_only)
        connect = database.sqlite3.connect

        def quick(*args, **options):
            connection = connect(*args, **options)
            connection.execute("PRAGMA synchronous = OFF")
            return connection

        patch.setattr(database.sqlite3, "connect", quick)
        yield

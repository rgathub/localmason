import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone

import old_database
import pytest
from test_store import at_once

from localmason.server import database
from localmason.server.database import Database, utc
from localmason.server.store import Store

ARTIFACT = [
    f"artifact_{name}" for name in "name size files skipped sha256 expires_at attempts".split()
]


@pytest.fixture
def path(tmp_path):
    return tmp_path / "localmason.db"


@pytest.fixture
def db(path):
    with closing(Database(path)) as db:
        yield db


def contents(path):
    """The version, the SQL of each table and index, and all rows of each table."""
    with closing(sqlite3.connect(path)) as db:
        schema = db.execute("SELECT name, type, sql FROM sqlite_schema ORDER BY name").fetchall()
        tables = [name for name, kind, _ in schema if kind == "table"]
        rows = {name: db.execute(f'SELECT * FROM "{name}"').fetchall() for name in tables}
        return db.execute("PRAGMA user_version").fetchone(), schema, rows


def old_builds(path):
    """The builds in all columns from before accounts."""
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        rows = [dict(row) for row in db.execute("SELECT * FROM builds ORDER BY id")]
    for row in rows:
        for name in (
            "user_id",
            "key_id",
            "rank",
            "passed",
            "artifacts_reason",
            "packages",
            "boot_id",
            *ARTIFACT,
        ):
            row.pop(name, None)
    return rows


def test_an_old_database_keeps_keys_and_builds(path):
    keys = old_database.make(path)
    before = old_builds(path)
    with closing(Store(path)) as store:
        for name, key in keys.items():
            caller = store.accounts.identify(key)
            assert (caller.client, caller.sees_all, caller.user) == (name, True, None)
        assert [build.state for build in store.list(caller)] == ["queued", "running", "passed"]
        assert [(key.name, key.user) for key in store.accounts.keys()] == [
            ("laptop", None),
            ("desktop", None),
        ]
        assert store.accounts.keys()[1].created_at == datetime(2026, 12, 1, 1, tzinfo=UTC)
    assert len(before) == 3 and old_builds(path) == before
    assert contents(path)[0] == (6,)


def test_the_upgrade_finds_the_key_of_each_old_build(path):
    """As well as that can be known: an older build was sent with an earlier key of that name."""
    old_database.make(path)
    with closing(sqlite3.connect(path, autocommit=True)) as db:
        db.execute("UPDATE keys SET created_at = (SELECT created_at FROM builds WHERE id = 2)")
        db.execute("UPDATE builds SET client = 'revoked' WHERE id = 3")
    with closing(Store(path)) as store:
        [laptop] = [key.id for key in store.accounts.keys() if key.name == "laptop"]
        rows = store.db.rows("SELECT key_id FROM builds ORDER BY id")
        assert [row["key_id"] for row in rows] == [None, laptop, None]


def test_an_older_database_gets_the_queue(path, monkeypatch):
    """One of version 1, which has accounts and no order of the queue but that of arrival."""
    old_database.make(path)
    with monkeypatch.context() as patch:
        patch.setattr(database, "_UPGRADES", database._UPGRADES[:1])
        with closing(Database(path)) as db:
            names = [row["name"] for row in db.rows("PRAGMA table_info(builds)")]
            others = ", ".join(f'"{name}"' for name in names if name not in ("id", "request_id"))
            for request_id in ("a", "b"):
                db.execute(
                    f"INSERT INTO builds (request_id, {others}) "
                    f"SELECT ?, {others} FROM builds WHERE id = 3",
                    (request_id,),
                )
    assert contents(path)[0] == (1,)
    with closing(Store(path)) as store:
        assert [(build.id, build.position) for build in store.queued()] == [(3, 1), (4, 2), (5, 3)]
        assert store.paused() is None
    assert contents(path)[0] == (6,)


def test_a_database_with_a_queue_gets_the_files(path, monkeypatch):
    """One of version 2. Its builds, also the one that runs, have no pass that is stored."""
    old_database.make(path)
    with monkeypatch.context() as patch:
        patch.setattr(database, "_UPGRADES", database._UPGRADES[:2])
        Database(path).close()
    assert contents(path)[0] == (2,)
    with closing(Store(path)) as store:
        for build_id in (1, 2, 3):
            view = store.get(build_id)
            assert not store.internal(build_id).passed
            assert (view.artifacts, view.artifacts_reason) == (None, None)
            assert view.artifacts_requested == []
    assert contents(path)[0] == (6,)


def test_builds_from_before_the_package_cache_are_undecided(path, monkeypatch):
    """One of version 4."""
    old_database.make(path)
    with monkeypatch.context() as patch:
        patch.setattr(database, "_UPGRADES", database._UPGRADES[:4])
        Database(path).close()
    assert contents(path)[0] == (4,)
    with closing(Store(path)) as store:
        assert [store.internal(build_id).packages for build_id in (1, 2, 3)] == [None] * 3


def test_a_database_gets_the_cleanups(path, monkeypatch):
    """One of version 5."""
    old_database.make(path)
    with monkeypatch.context() as patch:
        patch.setattr(database, "_UPGRADES", database._UPGRADES[:5])
        Database(path).close()
    assert contents(path)[0] == (5,)
    with closing(Store(path)) as store:
        assert store.cleanups() == set() and store.cache_uses() == {}
        assert store.loaded_images() is None
        # Nor is it known during which run of the machine the last step of a build started.
        assert [store.internal(build_id).boot_id for build_id in (1, 2, 3)] == [None] * 3
        assert [store.get(build_id).state for build_id in (1, 2, 3)] == [
            "passed",
            "running",
            "queued",
        ]


def tables(path):
    """The columns of each table and the names of the indexes."""
    with closing(Database(path)) as db:
        found = db.rows("SELECT name, type FROM sqlite_schema ORDER BY name")
        return {
            name: [tuple(row) for row in db.rows(f'PRAGMA table_info("{name}")')]
            for name, _ in found
        }


def test_a_new_database_is_like_an_upgraded_one(path, tmp_path):
    old_database.make(tmp_path / "old.db")
    assert tables(path) == tables(tmp_path / "old.db")
    indexes = {"builds_queue", "builds_state", "keys_name"}
    assert indexes | {
        "builds",
        "cache_uses",
        "cleanups",
        "keys",
        "loaded",
        "pause",
        "sessions",
        "users",
    } <= set(tables(path))


def test_opening_twice_changes_nothing(path):
    old_database.make(path)
    Database(path).close()
    before = contents(path)
    Database(path).close()
    assert contents(path) == before


def test_two_processes_upgrade_at_once(tmp_path):
    for attempt in range(10):
        path = tmp_path / f"{attempt}.db"
        old_database.make(path)
        for db in at_once(lambda path=path: Database(path), lambda path=path: Database(path)):
            assert len(db.rows("SELECT * FROM keys")) == 2
            db.close()


def test_an_upgrade_that_breaks_off_leaves_the_old_database(path, monkeypatch):
    """Wherever it breaks off, the last statement included."""
    old_database.make(path)
    before = contents(path)
    execute = Database.execute
    ran = []

    def fail_at(last):
        def run(self, sql, params=()):
            ran.append(sql)
            if len(ran) == last:
                raise sqlite3.OperationalError("database or disk is full")
            return execute(self, sql, params)

        return run

    for last in range(1, 100):
        ran.clear()
        monkeypatch.setattr(Database, "execute", fail_at(last))
        try:
            Database(path).close()
        except sqlite3.OperationalError:
            assert contents(path) == before
            failed = ran[-1]
        else:
            break
    assert last > 5 and failed == "PRAGMA user_version = 6"
    assert contents(path)[0] == (6,) and len(contents(path)[2]["keys"]) == 2


def test_a_process_that_dies_in_the_upgrade_leaves_the_old_database(path):
    old_database.make(path)
    before = contents(path)
    program = (
        "import os, sys\n"
        "from localmason.server.database import Database\n"
        "execute = Database.execute\n"
        "def run(self, sql, params=()):\n"
        "    execute(self, sql, params)\n"
        "    if 'user_version' in sql:\n"
        "        os._exit(42)\n"
        "Database.execute = run\n"
        "Database(sys.argv[1])\n"
    )
    assert subprocess.run([sys.executable, "-c", program, str(path)]).returncode == 42
    assert contents(path) == before
    with closing(Database(path)) as db:
        assert len(db.rows("SELECT * FROM keys")) == 2


def test_a_newer_database_is_refused(path):
    old_database.make(path)
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA user_version = 7")
    before = contents(path)
    with pytest.raises(sqlite3.DatabaseError, match="newer version of LocalMason"):
        Database(path)
    assert contents(path) == before


def insert(db, name):
    db.execute("INSERT INTO user_projects VALUES (1, ?)", (name,))


def names(db):
    return [row["project"] for row in db.rows("SELECT project FROM user_projects")]


def test_a_transaction_is_all_or_nothing(db, path):
    with db.transaction():
        insert(db, "a")
        insert(db, "b")
    with pytest.raises(ZeroDivisionError), db.transaction():
        insert(db, "c")
        raise ZeroDivisionError
    assert names(db) == ["a", "b"]
    with closing(Database(path)) as other:
        assert names(other) == ["a", "b"]


def test_an_inner_transaction_belongs_to_the_outer_one(db, path):
    with pytest.raises(ZeroDivisionError), db.transaction():
        insert(db, "a")
        with db.transaction():
            insert(db, "b")
        with closing(sqlite3.connect(path)) as other:
            assert other.execute("SELECT * FROM user_projects").fetchall() == []
        raise ZeroDivisionError
    assert names(db) == []
    with db.transaction(), db.transaction():
        insert(db, "c")
    assert names(db) == ["c"]


def test_a_transaction_sees_what_another_process_has_written(db, path):
    """It waits for the other's transaction before it reads anything."""
    with closing(Database(path)) as other:

        def add(db):
            with db.transaction():
                insert(db, f"p{len(names(db))}")

        for _ in range(20):
            at_once(lambda: add(db), lambda: add(other))
    assert len(names(db)) == 40


def test_times_compare_as_text():
    time = datetime(2027, 1, 1, 12, tzinfo=timezone(timedelta(hours=-5)))
    assert utc(time) == "2027-01-01T17:00:00.000000+00:00"
    with pytest.raises(ValueError, match="time zone"):
        utc(datetime(2027, 1, 1))

"""The database as the server made it before accounts, with its own SQL, to test upgrades with."""

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

BUILDS = """
CREATE TABLE IF NOT EXISTS builds ("id" INTEGER PRIMARY KEY AUTOINCREMENT,
"request_id" TEXT NOT NULL UNIQUE, "request" TEXT NOT NULL, "project" TEXT NOT NULL,
"command" TEXT NOT NULL, "state" TEXT NOT NULL, "source_kind" TEXT NOT NULL, "repo" TEXT,
"commit" TEXT, "tree" TEXT, "dirty" INTEGER NOT NULL, "config_version" TEXT NOT NULL,
"client" TEXT NOT NULL, "waiting_reason" TEXT, "created_at" TEXT NOT NULL, "started_at" TEXT,
"finished_at" TEXT, "exit_code" INTEGER, "reason" TEXT, "step" TEXT, "progress" INTEGER,
"progress_message" TEXT, "log_size" INTEGER NOT NULL DEFAULT 0,
"log_cut" INTEGER NOT NULL DEFAULT 0, "step_index" INTEGER NOT NULL DEFAULT 0,
"step_log_offset" INTEGER NOT NULL DEFAULT 0, "cancel_requested" INTEGER NOT NULL DEFAULT 0,
"cpus" REAL, "memory" INTEGER, "timeout" INTEGER, "stop_cause" TEXT,
"stopping" INTEGER NOT NULL DEFAULT 0)
"""
INDEX = "CREATE INDEX IF NOT EXISTS builds_state ON builds (state, id)"
KEYS = (
    "CREATE TABLE IF NOT EXISTS keys "
    "(name TEXT PRIMARY KEY, hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL)"
)


def _time(hour: int) -> str:
    return f"2026-12-01T{hour:02}:00:00.000000+00:00"


def _build(state: str, hour: int, **fields) -> dict:
    request_id = str(uuid4())
    source = {"kind": "files", "tree": "a" * 40, "head": None, "dirty": True}
    request = {"request_id": request_id, "project": "example", "command": ["pytest"]}
    return {
        "request_id": request_id,
        "request": json.dumps(request | {"source": source}),
        "project": "example",
        "command": json.dumps(["pytest"]),
        "state": state,
        "source_kind": "files",
        "tree": "a" * 40,
        "dirty": 1,
        "config_version": "v1",
        "client": "laptop",
        "created_at": _time(hour),
        **fields,
    }


def make(path: Path) -> dict[str, str]:
    """Two keys, returned by name, and a passed, a running and a queued build of the laptop."""
    keys = {name: f"lm_{name:x<43}" for name in ("laptop", "desktop")}
    started = {"started_at": _time(11), "cpus": 2.0, "memory": 1024, "timeout": 60}
    builds = [
        _build("passed", 10, **started, finished_at=_time(12), exit_code=0, log_size=5),
        _build("running", 11, **started, step="test", step_index=1, step_log_offset=7),
        _build("queued", 12, waiting_reason="other builds run"),
    ]
    with closing(sqlite3.connect(path, autocommit=True)) as db:
        for sql in ("PRAGMA journal_mode = WAL", BUILDS, INDEX, KEYS):
            db.execute(sql)
        for hour, (name, key) in enumerate(keys.items()):
            hashed = hashlib.sha256(key.encode()).hexdigest()
            db.execute("INSERT INTO keys VALUES (?, ?, ?)", (name, hashed, _time(hour)))
        for build in builds:
            columns = ", ".join(f'"{name}"' for name in build)
            marks = ", ".join("?" * len(build))
            db.execute(f"INSERT INTO builds ({columns}) VALUES ({marks})", tuple(build.values()))
    return keys

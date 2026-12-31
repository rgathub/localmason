import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

import pytest

from localmason.protocol import FINAL, BuildRequest, State
from localmason.server.store import InternalRow, Store


@pytest.fixture
def path(tmp_path):
    return tmp_path / "localmason.db"


@pytest.fixture
def store(path):
    store = Store(path)
    yield store
    store.close()


def request(project="example", command=("pytest",), request_id=None, source=None):
    return BuildRequest(
        request_id=request_id or uuid4(),
        project=project,
        command=list(command),
        source=source or {"kind": "files", "tree": "a" * 40, "head": None, "dirty": True},
    )


def add(store, *, config_version="v1", commit=None, tree="t1", client="laptop", **fields):
    view, _ = store.add(
        request(**fields), client=client, config_version=config_version, commit=commit, tree=tree
    )
    return view


def at_once(*calls):
    """Run the calls in threads that start together."""
    barrier = threading.Barrier(len(calls))

    def run(call):
        barrier.wait()
        return call()

    with ThreadPoolExecutor(len(calls)) as pool:
        return list(pool.map(run, calls))


def test_new_build(store):
    before = datetime.now(UTC)
    view = add(store, command=["python", "-c", "print('a b')"])
    assert (view.project, view.command) == ("example", ["python", "-c", "print('a b')"])
    assert (view.state, view.position, view.client) == (State.QUEUED, 1, "laptop")
    assert (view.source_kind, view.repo, view.commit, view.tree) == ("files", None, None, "t1")
    assert (view.dirty, view.config_version, view.log_size, view.log_cut) == (True, "v1", 0, False)
    assert before <= view.created_at <= datetime.now(UTC)
    assert view.created_at.utcoffset() == timedelta(0)
    unset = (
        "waiting_reason started_at finished_at exit_code reason step progress progress_message"
    ).split()
    assert [getattr(view, name) for name in unset] == [None] * len(unset)
    assert store.get(view.id) == view
    assert store.internal(view.id) == InternalRow(0, 0, False)


def test_github_build(store):
    source = {"kind": "github", "repo": "owner/name", "ref": "main"}
    view = add(store, source=source, commit="c" * 40, tree=None)
    assert (view.source_kind, view.repo) == ("github", "owner/name")
    assert (view.commit, view.tree, view.dirty) == ("c" * 40, None, False)


def test_unknown_build(store):
    assert store.get(1) is None
    with pytest.raises(KeyError):
        store.internal(1)
    with pytest.raises(KeyError):
        store.update(1, step="x")
    assert store.finish(1, State.PASSED) is False


def test_same_request_id_returns_the_same_build(store):
    request_id = uuid4()
    first, new = store.add(
        request(request_id=request_id), client="a", config_version="v1", commit=None, tree="t1"
    )
    second, newer = store.add(
        request(request_id=request_id, project="other"),
        client="b",
        config_version="v2",
        commit=None,
        tree="t2",
    )
    assert (new, newer) == (True, False)
    assert second == first
    assert store.list() == [first]


def test_same_request_id_at_once(path):
    stores = [Store(path) for _ in range(4)]
    for _ in range(10):
        repeated = request()

        def submit(store, repeated=repeated):
            return store.add(repeated, client="a", config_version="v1", commit=None, tree="t1")

        results = at_once(*(lambda s=s: submit(s) for s in stores + stores))
        assert sorted(new for _, new in results) == [False] * 7 + [True]
        assert len({view.id for view, _ in results}) == 1
    assert len(stores[0].list()) == 10
    for store in stores:
        store.close()


def test_the_whole_request_is_kept(store):
    source = {"kind": "github", "repo": "owner/name", "ref": "main"}
    sent = request(command=["sh", "-c", "é"], source=source)
    view, _ = store.add(sent, client="laptop", config_version="v1", commit="c1", tree=None)
    assert store.by_request_id(sent.request_id) == view
    assert store.request(view.id) == sent.model_dump(mode="json")
    assert store.by_request_id(uuid4()) is None
    with pytest.raises(KeyError):
        store.request(99)


def test_the_limits_a_build_was_started_with(store):
    build_id = add(store).id
    store.update(build_id, state=State.PREPARING, cpus=6.5, memory=2**40, timeout=1800)
    assert store.internal(build_id) == InternalRow(0, 0, False, 6.5, 2**40, 1800)


def test_why_a_build_is_being_stopped(store):
    build_id = add(store).id
    row = store.internal(build_id)
    assert row.stop_cause is None and row.stopping is False
    store.update(build_id, stop_cause="timeout")
    assert not store.internal(build_id).stopping
    store.update(build_id, stop_cause="timeout", stopping=True)
    row = store.internal(build_id)
    assert row.stop_cause == "timeout" and row.stopping is True


def test_queue_positions(store):
    ids = [add(store).id for _ in range(3)]
    assert [(b.id, b.position) for b in store.queued()] == list(zip(ids, [1, 2, 3], strict=True))
    assert [store.get(i).position for i in ids] == [1, 2, 3]

    assert store.update(ids[0], state=State.PREPARING).position is None
    assert [(b.id, b.position) for b in store.queued()] == [(ids[1], 1), (ids[2], 2)]
    # A filtered or shortened list still counts the whole queue.
    assert [(b.id, b.position) for b in store.list(limit=1)] == [(ids[2], 2)]


def test_active(store):
    ids = [add(store).id for _ in range(4)]
    store.update(ids[2], state=State.RUNNING)
    store.update(ids[1], state=State.PREPARING)
    store.finish(ids[3], State.PASSED)
    assert [b.id for b in store.active()] == [ids[1], ids[2]]


def test_list_is_newest_first_and_filtered(store):
    ids = [add(store, project=p).id for p in ("a", "b", "a")]
    store.finish(ids[0], State.FAILED)
    assert [b.id for b in store.list()] == ids[::-1]
    assert [b.id for b in store.list(project="a")] == [ids[2], ids[0]]
    assert [b.id for b in store.list(state=State.QUEUED)] == [ids[2], ids[1]]
    assert [b.id for b in store.list(project="a", state=State.FAILED)] == [ids[0]]
    assert [b.id for b in store.list(limit=2)] == [ids[2], ids[1]]


def test_list_shows_twenty_by_default(store):
    for _ in range(21):
        add(store)
    assert len(store.list()) == 20


def test_update(store):
    build_id = add(store, tree=None).id
    started = datetime(2030, 1, 2, 12, 30, tzinfo=timezone(timedelta(hours=2)))
    view = store.update(
        build_id,
        state=State.RUNNING,
        started_at=started,
        tree="t9",
        step="setup 1",
        progress=40,
        progress_message="compiling",
        waiting_reason="low disk",
        log_size=12,
        log_cut=True,
        step_index=1,
        step_log_offset=7,
        cancel_requested=True,
    )
    assert (view.state, view.tree, view.step) == (State.RUNNING, "t9", "setup 1")
    assert (view.progress, view.progress_message, view.waiting_reason) == (
        40,
        "compiling",
        "low disk",
    )
    assert (view.log_size, view.log_cut) == (12, True)
    assert view.started_at == started
    assert view.started_at.utcoffset() == timedelta(0)
    assert store.internal(build_id) == InternalRow(1, 7, True)
    assert store.update(build_id) == view


@pytest.mark.parametrize(
    "column",
    (
        "position nonsense id request_id project command source_kind repo commit dirty "
        "config_version client created_at finished_at exit_code reason"
    ).split()
    + ["state = 'x', step"],
)
def test_update_refuses_other_columns(store, column):
    view = add(store)
    with pytest.raises(ValueError, match="cannot update"):
        store.update(view.id, **{column: 1, "step": "x"})
    assert store.get(view.id) == view


def test_naive_times_are_refused(store):
    build_id = add(store).id
    with pytest.raises(ValueError, match="time zone"):
        store.update(build_id, started_at=datetime(2030, 1, 1))
    with pytest.raises(ValueError, match="time zone"):
        store.delete_older_than(datetime(2030, 1, 1))


@pytest.mark.parametrize("state", sorted(FINAL) + ["passed"])
def test_update_cannot_finish_a_build(store, state):
    view = add(store)
    with pytest.raises(ValueError, match="finish"):
        store.update(view.id, state=state, step="x")
    assert store.get(view.id) == view


@pytest.mark.parametrize("state", ["done", "RUNNING", "", None])
def test_update_refuses_an_unknown_state(store, state):
    view = add(store)
    with pytest.raises(ValueError, match="State"):
        store.update(view.id, state=state, step="x")
    # Still readable, so nothing was written.
    assert store.get(view.id) == view


@pytest.mark.parametrize("state", [State.QUEUED, State.RUNNING])
def test_update_cannot_leave_a_final_state(store, state):
    build_id = add(store).id
    store.finish(build_id, State.CANCELLED)
    before = store.get(build_id)
    assert store.update(build_id, state=state, step="late") == before
    # The engine may still record other things about a finished build.
    assert store.update(build_id, log_size=5).log_size == 5


@pytest.mark.parametrize("state", sorted(FINAL))
def test_finish(store, state):
    build_id = add(store).id
    store.update(build_id, waiting_reason="low disk")
    assert store.finish(build_id, state, exit_code=3, reason="why") is True
    view = store.get(build_id)
    assert (view.state, view.exit_code, view.reason) == (state, 3, "why")
    assert (view.position, view.waiting_reason) == (None, None)
    assert view.created_at <= view.finished_at <= datetime.now(UTC)


def test_finish_on_a_final_build_changes_nothing(store):
    build_id = add(store).id
    store.finish(build_id, State.FAILED, exit_code=2)
    before = store.get(build_id)
    assert store.finish(build_id, State.PASSED, exit_code=0, reason="again") is False
    assert store.get(build_id) == before


def test_finish_needs_a_final_state(store):
    build_id = add(store).id
    with pytest.raises(ValueError, match="final"):
        store.finish(build_id, State.RUNNING)
    assert store.get(build_id).state == State.QUEUED


def test_only_one_of_two_finishes_wins(path):
    # Separate connections, so only the database itself can settle the race.
    first, second = Store(path), Store(path)
    for _ in range(20):
        build_id = add(first).id
        won = at_once(
            lambda i=build_id: first.finish(i, State.PASSED),
            lambda i=build_id: second.finish(i, State.CANCELLED),
        )
        assert sorted(won) == [False, True]
        assert first.get(build_id).state == (State.PASSED if won[0] else State.CANCELLED)
    first.close()
    second.close()


def passed(store, **fields):
    view = add(store, **fields)
    store.finish(view.id, State.PASSED, exit_code=0)
    return view.id


def test_find_pass_returns_the_newest_pass(store):
    passed(store, command=["pytest", "-q"])
    newest = passed(store, command=["pytest", "-q"])
    assert store.find_pass("example", "t1", ["pytest", "-q"], "v1") == store.get(newest)


@pytest.mark.parametrize(
    "project, tree, command, version",
    [
        ("other", "t1", ["pytest", "-q"], "v1"),
        ("example", "t2", ["pytest", "-q"], "v1"),
        ("example", "t1", ["pytest"], "v1"),
        ("example", "t1", ["pytest -q"], "v1"),
        ("example", "t1", ["-q", "pytest"], "v1"),
        ("example", "t1", ["pytest", "-q"], "v2"),
    ],
)
def test_find_pass_wants_an_exact_match(store, project, tree, command, version):
    passed(store, command=["pytest", "-q"])
    assert store.find_pass(project, tree, command, version) is None


@pytest.mark.parametrize("state", sorted(set(State) - {State.PASSED}))
def test_find_pass_ignores_builds_that_did_not_pass(store, state):
    build_id = add(store).id
    if state in FINAL:
        store.finish(build_id, state)
    else:
        store.update(build_id, state=state)
    assert store.find_pass("example", "t1", ["pytest"], "v1") is None


def set_finished_at(path, build_id, when):
    """Age a build, which the store itself offers no way to do."""
    db = sqlite3.connect(path)
    with db:
        text = when.isoformat(timespec="microseconds")
        db.execute("UPDATE builds SET finished_at = ? WHERE id = ?", (text, build_id))
    db.close()


def test_delete_older_than(store, path):
    old, recent, unfinished = add(store), add(store), add(store)
    now = datetime.now(UTC)
    store.finish(old.id, State.PASSED)
    store.finish(recent.id, State.FAILED)
    set_finished_at(path, old.id, now - timedelta(days=31))
    store.update(unfinished.id, state=State.RUNNING, started_at=now - timedelta(days=40))
    cutoff = (now - timedelta(days=30)).astimezone(timezone(timedelta(hours=-5)))
    assert store.delete_older_than(cutoff) == [old.id]
    assert [b.id for b in store.list()] == [unfinished.id, recent.id]
    assert store.delete_older_than(now + timedelta(days=1)) == [recent.id]
    assert [b.id for b in store.list()] == [unfinished.id]


def test_ids_are_not_reused(store):
    first = passed(store)
    store.delete_older_than(datetime.now(UTC) + timedelta(days=1))
    assert add(store).id > first


def test_data_survives_reopening(path):
    store = Store(path)
    view = add(store)
    store.update(view.id, step_index=2)
    key = store.create_key("laptop")
    view = store.get(view.id)
    store.close()

    reopened = Store(path)
    assert reopened.get(view.id) == view
    assert reopened.internal(view.id).step_index == 2
    assert reopened.key_name(key) == "laptop"
    reopened.close()


def test_database_uses_wal(store, path):
    other = sqlite3.connect(path)
    assert other.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    other.close()


def test_keys(store, path):
    before = datetime.now(UTC)
    key = store.create_key("laptop")
    other = store.create_key("desktop")
    assert key.startswith("lm_") and len(key) == 46
    assert key != other
    assert (store.key_name(key), store.key_name(other)) == ("laptop", "desktop")
    assert store.key_name(key + "x") is None
    assert store.key_name("") is None
    assert [name for name, _ in store.list_keys()] == ["laptop", "desktop"]
    assert all(before <= created <= datetime.now(UTC) for _, created in store.list_keys())
    # Neither the database nor its write-ahead log holds a usable key.
    files = list(path.parent.glob(path.name + "*"))
    assert any(b"laptop" in file.read_bytes() for file in files)
    assert not any(key.encode() in file.read_bytes() for file in files)


def test_revoked_key(store):
    key = store.create_key("laptop")
    assert store.revoke_key("laptop") is True
    assert store.key_name(key) is None
    assert store.list_keys() == []
    assert store.revoke_key("laptop") is False
    assert store.key_name(store.create_key("laptop")) == "laptop"


def test_duplicate_key_name_refused(store):
    key = store.create_key("laptop")
    with pytest.raises(ValueError, match="already"):
        store.create_key("laptop")
    assert store.key_name(key) == "laptop"
    assert len(store.list_keys()) == 1


@pytest.mark.parametrize("name", ["", "-x", "a b", "a/b", "a\n", "a" * 65])
def test_bad_key_name_refused(store, name):
    with pytest.raises(ValueError, match="key name"):
        store.create_key(name)
    assert store.list_keys() == []

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from uuid import uuid4

import pytest

from localmason.protocol import FINAL, BuildRequest, State
from localmason.server import passwords
from localmason.server.accounts import Caller, Role
from localmason.server.store import _SELECT, InternalRow, NotAllowed, RequestTaken, Store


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


def caller_of(store, client="laptop", user=None):
    """The caller with a key, which is made if there is none of that name."""
    found = [k.id for k in store.accounts.keys() if (k.name, k.user) == (client, user)]
    if not found:
        return store.accounts.identify(store.accounts.create_key(client, user))
    return store.accounts.again(Caller(client, ("key", found[0])))


def submit(store, caller, sent, *, config_version="v1", commit=None, tree="t1"):
    return store.add(sent, caller=caller, config_version=config_version, commit=commit, tree=tree)


def add(
    store, *, config_version="v1", commit=None, tree="t1", client="laptop", user=None, **fields
):
    caller = caller_of(store, client, user)
    view, _ = submit(
        store, caller, request(**fields), config_version=config_version, commit=commit, tree=tree
    )
    return view


def listed(store, caller=None, **filters):
    """The IDs in the list."""
    return [build.id for build in store.list(caller or caller_of(store), **filters)]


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
    first, new = submit(store, caller_of(store, "a"), request(request_id=request_id))
    second, newer = submit(
        store,
        caller_of(store, "b"),
        request(request_id=request_id, project="other"),
        config_version="v2",
        tree="t2",
    )
    assert (new, newer) == (True, False)
    assert second == first
    assert store.list(caller_of(store)) == [first]


def test_same_request_id_at_once(path):
    stores = [Store(path) for _ in range(4)]
    caller = caller_of(stores[0])
    for _ in range(10):
        repeated = request()
        results = at_once(*(lambda s=s, r=repeated: submit(s, caller, r) for s in stores + stores))
        assert sorted(new for _, new in results) == [False] * 7 + [True]
        assert len({view.id for view, _ in results}) == 1
    assert len(listed(stores[0])) == 10
    for store in stores:
        store.close()


def test_an_earlier_build_is_found_while_another_process_writes(store, path):
    sent = request()
    view, _ = submit(store, caller_of(store), sent)
    with closing(Store(path)) as other, other.db.transaction():
        assert store.earlier(sent, caller_of(store)) == view


def test_the_whole_request_is_kept(store):
    source = {"kind": "github", "repo": "owner/name", "ref": "main"}
    sent = request(command=["sh", "-c", "é"], source=source)
    view, _ = submit(store, caller_of(store), sent, commit="c1", tree=None)
    assert store.earlier(sent, caller_of(store)) == view
    assert store.request(view.id) == sent.model_dump(mode="json")
    assert store.earlier(request(), caller_of(store)) is None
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
    assert [(b.id, b.position) for b in store.list(caller_of(store), limit=1)] == [(ids[2], 2)]


def order(store):
    return [(build.id, build.position) for build in store.queued()]


def test_positions_among_equal_ranks(store):
    ids = [add(store).id for _ in range(6)]
    for build_id, rank in zip(ids, [0, -2, 0, -2, -1, 0], strict=True):
        store.db.execute("UPDATE builds SET rank = ? WHERE id = ?", (rank, build_id))
    expected = [(ids[i], place) for place, i in enumerate([1, 3, 4, 0, 2, 5], 1)]
    assert order(store) == expected
    assert sorted((i, store.get(i).position) for i in ids) == sorted(expected)


def test_the_position_is_found_with_the_whole_index(store):
    """Else each waiting build looks at all others of its rank."""
    plan = [row["detail"] for row in store.db.rows(f"EXPLAIN QUERY PLAN {_SELECT}")]
    used = [detail.partition("builds_queue ")[2] for detail in plan if "builds_queue" in detail]
    assert sorted(used) == ["(state=? AND rank<?)", "(state=? AND rank=? AND id<?)"]


def test_a_build_moved_to_the_front(store):
    for _ in range(3):
        add(store)
    assert store.move_first(3) is True
    assert order(store) == [(3, 1), (1, 2), (2, 3)]
    assert store.move_first(2) is True
    assert order(store) == [(2, 1), (3, 2), (1, 3)]
    assert [store.get(i).position for i in (1, 2, 3)] == [3, 1, 2]
    add(store)  # which goes to the end
    store.finish(2, State.CANCELLED)
    store.update(3, state=State.RUNNING)
    assert order(store) == [(1, 1), (4, 2)]
    for build_id in (2, 3, 99):
        assert store.move_first(build_id) is False
    assert order(store) == [(1, 1), (4, 2)]


def test_pausing_twice_keeps_the_first(store, path):
    assert store.paused() is None
    before = datetime.now(UTC)
    store.pause("anna")
    first = store.paused()
    assert first.user == "anna" and before <= first.since <= datetime.now(UTC)
    store.pause("eve")
    assert store.paused() == first
    with closing(Store(path)) as other:
        assert other.paused() == first
    for _ in range(2):
        store.resume()
        assert store.paused() is None
    store.pause("eve")
    assert store.paused().user == "eve"


def test_active(store):
    ids = [add(store).id for _ in range(4)]
    store.update(ids[2], state=State.RUNNING)
    store.update(ids[1], state=State.PREPARING)
    store.finish(ids[3], State.PASSED)
    assert [b.id for b in store.active()] == [ids[1], ids[2]]


def test_list_is_newest_first_and_filtered(store):
    ids = [add(store, project=p).id for p in ("a", "b", "a")]
    store.finish(ids[0], State.FAILED)
    assert listed(store) == ids[::-1]
    assert listed(store, project="a") == [ids[2], ids[0]]
    assert listed(store, state=State.QUEUED) == [ids[2], ids[1]]
    assert listed(store, project="a", state=State.FAILED) == [ids[0]]
    assert listed(store, limit=2) == [ids[2], ids[1]]


def test_finished_builds_only(store):
    ids = [add(store).id for _ in range(5)]
    store.finish(ids[0], State.PASSED)
    store.finish(ids[1], State.ERROR)
    store.update(ids[2], state=State.RUNNING)
    store.update(ids[3], state=State.PREPARING)
    assert listed(store, finished=True) == [ids[1], ids[0]]
    assert listed(store, finished=True, state=State.PASSED) == [ids[0]]
    assert listed(store, finished=True, state=State.QUEUED) == []


def test_list_shows_twenty_by_default(store):
    for _ in range(21):
        add(store)
    assert len(listed(store)) == 20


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
    assert store.find_pass(caller_of(store), "example", "t1", ["pytest", "-q"], "v1") == store.get(
        newest
    )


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
    assert store.find_pass(caller_of(store), project, tree, command, version) is None


@pytest.mark.parametrize("state", sorted(set(State) - {State.PASSED}))
def test_find_pass_ignores_builds_that_did_not_pass(store, state):
    build_id = add(store).id
    if state in FINAL:
        store.finish(build_id, state)
    else:
        store.update(build_id, state=state)
    assert store.find_pass(caller_of(store), "example", "t1", ["pytest"], "v1") is None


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
    assert listed(store) == [unfinished.id, recent.id]
    assert store.delete_older_than(now + timedelta(days=1)) == [recent.id]
    assert listed(store) == [unfinished.id]


def test_ids_are_not_reused(store):
    first = passed(store)
    store.delete_older_than(datetime.now(UTC) + timedelta(days=1))
    assert add(store).id > first


def test_data_survives_reopening(path):
    store = Store(path)
    view = add(store)
    store.update(view.id, step_index=2)
    key = store.accounts.create_key("desktop")
    view = store.get(view.id)
    store.close()

    reopened = Store(path)
    assert reopened.get(view.id) == view
    assert reopened.internal(view.id).step_index == 2
    assert reopened.accounts.identify(key).client == "desktop"
    reopened.close()


def test_database_uses_wal(store, path):
    other = sqlite3.connect(path)
    assert other.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    other.close()


# Users


@pytest.fixture
def people(store, monkeypatch):
    """The callers with the keys of an admin, anna, and of two users, and with Anna's sign-in."""
    monkeypatch.setattr(passwords, "_N", 2)  # for quick hashes
    accounts = store.accounts
    password = accounts.create_user("anna", Role.ADMIN)
    accounts.create_user("bob", Role.USER, ["example"])
    accounts.create_user("carl", Role.USER, ["example", "other"])
    callers = {name: caller_of(store, user=name) for name in ("anna", "bob", "carl")}
    _, callers["page"] = accounts.sign_in("anna", password, False)
    return callers


def test_a_build_has_its_owners_name(store, people):
    assert add(store, user="bob").user == "bob"
    assert submit(store, people["page"], request())[0].user == "anna"


def test_a_build_without_users_has_no_owner(store):
    assert add(store).user is None


def test_who_sees_a_build(store, people):
    builds = {name: submit(store, people[name], request())[0].id for name in people}
    seen = {
        "anna": [builds["page"], builds["anna"]],  # a key does not see all, also an admin's
        "bob": [builds["bob"]],
        "carl": [builds["carl"]],
        "page": sorted(builds.values(), reverse=True),
    }
    for name, caller in people.items():
        assert listed(store, caller) == seen[name]
        found = [store.visible(build_id, caller) for build_id in builds.values()]
        assert sorted((view.id for view in found if view), reverse=True) == seen[name]
        assert store.visible(99, caller) is None


def test_the_list_of_one_user(store, people):
    """The name only narrows what the caller sees anyway."""
    builds = {name: submit(store, people[name], request())[0].id for name in people}
    assert listed(store, people["page"], user="bob") == [builds["bob"]]
    assert listed(store, people["page"], user="BOB") == [builds["bob"]]
    assert listed(store, people["page"], user="nobody") == []
    assert listed(store, people["bob"], user="bob") == [builds["bob"]]
    assert listed(store, people["bob"], user="carl") == []
    assert listed(store, people["anna"], user="bob") == []  # a key, though an admin's


def test_the_queue_that_a_caller_sees(store, people):
    carls, bobs, running, started, annas = (
        add(store, user=name).id for name in ("carl", "bob", "bob", "carl", "anna")
    )
    add(store, user="bob")
    store.finish(6, State.PASSED)
    store.update(running, state=State.RUNNING)
    store.update(started, state=State.PREPARING)
    store.move_first(annas)

    def seen(name):
        running, queued = store.queue(people[name])
        return [build.id for build in running], [(build.id, build.position) for build in queued]

    assert seen("page") == ([running, started], [(annas, 1), (carls, 2), (bobs, 3)])
    assert seen("bob") == ([running], [(bobs, 3)])
    assert seen("anna") == ([], [(annas, 1)])


def test_the_builds_of_a_project_that_is_taken_away_are_hidden(store, people):
    """Also from a caller that was made before."""
    carl = people["carl"]
    example, other = (submit(store, carl, request(project=p))[0].id for p in ("example", "other"))
    store.accounts.change_user("carl", projects=["example"])
    for caller in (carl, store.accounts.again(carl)):
        assert listed(store, caller) == [example]
        assert listed(store, caller, project="other") == []
        assert store.visible(other, caller) is None
    assert listed(store, people["page"]) == [other, example]
    store.accounts.change_user("carl", projects=["example", "other"])
    assert listed(store, carl) == [other, example]
    assert store.visible(other, carl).project == "other"


def test_the_list_is_cut_after_hiding(store, people):
    bobs = [add(store, user="bob").id for _ in range(3)]
    for _ in range(3):
        add(store, user="carl")
    assert listed(store, people["bob"], limit=2) == [bobs[2], bobs[1]]
    store.finish(bobs[0], State.PASSED)
    assert listed(store, people["bob"], state=State.PASSED) == [bobs[0]]


def test_the_position_counts_the_builds_of_others(store, people):
    for user in ("carl", "bob", "anna"):
        add(store, user=user)
    bobs = add(store, user="bob")
    assert bobs.position == 4
    assert [view.position for view in store.list(people["bob"])] == [4, 2]
    assert store.visible(bobs.id, people["bob"]).position == 4


def wanted(store, caller, project="example"):
    return store.find_pass(caller, project, "t1", ["pytest"], "v1")


def test_a_pass_of_another_user_does_not_count(store, people):
    carls = passed(store, user="carl", commit="c1")
    for name in ("anna", "bob", "page"):
        assert wanted(store, people[name]) is None
        assert store.tree_of_commit(people[name], "c1") is None
    assert wanted(store, people["carl"]).id == carls
    assert store.tree_of_commit(people["carl"], "c1") == "t1"
    annas = passed(store, user="anna")
    assert wanted(store, people["anna"]).id == wanted(store, people["page"]).id == annas


def test_a_pass_of_a_project_that_is_taken_away_does_not_count(store, people):
    carl = people["carl"]
    passed(store, user="carl", project="other", commit="c1")
    assert wanted(store, carl, "other") and store.tree_of_commit(carl, "c1")
    store.accounts.change_user("carl", projects=["example"])
    assert wanted(store, carl, "other") is None and store.tree_of_commit(carl, "c1") is None


def test_an_old_key_finds_the_passes_of_all(store):
    build_id = passed(store, client="desktop", commit="c1")
    laptop = caller_of(store)
    assert laptop.user is None
    assert wanted(store, laptop).id == build_id and store.tree_of_commit(laptop, "c1") == "t1"
    assert listed(store, laptop) == [build_id] and store.visible(build_id, laptop)


@pytest.mark.parametrize("change", ["project", "account", "key", "sign-in"])
def test_add_looks_at_the_rights_again(store, people, change):
    caller, accounts = people["carl"], store.accounts
    if change == "project":
        accounts.change_user("carl", projects=["other"])
        message = "there is no project 'example' on this server, or you may not use it"
    else:
        message = "the key or sign-in is no longer valid"
        if change == "account":
            accounts.change_user("carl", disabled=True)
        elif change == "key":
            accounts.revoke_key(caller.credential[1])
        else:
            caller = people["page"]
            accounts.sign_out(caller)
    sent = request()
    for call in (lambda: submit(store, caller, sent), lambda: store.earlier(sent, caller)):
        with pytest.raises(NotAllowed) as refusal:
            call()
        assert str(refusal.value) == message
    assert store.queued() == []


def test_a_project_that_was_allowed_meanwhile_is_taken(store, people):
    sent = request(project="other")
    with pytest.raises(NotAllowed, match="'other'"):
        submit(store, people["bob"], sent)
    store.accounts.change_user("bob", projects=["other"])
    assert submit(store, people["bob"], sent)[1]


def test_a_build_sent_while_the_first_admin_is_made_gets_an_owner(store):
    caller = caller_of(store)
    store.accounts.create_user("anna", Role.ADMIN)
    sent = request()
    view, _ = submit(store, caller, sent)
    assert caller.user is None and view.user == "anna"
    assert submit(store, caller, sent) == (view, False)
    assert store.earlier(sent, caller) == view
    assert listed(store, caller_of(store, user="anna")) == [view.id]


def test_a_request_id_of_another_user_is_taken(store, people):
    sent = request()
    view, _ = submit(store, people["bob"], sent)
    for name in ("carl", "anna", "page"):  # also one who sees the build
        for call in (submit, lambda store, caller, sent: store.earlier(sent, caller)):
            with pytest.raises(RequestTaken):
                call(store, people[name], sent)
    other_key = caller_of(store, "desktop", "bob")
    assert submit(store, other_key, sent) == (view, False)


def test_unwelcome_builds(store, people):
    accounts = store.accounts
    bobs = [add(store, user="bob") for _ in range(2)]
    add(store, user="carl")
    carls = add(store, user="carl", project="other")
    running = add(store, user="carl", project="other")
    store.update(running.id, state=State.RUNNING)
    store.finish(add(store, user="bob").id, State.PASSED)
    add(store, user="anna", project="other")
    assert store.unwelcome() == []
    accounts.change_user("carl", projects=["example"])
    accounts.change_user("bob", disabled=True, projects=[])
    assert [(view.id, why) for view, why in store.unwelcome()] == [
        (bobs[0].id, "the account bob is disabled"),
        (bobs[1].id, "the account bob is disabled"),
        (carls.id, "carl may no longer use the project other"),
    ]
    assert store.unwelcome()[2][0] == store.get(carls.id)
    accounts.change_user("carl", role=Role.ADMIN)
    accounts.change_user("bob", disabled=False, projects=["example"])
    assert store.unwelcome() == []
    accounts.create_user("dora", Role.ADMIN)
    accounts.change_user("anna", disabled=True)
    assert [why for _, why in store.unwelcome()] == ["the account anna is disabled"]


def test_builds_without_an_owner_are_welcome(store):
    add(store)
    assert store.unwelcome() == []

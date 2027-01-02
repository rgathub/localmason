import sqlite3
import threading
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta

import old_database
import pytest
from test_store import add, at_once, caller_of, request, submit

from localmason.server import accounts as accounts_module
from localmason.server import passwords
from localmason.server.accounts import AccountError, NoSuchUser, Role
from localmason.server.database import utc
from localmason.server.store import Store

PASSWORD = " grüner Apfel 42 "


@pytest.fixture(autouse=True)
def quick_hashes(monkeypatch):
    monkeypatch.setattr(passwords, "_N", 2)


@pytest.fixture
def path(tmp_path):
    return tmp_path / "localmason.db"


@pytest.fixture
def store(path):
    store = Store(path)
    yield store
    store.close()


@pytest.fixture
def accounts(store):
    return store.accounts


@pytest.fixture
def people(accounts):
    """An admin, anna, and a user, bob, with their one-time passwords."""
    return {
        "anna": accounts.create_user("anna", Role.ADMIN),
        "bob": accounts.create_user("bob", Role.USER, ["web", "app"]),
    }


def key_id(accounts, name, user=None):
    [found] = [key.id for key in accounts.keys(user) if key.name == name]
    return found


def owners(store):
    return [row["user_id"] for row in store.db.rows("SELECT user_id FROM builds ORDER BY id")]


def user_id(store, name):
    return store.db.rows("SELECT id FROM users WHERE name = ?", (name,))[0]["id"]


# Users


def test_the_first_account_must_be_an_admin(accounts):
    with pytest.raises(AccountError, match="the first account must be an admin"):
        accounts.create_user("anna", Role.USER)
    assert accounts.users() == [] and not accounts.has_admin()
    accounts.create_user("anna", Role.ADMIN)
    assert accounts.has_admin()


def test_the_first_admin_gets_what_has_no_owner(path):
    keys = old_database.make(path)
    store = Store(path)
    accounts = store.accounts
    accounts.create_user("anna", Role.ADMIN)
    accounts.create_user("carol", Role.ADMIN)
    assert [(key.name, key.user) for key in accounts.keys()] == [
        ("laptop", "anna"),
        ("desktop", "anna"),
    ]
    assert accounts.keys("carol") == []
    assert owners(store) == [user_id(store, "anna")] * 3
    caller = accounts.identify(keys["laptop"])
    assert (caller.client, caller.user, caller.sees_all) == ("laptop", "anna", False)
    store.close()


def test_how_much_has_no_owner(path):
    old_database.make(path)
    with closing(Store(path)) as store:
        keys, builds = store.accounts.ownerless()
        assert keys == len(store.accounts.keys()) > 0
        assert builds == owners(store).count(None) > 0
        store.accounts.create_user("anna", Role.ADMIN)
        assert store.accounts.ownerless() == (0, 0)


def test_a_user(accounts):
    before = datetime.now(UTC)
    accounts.create_user("anna", Role.ADMIN)
    password = accounts.create_user("bob", Role.USER, ["web", "app", "web"])
    accounts.create_key("laptop", "bob")
    bob = accounts.user("bob")
    assert (bob.name, bob.role, bob.disabled) == ("bob", Role.USER, False)
    assert (bob.must_change_password, bob.projects, bob.keys) == (True, ("app", "web"), 1)
    assert before <= bob.created_at <= datetime.now(UTC)
    assert accounts.users() == [accounts.user("anna"), bob]
    passwords.check_rules(password)


def test_names_are_taken_in_any_capitals(accounts, people):
    with pytest.raises(AccountError, match="already a user named anna"):
        accounts.create_user("Anna", Role.USER)
    assert accounts.user("ANNA").name == "anna"
    assert len(accounts.users()) == 2


@pytest.mark.parametrize("name", ["", "-x", "a b", "a/b", "a\n", "a" * 65, "ä"])
def test_bad_user_name_refused(accounts, name):
    with pytest.raises(AccountError, match="user name"):
        accounts.create_user(name, Role.ADMIN)
    assert accounts.users() == []


def test_an_unknown_user(accounts, people):
    for call in (
        accounts.user,
        accounts.change_user,
        accounts.reset_password,
        accounts.keys,
        lambda name: accounts.create_key("laptop", name),
        lambda name: accounts.revoke_key(1, name),
        lambda name: accounts.give_key(1, name),
    ):
        with pytest.raises(NoSuchUser, match="no user named eve"):
            call("eve")


def test_changing_a_user(accounts, people):
    changed = accounts.change_user("BOB", role=Role.ADMIN)
    assert changed == accounts.user("bob")
    assert (changed.role, changed.disabled, changed.projects) == (Role.ADMIN, False, ("app", "web"))
    changed = accounts.change_user("bob", role=Role.USER, disabled=True, projects=["api"])
    assert changed == accounts.user("bob")
    assert (changed.role, changed.disabled, changed.projects) == (Role.USER, True, ("api",))
    assert accounts.change_user("bob", projects=[]).projects == ()
    assert accounts.change_user("bob", disabled=False).disabled is False
    assert accounts.user("anna").role is Role.ADMIN


def test_the_last_enabled_admin_stays(accounts, people):
    accounts.create_user("carol", Role.ADMIN)
    accounts.change_user("carol", disabled=True)
    for change in ({"disabled": True}, {"role": Role.USER}):
        with pytest.raises(AccountError, match="last enabled admin"):
            accounts.change_user("anna", projects=["web"], **change)
    anna = accounts.user("anna")
    assert (anna.role, anna.disabled, anna.projects) == (Role.ADMIN, False, ())
    accounts.change_user("anna", role=Role.ADMIN, disabled=False)
    accounts.change_user("carol", role=Role.USER)
    accounts.change_user("carol", role=Role.ADMIN, disabled=False)
    accounts.change_user("anna", disabled=True)


def test_two_admins_demote_each_other_at_once(tmp_path):
    """From two processes, as the server and the admin command."""

    def demote(accounts, name):
        try:
            accounts.change_user(name, role=Role.USER)
        except AccountError:
            return False
        return True

    for attempt in range(20):
        first, second = Store(tmp_path / f"{attempt}.db"), Store(tmp_path / f"{attempt}.db")
        for name in ("anna", "bob"):
            first.accounts.create_user(name, Role.ADMIN)
        done = at_once(
            lambda first=first: demote(first.accounts, "bob"),
            lambda second=second: demote(second.accounts, "anna"),
        )
        assert sorted(done) == [False, True]
        first.close()
        second.close()


# Keys


def test_keys_without_users(store, accounts, path):
    before = datetime.now(UTC)
    key = accounts.create_key("laptop")
    other = accounts.create_key("desktop")
    assert key.startswith("lm_") and len(key) == 46
    assert key != other
    callers = [accounts.identify(key), accounts.identify(other)]
    assert [caller.client for caller in callers] == ["laptop", "desktop"]
    for caller in callers:
        assert (caller.user_id, caller.user, caller.role) == (None, None, None)
        assert caller.sees_all and not caller.signed_in and not caller.is_admin
        assert caller.projects is None and caller.may_use("any")
    assert accounts.identify(key + "x") is None
    assert accounts.identify("") is None
    listed = accounts.keys()
    assert [(found.name, found.user) for found in listed] == [("laptop", None), ("desktop", None)]
    assert all(before <= found.created_at <= datetime.now(UTC) for found in listed)
    # Neither the database nor its write-ahead log holds a usable key.
    files = list(path.parent.glob(path.name + "*"))
    assert any(b"laptop" in file.read_bytes() for file in files)
    assert not any(key.encode() in file.read_bytes() for file in files)


def test_revoked_key(accounts):
    key = accounts.create_key("laptop")
    revoked = key_id(accounts, "laptop")
    assert accounts.revoke_key(revoked) is True
    assert accounts.identify(key) is None
    assert accounts.keys() == []
    assert accounts.revoke_key(revoked) is False
    assert accounts.identify(accounts.create_key("laptop")).client == "laptop"
    assert key_id(accounts, "laptop") != revoked


def test_duplicate_key_name_refused(accounts):
    key = accounts.create_key("laptop")
    with pytest.raises(AccountError, match="already"):
        accounts.create_key("laptop")
    assert accounts.identify(key).client == "laptop"
    assert len(accounts.keys()) == 1


def test_a_key_cannot_be_named_page(accounts, people):
    for name in ("page", "Page", "PAGE"):
        with pytest.raises(AccountError) as refused:
            accounts.create_key(name, "bob")
        assert str(refused.value) == 'a key cannot be named "page", as builds from the page are'
    assert accounts.keys() == []
    assert accounts.create_key("pages", "bob")


def test_an_old_key_named_page_works_and_cannot_be_given(store, accounts, people):
    key = accounts.create_key("old", "bob")
    store.db.execute("UPDATE keys SET name = 'page'")
    assert accounts.identify(key).client == "page"
    with pytest.raises(AccountError, match='cannot be named "page"'):
        accounts.give_key(key_id(accounts, "page", "bob"), "anna")
    assert accounts.identify(key).user == "bob"


@pytest.mark.parametrize("name", ["", "-x", "a b", "a/b", "a\n", "a" * 65])
def test_bad_key_name_refused(accounts, name):
    with pytest.raises(AccountError, match="key name"):
        accounts.create_key(name)
    assert accounts.keys() == []


def test_key_names_are_of_one_user(accounts, people):
    first, second = accounts.create_key("laptop", "anna"), accounts.create_key("laptop", "Bob")
    assert accounts.identify(first).user == "anna" and accounts.identify(second).user == "bob"
    with pytest.raises(AccountError, match="already"):
        accounts.create_key("laptop", "bob")
    assert [key.user for key in accounts.keys()] == ["anna", "bob"]
    assert [key.user for key in accounts.keys("bob")] == ["bob"]


def test_with_an_admin_each_key_needs_a_user(accounts, people):
    with pytest.raises(AccountError, match="user"):
        accounts.create_key("laptop")
    assert accounts.keys() == []


def test_with_an_admin_a_key_without_a_user_is_refused(store, accounts):
    """An older server that opened this database could have left one behind."""
    key = accounts.create_key("laptop")
    caller = accounts.identify(key)
    accounts.create_user("anna", Role.ADMIN)
    assert accounts.identify(key) and accounts.again(caller)
    store.db.execute("UPDATE keys SET user_id = NULL")
    assert accounts.identify(key) is None and accounts.again(caller) is None
    accounts.give_key(key_id(accounts, "laptop"), "anna")
    assert accounts.identify(key).user == accounts.again(caller).user == "anna"


def test_a_user_has_at_most_50_keys(accounts, people):
    for number in range(50):
        accounts.create_key(f"key-{number}", "bob")
    with pytest.raises(AccountError, match="at most 50 keys"):
        accounts.create_key("another", "bob")
    accounts.create_key("another", "anna")
    with pytest.raises(AccountError, match="at most 50 keys"):
        accounts.give_key(key_id(accounts, "another", "anna"), "bob")
    accounts.revoke_key(key_id(accounts, "key-7", "bob"))
    accounts.create_key("another", "bob")


def test_users_revoke_only_their_own_keys(accounts, people):
    key = accounts.create_key("laptop", "anna")
    revoked = key_id(accounts, "laptop")
    assert accounts.revoke_key(revoked, "bob") is False
    assert accounts.identify(key)
    assert accounts.revoke_key(revoked, "anna") is True
    assert accounts.identify(key) is None


def test_a_key_has_the_rights_of_a_user(accounts, people):
    admin = accounts.identify(accounts.create_key("laptop", "anna"))
    assert (admin.client, admin.user, admin.role) == ("laptop", "anna", Role.ADMIN)
    assert not (admin.signed_in or admin.is_admin or admin.sees_all)
    assert admin.projects is None and admin.may_use("any")
    user = accounts.identify(accounts.create_key("laptop", "bob"))
    assert not (user.signed_in or user.is_admin or user.sees_all)
    assert user.projects == {"app", "web"}
    assert user.may_use("web") and not user.may_use("api")
    # The one-time password concerns only the page.
    assert not admin.must_change_password and not user.must_change_password


def test_a_key_follows_its_account(accounts, people):
    key = accounts.create_key("laptop", "bob")
    caller = accounts.identify(key)
    assert accounts.again(caller) == caller
    accounts.change_user("bob", projects=["api"])
    assert accounts.again(caller).projects == accounts.identify(key).projects == {"api"}
    accounts.change_user("bob", disabled=True)
    assert accounts.identify(key) is None and accounts.again(caller) is None
    accounts.change_user("bob", disabled=False)
    assert accounts.identify(key) == accounts.again(caller)
    accounts.revoke_key(key_id(accounts, "laptop"))
    assert accounts.identify(key) is None and accounts.again(caller) is None


def test_last_used_is_written_once_a_day(accounts, monkeypatch):
    key = accounts.create_key("laptop")
    assert accounts.keys()[0].last_used is None
    written = []
    execute = accounts._db.execute_now

    def noted(sql, params=()):
        written.append(sql)
        return execute(sql, params)

    monkeypatch.setattr(accounts._db, "execute_now", noted)
    accounts.identify(key)
    accounts.identify(key)
    assert accounts.keys()[0].last_used == datetime.now(UTC).date()
    assert len(written) == 1
    execute("UPDATE keys SET last_used = '2026-12-01'")
    accounts.identify(key)
    assert accounts.keys()[0].last_used == datetime.now(UTC).date()
    assert len(written) == 2


def test_a_key_works_while_the_disk_is_full(accounts, monkeypatch):
    key = accounts.create_key("laptop")

    def full(sql, params=()):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(accounts._db, "execute_now", full)
    assert accounts.identify(key).client == "laptop"
    monkeypatch.undo()
    assert accounts.keys()[0].last_used is None


def test_a_busy_database_holds_up_no_key(store, accounts, path):
    key = accounts.create_key("laptop")
    caller = caller_of(store)
    with closing(sqlite3.connect(path, autocommit=True)) as other:
        other.execute("BEGIN IMMEDIATE")
        began, took = time.monotonic(), []

        def read():
            store.list(caller)
            took.append(time.monotonic() - began)

        reader = threading.Thread(target=read)
        reader.start()
        assert accounts.identify(key).client == "laptop"
        assert time.monotonic() - began < 0.5
        reader.join()
        assert took[0] < 0.5
        other.execute("ROLLBACK")
    assert accounts.keys()[0].last_used is None
    # Anything else waits for its turn, as before.
    assert store.db.rows("PRAGMA busy_timeout")[0][0] == 30_000


def test_last_used_is_not_tried_again_at_once(accounts, monkeypatch):
    key = accounts.create_key("laptop")
    tried, now = [], 1000.0

    def busy(sql, params=()):
        tried.append(sql)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(accounts_module, "monotonic", lambda: now)
    monkeypatch.setattr(accounts._db, "execute_now", busy)
    for _ in range(3):
        assert accounts.identify(key).client == "laptop"
    assert len(tried) == 1
    monkeypatch.undo()
    monkeypatch.setattr(accounts_module, "monotonic", lambda: now)
    accounts.identify(key)
    assert accounts.keys()[0].last_used is None
    now += 61
    accounts.identify(key)
    assert accounts.keys()[0].last_used == datetime.now(UTC).date()


def test_giving_a_key_away(store, accounts, people):
    accounts.create_key("other", "anna")
    key = accounts.create_key("laptop", "anna")
    for client in ("laptop", "other", "laptop"):
        add(store, client=client, user="anna")
    accounts.give_key(key_id(accounts, "laptop"), "bob")
    assert accounts.identify(key).user == "bob"
    anna, bob = user_id(store, "anna"), user_id(store, "bob")
    assert owners(store) == [bob, anna, bob]


def test_giving_a_key_away_and_back_moves_no_build_of_another_key(store, accounts, people):
    """Also if both keys have the same name, and the other one is gone."""
    accounts.create_user("carl", Role.USER, ["example"])
    accounts.change_user("bob", projects=["example"])
    add(store, client="laptop", user="carl")
    add(store, client="laptop", user="bob")
    accounts.revoke_key(key_id(accounts, "laptop", "bob"), "bob")
    carls = key_id(accounts, "laptop", "carl")
    bob, carl = user_id(store, "bob"), user_id(store, "carl")
    accounts.give_key(carls, "bob")
    assert owners(store) == [bob, bob]
    accounts.give_key(carls, "carl")
    assert owners(store) == [carl, bob]


def test_a_build_sent_with_a_sign_in_stays_when_a_key_is_given_away(store, accounts, people):
    accounts.create_key("laptop", "anna")
    _, page = sign_in(accounts, "anna", people["anna"])
    given = key_id(accounts, "laptop")
    assert page.credential == ("session", given)  # the ID of another kind
    submit(store, page, request())
    add(store, client="laptop", user="anna")
    accounts.give_key(given, "bob")
    assert owners(store) == [user_id(store, "anna"), user_id(store, "bob")]


def test_giving_a_key_is_refused(store, accounts, people):
    key = accounts.create_key("laptop", "anna")
    accounts.create_key("laptop", "bob")
    with pytest.raises(AccountError, match="bob already has a key named laptop"):
        accounts.give_key(key_id(accounts, "laptop", "anna"), "bob")
    assert accounts.identify(key).user == "anna"
    with pytest.raises(AccountError, match="no such key"):
        accounts.give_key(99, "bob")


# Sign-ins


def sign_in(accounts, name, password, remember=False):
    signed_in = accounts.sign_in(name, password, remember)
    assert signed_in
    return signed_in


def sessions(store):
    return store.db.rows("SELECT * FROM sessions ORDER BY id")


def test_signing_in(store, accounts, people, path):
    token, caller = sign_in(accounts, "ANNA", people["anna"])
    assert token.startswith("lms_")
    assert accounts.identify(token) == accounts.again(caller) == caller
    assert (caller.client, caller.user, caller.role) == ("page", "anna", Role.ADMIN)
    assert caller.signed_in and caller.is_admin and caller.sees_all and caller.may_use("any")
    assert caller.must_change_password
    _, user = sign_in(accounts, "bob", people["bob"])
    assert user.signed_in and not user.is_admin and not user.sees_all
    assert user.projects == {"app", "web"}
    files = list(path.parent.glob(path.name + "*"))
    for secret in (token, people["anna"]):
        assert not any(secret.encode() in file.read_bytes() for file in files)


def test_signing_in_refused(store, accounts, people, monkeypatch):
    checked = []
    check = passwords.check_password

    def noted(password, stored):
        checked.append(stored)
        return check(password, stored)

    monkeypatch.setattr(accounts_module, "check_password", noted)
    accounts.change_user("bob", disabled=True)
    assert accounts.sign_in("anna", people["anna"] + " ", False) is None
    assert accounts.sign_in("eve", people["anna"], False) is None
    assert accounts.sign_in("bob", people["bob"], False) is None
    assert len(checked) == 3  # so that the time tells nothing
    assert sessions(store) == []
    accounts.change_user("bob", disabled=False)
    sign_in(accounts, "bob", people["bob"])


@pytest.mark.parametrize(
    "remember, time", [(False, timedelta(hours=12)), (True, timedelta(days=30))]
)
def test_a_sign_in_ends_by_itself(store, accounts, people, remember, time):
    before = datetime.now(UTC)
    token, caller = sign_in(accounts, "bob", people["bob"], remember)
    [session] = sessions(store)
    ends = datetime.fromisoformat(session["expires_at"])
    assert before + time <= ends <= datetime.now(UTC) + time

    store.db.execute("UPDATE sessions SET expires_at = ?", (utc(datetime.now(UTC)),))
    assert accounts.identify(token) is None and accounts.again(caller) is None
    assert accounts.change_password(caller, people["bob"], PASSWORD) is None
    sign_in(accounts, "bob", people["bob"])
    accounts.delete_ended_sessions()
    assert len(sessions(store)) == 1


@pytest.mark.parametrize("how", ["sign out", "reset", "disable"])
def test_what_ends_a_sign_in(accounts, people, how):
    key = accounts.create_key("laptop", "bob")
    token, caller = sign_in(accounts, "bob", people["bob"])
    other, _ = sign_in(accounts, "bob", people["bob"])
    annas, _ = sign_in(accounts, "anna", people["anna"])
    if how == "sign out":
        accounts.sign_out(caller)
        assert accounts.identify(other)
    else:
        if how == "reset":
            new = accounts.reset_password("bob")
            assert new != people["bob"] and accounts.user("bob").must_change_password
            assert accounts.sign_in("bob", people["bob"], False) is None
            sign_in(accounts, "bob", new)
        else:
            accounts.change_user("bob", disabled=True)
            accounts.change_user("bob", disabled=False)
        assert accounts.identify(other) is None
    assert accounts.identify(token) is None and accounts.again(caller) is None
    assert accounts.identify(annas)
    assert accounts.identify(key)


def test_a_key_cannot_sign_out_or_change_the_password(store, accounts, people):
    caller = accounts.identify(accounts.create_key("laptop", "bob"))
    token, signed_in = sign_in(accounts, "bob", people["bob"])
    assert caller.credential[1] == signed_in.credential[1]  # the ID of another kind
    accounts.sign_out(caller)
    with pytest.raises(AccountError, match="sign in"):
        accounts.change_password(caller, people["bob"], PASSWORD)
    assert accounts.identify(token) and accounts.again(caller)


def test_half_a_character_in_a_password(accounts, people):
    """JSON can have one, which cannot be hashed."""
    bad = "\ud800" * 12
    assert accounts.sign_in("bob", bad, False) is None
    _, caller = sign_in(accounts, "bob", people["bob"])
    assert accounts.change_password(caller, bad, PASSWORD) is None
    with pytest.raises(AccountError, match="^a password cannot have half a character$"):
        accounts.change_password(caller, people["bob"], bad)


def test_changing_the_password(store, accounts, people):
    key = accounts.create_key("laptop", "bob")
    token, caller = sign_in(accounts, "bob", people["bob"])
    other, _ = sign_in(accounts, "bob", people["bob"], True)
    annas, _ = sign_in(accounts, "anna", people["anna"])
    ends = sessions(store)[0]["expires_at"]

    new = accounts.change_password(caller, people["bob"], PASSWORD)
    assert new.startswith("lms_")
    assert accounts.identify(token) is None and accounts.identify(other) is None
    now = accounts.identify(new)
    assert (now.user, now.signed_in, now.must_change_password) == ("bob", True, False)
    assert sessions(store)[-1]["expires_at"] == ends
    assert accounts.identify(annas) and accounts.identify(key)
    assert accounts.sign_in("bob", people["bob"], False) is None
    assert accounts.sign_in("bob", PASSWORD.strip(), False) is None
    sign_in(accounts, "bob", PASSWORD)


def test_changing_the_password_refused(accounts, people):
    token, caller = sign_in(accounts, "bob", people["bob"])
    assert accounts.change_password(caller, "wrong", PASSWORD) is None
    with pytest.raises(AccountError, match="at least 12 characters"):
        accounts.change_password(caller, people["bob"], "x" * 11)
    with pytest.raises(AccountError, match="another password"):
        accounts.change_password(caller, people["bob"], people["bob"])
    assert accounts.identify(token).must_change_password
    sign_in(accounts, "bob", people["bob"])


@pytest.mark.parametrize("change", ["reset", "disable", "sign out"])
def test_what_happens_while_a_password_is_checked_counts(
    store, accounts, people, monkeypatch, change
):
    """The check takes long and is outside of the transaction."""
    _, caller = sign_in(accounts, "bob", people["bob"])
    check = passwords.check_password

    def slow(password, stored):
        found = check(password, stored)
        if change == "reset":
            accounts.reset_password("bob")
        elif change == "disable":
            accounts.change_user("bob", disabled=True)
        else:
            accounts.sign_out(caller)
        return found

    monkeypatch.setattr(accounts_module, "check_password", slow)
    assert accounts.change_password(caller, people["bob"], PASSWORD) is None
    if change != "sign out":
        monkeypatch.setattr(accounts_module, "check_password", check)
        accounts.change_user("bob", disabled=False)
        password = accounts.reset_password("bob")
        monkeypatch.setattr(accounts_module, "check_password", slow)
        assert accounts.sign_in("bob", password, False) is None
    assert sessions(store) == []


def test_hashes_are_computed_outside_of_transactions(accounts, people, monkeypatch):
    """One holds up all builds, and a hash takes long."""
    inside = []
    scrypt = passwords.hashlib.scrypt

    def noted(*args, **parameters):
        inside.append(accounts._db._db.in_transaction)
        return scrypt(*args, **parameters)

    monkeypatch.setattr(passwords.hashlib, "scrypt", noted)
    password = accounts.reset_password("bob")
    accounts.create_user("carol", Role.USER)
    _, caller = sign_in(accounts, "bob", password)
    accounts.change_password(caller, password, PASSWORD)
    assert len(inside) >= 5 and not any(inside)


# The default admin


def test_the_default_admin_has_to_choose_a_password(accounts):
    assert accounts.create_default_admin()
    [admin] = accounts.users()
    assert (admin.name, admin.role, admin.disabled) == ("admin", Role.ADMIN, False)
    assert accounts.has_default_password()
    _, caller = accounts.sign_in("admin", "localmason", False)
    assert caller.is_admin and caller.must_change_password
    with pytest.raises(AccountError, match="at least 12 characters"):
        accounts.change_password(caller, "localmason", "localmason")
    token = accounts.change_password(caller, "localmason", "a password of the owner")
    assert not accounts.identify(token).must_change_password
    assert not accounts.has_default_password()
    assert accounts.sign_in("admin", "localmason", False) is None


def test_the_default_admin_gets_the_keys_from_before(accounts):
    key = accounts.create_key("laptop")
    assert accounts.create_default_admin()
    assert accounts.identify(key).user == "admin"
    assert accounts.ownerless() == (0, 0)


def test_a_server_with_accounts_gets_no_default_admin(accounts, people):
    before = accounts.users()
    assert not accounts.create_default_admin()
    assert accounts.users() == before
    assert not accounts.has_default_password()


def test_the_default_admin_is_made_once(accounts):
    accounts.create_default_admin()
    accounts.reset_password("admin")
    assert not accounts.create_default_admin()
    assert not accounts.has_default_password()
    assert accounts.sign_in("admin", "localmason", False) is None


def test_a_disabled_default_admin_is_no_danger(accounts):
    accounts.create_default_admin()
    accounts.create_user("anna", Role.ADMIN)
    accounts.change_user("admin", disabled=True)
    assert accounts.sign_in("admin", "localmason", False) is None
    assert not accounts.has_default_password()
    accounts.change_user("admin", disabled=False)
    assert accounts.has_default_password()


def test_an_admin_made_meanwhile_stays_the_only_one(path, accounts, monkeypatch):
    def hash_slowly(password, hash_password=passwords.hash_password):
        monkeypatch.setattr(accounts_module, "hash_password", hash_password)
        with closing(Store(path)) as elsewhere:
            elsewhere.accounts.create_user("anna", Role.ADMIN)
        return hash_password(password)

    monkeypatch.setattr(accounts_module, "hash_password", hash_slowly)
    assert not accounts.create_default_admin()
    assert [user.name for user in accounts.users()] == ["anna"]

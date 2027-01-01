"""Signing in, and managing accounts and keys over the API."""

# ruff: noqa: F811 - the fixtures are imported
import asyncio
import json
import logging
import threading
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from test_app import BUILDS, WRONG, bearer, error_of, form, make_app, people, server, zipped  # noqa: F401
from test_engine import FAST, GIB, NEVER_AGAIN, PATIENCE, files_request, until

from localmason.protocol import State
from localmason.server import account_api, passwords
from localmason.server.accounts import KEYS_PER_USER, Role
from localmason.server.app import _Formatter

API = "/api/v1"
ANNAS = "a password of anna"  # as the fixture sets it
WRONG_PASSWORD = "the name or the password is wrong"
NO_KEY_FOR_THIS = "sign in on the page for this: a key cannot do it"
NEW_PASSWORD_FIRST = "choose a new password first"


class Api:
    """One app, asked by whoever has the key and from any address."""

    def __init__(self, server, people):
        self.server = server
        self.keys = people
        self.app = make_app(server)

    async def send(self, method, path, key=None, address="127.0.0.1", **options):
        """The key is a name of `people`, or a key itself."""
        headers = options.pop("headers", {}) | (bearer(self.keys.get(key, key)) if key else {})
        transport = httpx.ASGITransport(self.app, client=(address, 1234))
        async with httpx.AsyncClient(transport=transport, base_url="http://server") as client:
            return await client.request(
                method, path if path.startswith(API) else API + path, headers=headers, **options
            )

    def __call__(self, *args, **options):
        return asyncio.run(self.send(*args, **options))

    def sign_in(self, name, password, address="127.0.0.1", **more):
        body = {"name": name, "password": password, **more}
        return self("POST", "/session", address=address, json=body)

    def new_user(self, name="dora", role="user", projects=()):
        """The one-time password."""
        body = {"name": name, "role": role, "projects": list(projects)}
        response = self("POST", "/users", "anna", json=body)
        assert response.status_code == 201, response.text
        return response.json()["password"]

    def signed_in(self, name="dora", password="a password of dora", **account):
        """The token of a new user who has chosen a password."""
        one_time = self.new_user(name, **account)
        token = self.sign_in(name, one_time).json()["token"]
        body = {"old": one_time, "new": password}
        return self("POST", "/session/password", token, json=body).json()["token"]


@pytest.fixture
def api(server, people):
    return Api(server, people)


# Signing in


def test_signing_in_and_out(api):
    response = api.sign_in("anna", ANNAS)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    answer = response.json()
    token = answer["token"]
    assert answer == {
        "token": token,
        "session": {
            "user": "anna",
            "role": "admin",
            "projects": ["example", "other"],
            "signed_in": True,
            "must_change_password": False,
            "client": "page",
        },
    }
    assert api("GET", "/session", token).json() == answer["session"]
    other = api.sign_in("anna", ANNAS).json()["token"]
    response = api("DELETE", "/session", token)
    assert (response.status_code, response.content) == (204, b"")
    assert api("GET", "/session", token).status_code == 401
    assert api("GET", "/session", other).status_code == 200


def test_who_am_i_with_a_key(api):
    assert api("GET", "/session", "bob").json() == {
        "user": "bob",
        "role": "user",
        "projects": ["example"],
        "signed_in": False,
        "must_change_password": False,
        "client": "pc",
    }
    api.server.store.accounts.change_user("bob", projects=["example", "gone"])
    assert api("GET", "/session", "bob").json()["projects"] == ["example"]
    assert error_of(api("DELETE", "/session", "bob"), 403) == NO_KEY_FOR_THIS


def test_who_am_i_with_a_key_from_before_the_first_admin(server):
    session = Api(server, {})("GET", "/session", server.key).json()
    assert (session["user"], session["role"], session["client"]) == (None, None, "laptop")
    assert session["projects"] == ["example"]


@pytest.mark.parametrize(("remember", "hours"), [({}, 12), ({"remember": True}, 30 * 24)])
def test_how_long_a_sign_in_lasts(api, remember, hours):
    assert api.sign_in("anna", ANNAS, **remember).status_code == 200
    rows = api.server.store.db.rows("SELECT expires_at FROM sessions ORDER BY id DESC LIMIT 1")
    left = datetime.fromisoformat(rows[0]["expires_at"]) - datetime.now(UTC)
    assert hours - 0.1 < left.total_seconds() / 3600 <= hours


def test_a_name_in_any_capitals_and_a_password_as_it_is_typed(api):
    password = "  Grüße aus Köln "
    api.signed_in(password=password)
    assert api.sign_in("DORA", password).json()["session"]["user"] == "dora"
    for other in (password.strip(), password.lower(), password.replace("ü", "u\u0308")):
        assert error_of(api.sign_in("dora", other), 401) == WRONG_PASSWORD


def test_the_answer_does_not_tell_whether_a_name_exists(api):
    api.server.store.accounts.change_user("carl", disabled=True)
    answers = [
        [
            (response.status_code, response.text, "Retry-After" in response.headers)
            for response in [api.sign_in(name, "not the password") for _ in range(6)]
        ]
        for name in ("anna", "carl", "nobody", "no name at all", "")
    ]
    assert all(answer == answers[0] for answer in answers)
    assert [status for status, _, _ in answers[0]] == [401] * 5 + [429]


def test_waiting_after_wrong_passwords(api, monkeypatch):
    for _ in range(5):
        assert error_of(api.sign_in("anna", "wrong"), 401) == WRONG_PASSWORD
    checked = []
    monkeypatch.setattr(api.server.store.accounts, "sign_in", lambda *args: checked.append(args))
    response = api.sign_in("ANNA", ANNAS)
    assert error_of(response, 429) == "too many wrong passwords: try again in 1 seconds"
    assert response.headers["Retry-After"] == "1" and checked == []
    monkeypatch.undo()
    assert api.sign_in("anna", ANNAS, address="192.0.2.10").status_code == 200
    assert api.sign_in("bob", "wrong").status_code == 401


def test_a_right_password_ends_the_waiting(api):
    for _ in range(3):
        for _ in range(4):
            assert api.sign_in("anna", "wrong").status_code == 401
        assert api.sign_in("anna", ANNAS).status_code == 200


def test_tries_at_once_all_count(api):
    async def try_all():
        body = {"name": "anna", "password": "wrong"}
        return await asyncio.gather(*(api.send("POST", "/session", json=body) for _ in range(3)))

    # Three, as one address has no more places at once.
    assert [r.status_code for r in asyncio.run(try_all())] == [401] * 3
    assert sorted(r.status_code for r in asyncio.run(try_all())) == [401, 401, 429]


def test_where_a_sign_in_may_come_from(api, monkeypatch):
    monkeypatch.setattr(account_api, "own_gateways", lambda: frozenset({"203.0.113.1"}))
    until(lambda: api.server.engine.build_network)

    def status(address):
        return api.sign_in("anna", ANNAS, address=address).status_code

    assert [status(a) for a in ("192.0.2.10", "172.30.0.9", "203.0.113.1")] == [200, 403, 403]
    refused = api.sign_in("anna", ANNAS, address="172.30.0.9")
    assert error_of(refused, 403) == "nobody can sign in from the network of the builds"
    body = {"old": ANNAS, "new": "another password"}
    assert api("POST", "/session/password", "anna", "172.30.0.9", json=body).status_code == 403
    monkeypatch.setattr(api.server.engine, "build_network", None)
    api.server.runner.failing.add("network")
    until(lambda: status("192.0.2.10") == 403)
    refused = api.sign_in("anna", ANNAS, address="192.0.2.10")
    assert error_of(refused, 403) == "Docker has not answered yet"
    assert status("127.0.0.1") == 200


def test_signing_in_from_the_host_if_it_is_allowed(api, monkeypatch):
    monkeypatch.setattr(account_api, "own_gateways", lambda: frozenset({"203.0.113.1"}))
    until(lambda: api.server.engine.build_network)
    api.server.limits(sign_in_from_host=True)
    api.app = make_app(api.server)
    assert api.sign_in("anna", ANNAS, address="203.0.113.1").status_code == 200


@contextmanager
def held_hashes(monkeypatch):
    """Hashes that do not end before this does. Gives how many run, and the most that did."""
    scrypt, go, lock = passwords.hashlib.scrypt, threading.Event(), threading.Lock()
    seen = SimpleNamespace(running=0, most=0, go=go)

    def held(*args, **parameters):
        with lock:
            seen.running += 1
            seen.most = max(seen.most, seen.running)
        go.wait(PATIENCE)
        try:
            return scrypt(*args, **parameters)
        finally:
            with lock:
                seen.running -= 1

    monkeypatch.setattr(passwords.hashlib, "scrypt", held)
    try:
        yield seen
    finally:
        go.set()


async def until_async(condition):
    async with asyncio.timeout(PATIENCE):
        while not condition():
            await asyncio.sleep(0.005)


def sign_ins(api, count, address=None):
    """Each with a name of its own, and from several addresses if none is given."""
    return [
        asyncio.create_task(
            api.send(
                "POST",
                "/session",
                address=address or f"127.0.1.{n // 3}",
                json={"name": f"name-{n}", "password": "wrong"},
            )
        )
        for n in range(count)
    ]


def test_two_passwords_are_checked_at_once(api, monkeypatch):
    async def run():
        with held_hashes(monkeypatch) as hashes:
            waiting = sign_ins(api, 6)
            await until_async(lambda: hashes.running == 2)
            for _ in range(5):
                assert (await api.send("GET", "/builds", "bob")).status_code == 200
            assert not any(task.done() for task in waiting)
            hashes.go.set()
            answers = await asyncio.gather(*waiting)
        assert [answer.status_code for answer in answers] == [401] * 6
        assert hashes.most == 2

    asyncio.run(run())


def test_more_than_eight_that_wait_are_turned_away(api, monkeypatch):
    """And it does not count as a try. New accounts are hashed in the same place."""

    async def run():
        with held_hashes(monkeypatch) as hashes:
            waiting = sign_ins(api, 10)
            await until_async(lambda: hashes.running == 2)
            right = {"name": "anna", "password": ANNAS}
            for _ in range(6):
                answer = await api.send("POST", "/session", json=right)
                assert error_of(answer, 503) and int(answer.headers["Retry-After"]) > 0
            for path, body in (("/users", {"name": "dora", "role": "user"}),
                               ("/users/bob/reset", None)):  # fmt: skip
                answer = await api.send("POST", path, "anna", json=body)
                assert answer.status_code == 503 and "Retry-After" in answer.headers
            hashes.go.set()
            assert [a.status_code for a in await asyncio.gather(*waiting)] == [401] * 10
        assert hashes.most == 2
        assert (await api.send("POST", "/session", json=right)).status_code == 200

    asyncio.run(run())


def test_one_address_cannot_take_all_places(api, monkeypatch):
    async def run():
        with held_hashes(monkeypatch) as hashes:
            waiting = sign_ins(api, 3, "127.0.0.5")
            await until_async(lambda: hashes.running == 2)
            right = {"name": "anna", "password": ANNAS}
            for address in ("127.0.0.5", "::ffff:127.0.0.5"):
                answer = await api.send("POST", "/session", address=address, json=right)
                assert error_of(answer, 503) and int(answer.headers["Retry-After"]) > 0
            new = {"name": "dora", "role": "user"}
            change = {"old": ANNAS, "new": "another password"}
            for path, body in (("/users", new), ("/users/bob/reset", None),
                               ("/session/password", change)):  # fmt: skip
                answer = await api.send("POST", path, "anna", "127.0.0.5", json=body)
                assert answer.status_code == 503
            other = asyncio.create_task(api.send("POST", "/session", json=right))
            await asyncio.sleep(0.1)
            assert not other.done()  # it has a place, and waits for its turn
            hashes.go.set()
            assert (await other).status_code == 200
            assert [a.status_code for a in await asyncio.gather(*waiting)] == [401] * 3
        # The places are free again.
        answer = await api.send("POST", "/session", address="127.0.0.5", json=right)
        assert answer.status_code == 200

    asyncio.run(run())


@pytest.mark.parametrize(
    ("change", "status"), [({"role": Role.USER}, 403), ({"disabled": True}, 401)]
)
@pytest.mark.parametrize("ahead", [0, 2])  # so its own hash is under way, or it waits
@pytest.mark.parametrize(
    ("path", "body"),
    [("/users", {"name": "dora", "role": "admin"}), ("/users/bob/reset", None)],
)
def test_an_admin_who_is_stopped_while_a_password_is_hashed(
    api, monkeypatch, path, body, ahead, change, status
):
    accounts = api.server.store.accounts
    accounts.create_user("eve", Role.ADMIN)  # as the last admin has to stay one

    def stored():
        return [tuple(row) for row in api.server.store.db.rows("SELECT name, password FROM users")]

    async def run():
        before = stored()
        with held_hashes(monkeypatch) as hashes:
            others = sign_ins(api, ahead)
            await until_async(lambda: hashes.running == ahead)
            asked = asyncio.create_task(api.send("POST", path, "anna", json=body))
            await until_async(lambda: hashes.running == (ahead or 1))
            await asyncio.sleep(0.1)  # until it waits
            accounts.change_user("anna", **change)
            hashes.go.set()
            assert (await asked).status_code == status
            await asyncio.gather(*others)
        assert stored() == before

    asyncio.run(run())


def change_after_the_check(api, monkeypatch, change):
    """Make a change once the caller of the next request was looked at, and before it is done.

    Returns a function that tells whether the database is as it was right after the change.
    """
    store, accounts = api.server.store, api.server.store.accounts
    again, after = accounts.again, []

    def stored():
        names = ("users", "user_projects", "sessions", "keys")
        return [[tuple(row) for row in store.db.rows(f"SELECT * FROM {name}")] for name in names]

    def then_changed(caller):
        monkeypatch.setattr(accounts, "again", again)
        found = again(caller)
        change(accounts)
        after.append(stored())
        return found

    monkeypatch.setattr(accounts, "again", then_changed)
    return lambda: after == [stored()]


STOPS = {
    "demoted": lambda accounts: accounts.change_user("anna", role=Role.USER),
    "disabled": lambda accounts: accounts.change_user("anna", disabled=True),
    "reset": lambda accounts: accounts.reset_password("anna"),
}
ADMINS_CHANGES = [
    ("PATCH", "/users/anna", {"role": "admin", "disabled": False}),
    ("PATCH", "/users/bob", {"projects": []}),
    ("PATCH", "/users/nobody", {"projects": []}),  # nor is it told that there is none
    ("POST", "/users", {"name": "dora", "role": "admin"}),
    ("POST", "/users/bob/reset", None),
    ("DELETE", "/users/bob/keys/{bobs}", None),
    ("DELETE", "/users/nobody/keys/{bobs}", None),
    ("POST", "/users/bob/keys", {"name": "lasting"}),
    ("POST", "/users/nobody/keys", {"name": "lasting"}),
    ("POST", "/users/bob/keys/{bobs}/give", {"to": "anna"}),
    ("POST", "/users/nobody/keys/{bobs}/give", {"to": "anna"}),
]
OWN_CHANGES = [
    ("POST", "/keys", {"name": "lasting"}),
    ("DELETE", "/keys/{annas}", None),
    ("POST", "/session/password", {"old": ANNAS, "new": "another password"}),
]


@pytest.mark.parametrize(
    ("method", "path", "body", "stop", "status"),
    [
        *((*c, s, n) for c in ADMINS_CHANGES for s, n in (("demoted", 403), ("disabled", 401))),
        *((*c, s, 401) for c in OWN_CHANGES for s in ("disabled", "reset")),
    ],
)
def test_who_is_stopped_right_before_a_change_cannot_make_it(
    api, monkeypatch, method, path, body, stop, status
):
    """Or an admin who is disabled or demoted could undo that, and a thief could keep a key."""
    accounts = api.server.store.accounts
    accounts.create_user("eve", Role.ADMIN)  # as the last admin has to stay one
    accounts.create_key("mine", "anna")
    ids = {f"{name}s": accounts.keys(name)[0].id for name in ("anna", "bob")}
    unchanged = change_after_the_check(api, monkeypatch, STOPS[stop])
    assert error_of(api(method, path.format(**ids), "anna", json=body), status)
    assert unchanged()


@pytest.mark.parametrize("stop", ["disabled", "reset"])
def test_signing_out_of_a_sign_in_that_has_just_ended(api, monkeypatch, stop):
    api.server.store.accounts.create_user("eve", Role.ADMIN)
    unchanged = change_after_the_check(api, monkeypatch, STOPS[stop])
    assert api("DELETE", "/session", "anna").status_code == 204  # which is what was asked for
    assert unchanged()


# The password


def test_the_first_day(api):
    one_time = api.new_user(projects=["example"])
    answer = api.sign_in("dora", one_time).json()
    token = answer["token"]
    assert answer["session"]["must_change_password"]
    assert api("GET", "/session", token).json() == answer["session"]
    for method, path in (
        ("GET", "/builds"),
        ("GET", "/keys"),
        ("POST", "/keys"),
        ("GET", "/users"),
    ):
        assert error_of(api(method, path, token), 403) == NEW_PASSWORD_FIRST
    body = {"old": one_time, "new": "a password of dora"}
    changed = api("POST", "/session/password", token, json=body)
    assert changed.status_code == 200
    new = changed.json()["token"]
    assert changed.json()["session"] == answer["session"] | {"must_change_password": False}
    assert api("GET", "/session", token).status_code == 401
    assert api("GET", "/builds", new).json() == []
    assert api.sign_in("dora", one_time).status_code == 401
    assert api.sign_in("dora", "a password of dora").status_code == 200


def test_a_new_password_ends_all_sign_ins(api):
    others = [api.sign_in("anna", ANNAS).json()["token"] for _ in range(2)]
    body = {"old": ANNAS, "new": "another password"}
    new = api("POST", "/session/password", "anna", json=body).json()["token"]
    for token in (*others, "anna"):
        assert api("GET", "/session", token).status_code == 401
    assert api("GET", "/session", new).status_code == 200
    assert error_of(api("POST", "/session/password", "bob", json=body), 403) == NO_KEY_FOR_THIS


def test_a_wrong_old_password_counts_as_a_wrong_password(api):
    def change(old, new="another password"):
        return api("POST", "/session/password", "anna", json={"old": old, "new": new})

    for _ in range(3):
        assert error_of(change("wrong"), 401) == WRONG_PASSWORD
    # One that nobody may choose is refused before the old one is looked at.
    assert error_of(change("wrong", "short"), 422) == "a password needs at least 12 characters"
    for _ in range(2):
        assert api.sign_in("Anna", "wrong").status_code == 401
    assert change(ANNAS).status_code == 429 == api.sign_in("anna", ANNAS).status_code


def test_the_same_password_again(api):
    for _ in range(6):  # the old one is right, so these do not count
        response = api("POST", "/session/password", "anna", json={"old": ANNAS, "new": ANNAS})
        assert error_of(response, 422) == "choose another password than the old one"


def test_a_sign_in_that_ends_while_the_password_is_changed(api, monkeypatch):
    accounts = api.server.store.accounts
    change = accounts.change_password

    def then_disabled(*args):
        token = change(*args)
        accounts.change_user("dora", disabled=True)
        return token

    token = api.signed_in()
    monkeypatch.setattr(accounts, "change_password", then_disabled)
    body = {"old": "a password of dora", "new": "another password"}
    assert api("POST", "/session/password", token, json=body).status_code == 401


# Keys


def test_keys(api, tmp_path):
    token = api.signed_in(projects=["example"])
    assert api("GET", "/keys", token).json() == []
    response = api("POST", "/keys", token, json={"name": "main-pc"})
    assert response.status_code == 201
    made = response.json()
    assert made == {"id": made["id"], "name": "main-pc", "key": made["key"]}
    [listed] = api("GET", "/keys", token).json()
    created = datetime.fromisoformat(listed.pop("created_at"))
    assert abs((datetime.now(UTC) - created).total_seconds()) < 60
    assert listed == {"id": made["id"], "name": "main-pc", "last_used": None}

    options = form(files_request(), zipped(tmp_path))
    sent = api("POST", "/builds", made["key"], **options)
    assert (sent.status_code, sent.json()["user"], sent.json()["client"]) == (
        201, "dora", "main-pc",
    )  # fmt: skip
    assert api("GET", "/keys", token).json()[0]["last_used"] == str(datetime.now(UTC).date())
    for method, path in (("GET", "/keys"), ("POST", "/keys"), ("DELETE", f"/keys/{made['id']}")):
        assert error_of(api(method, path, made["key"]), 403) == NO_KEY_FOR_THIS

    response = api("DELETE", f"/keys/{made['id']}", token)
    assert (response.status_code, response.content) == (204, b"")
    assert api("POST", "/builds", made["key"], **options).status_code == 401
    assert error_of(api("DELETE", f"/keys/{made['id']}", token), 404) == "there is no such key"


def test_keys_that_cannot_be_made(api):
    def make(name):
        return api("POST", "/keys", "anna", json={"name": name})

    assert make("pc").status_code == 201
    assert error_of(make("pc"), 422) == "anna already has a key named pc"
    for name in ("", "a b", "x" * 65, "-x"):
        assert make(name).status_code == 422
    accounts = api.server.store.accounts
    for number in range(KEYS_PER_USER - accounts.user("anna").keys):
        accounts.create_key(f"key-{number}", "anna")
    assert error_of(make("more"), 422) == "a user can have at most 50 keys"


def test_the_keys_of_others(api):
    [bobs] = api("GET", "/users/BOB/keys", "anna").json()
    assert bobs["name"] == "pc" and bobs.keys() == {"id", "name", "created_at", "last_used"}
    for path in (f"/keys/{bobs['id']}", f"/users/carl/keys/{bobs['id']}"):
        assert error_of(api("DELETE", path, "anna"), 404) == "there is no such key"
    assert api("GET", "/session", "bob").status_code == 200
    assert api("DELETE", f"/users/bob/keys/{bobs['id']}", "anna").status_code == 204
    assert api("GET", "/session", "bob").status_code == 401
    for method, path in (("GET", "/users/nobody/keys"), ("DELETE", "/users/nobody/keys/1")):
        assert error_of(api(method, path, "anna"), 404) == "there is no user named nobody"
    assert api("DELETE", "/keys/x", "anna").status_code == 422


def test_an_admin_makes_a_key_for_a_user(api, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    sent = api("POST", "/builds", "bob", **form(files_request(), zipped(tmp_path))).json()
    response = api("POST", "/users/BOB/keys", "anna", json={"name": "laptop"})
    assert response.status_code == 201
    made = response.json()
    assert made == {"id": made["id"], "name": "laptop", "key": made["key"]}
    assert made["id"] in [key["id"] for key in api("GET", "/users/bob/keys", "anna").json()]
    session = api("GET", "/session", made["key"]).json()
    assert (session["user"], session["client"]) == ("bob", "laptop")
    assert [view["id"] for view in api("GET", "/builds", made["key"]).json()] == [sent["id"]]
    assert "anna made the key laptop of bob" in caplog.messages
    assert made["key"] not in caplog.text

    again = api("POST", "/users/bob/keys", "anna", json={"name": "laptop"})
    assert error_of(again, 422) == "bob already has a key named laptop"
    unknown = api("POST", "/users/nobody/keys", "anna", json={"name": "laptop"})
    assert error_of(unknown, 404) == "there is no user named nobody"


def test_an_admin_gives_a_key_away(api, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    accounts = api.server.store.accounts
    key = accounts.create_key("laptop", "bob")
    [given] = [each.id for each in accounts.keys("bob") if each.name == "laptop"]
    [other] = [each.id for each in accounts.keys("bob") if each.name == "pc"]
    for sender in ("bob", key):  # only the second is sent with the key that is given
        sent = api("POST", "/builds", sender, **form(files_request(), zipped(tmp_path)))
        api.server.finished(sent.json()["id"])

    def give(key_id, owner="bob", to="carl"):
        return api("POST", f"/users/{owner}/keys/{key_id}/give", "anna", json={"to": to})

    for key_id, owner in ((given, "carl"), (given, "anna"), (99, "bob")):
        assert error_of(give(key_id, owner, "anna"), 404) == "there is no such key"
    for owner, to in (("bob", "nobody"), ("nobody", "carl")):
        assert error_of(give(given, owner, to), 404) == "there is no user named nobody"
    assert error_of(give(other), 422) == "carl already has a key named pc"
    assert api("GET", "/session", key).json()["user"] == "bob"

    assert error_of(give(given, to="BOB"), 422) == "the key laptop is bob's already"

    response = give(given, "BOB", "CARL")
    assert (response.status_code, response.content) == (204, b"")
    assert api("GET", "/session", key).json()["user"] == "carl"
    assert [view["id"] for view in api("GET", "/builds", "carl").json()] == [2]
    assert [view["id"] for view in api("GET", "/builds", "bob").json()] == [1]
    assert "anna gave the key laptop of bob to carl" in caplog.messages
    assert error_of(give(given), 404) == "there is no such key"


def test_giving_a_key_to_one_who_has_50_or_is_disabled(api):
    accounts = api.server.store.accounts
    [key] = accounts.keys("bob")
    accounts.create_user("eve", Role.USER, ["example"])
    for number in range(KEYS_PER_USER):
        accounts.create_key(f"key-{number}", "eve")

    def give(to):
        return api("POST", f"/users/bob/keys/{key.id}/give", "anna", json={"to": to})

    assert error_of(give("eve"), 422) == "a user can have at most 50 keys"
    assert api("GET", "/session", "bob").json()["user"] == "bob"
    accounts.create_user("fred", Role.USER, ["example"])
    accounts.change_user("fred", disabled=True)
    assert give("fred").status_code == 204
    assert api("GET", "/session", "bob").status_code == 401  # until the account is enabled
    accounts.change_user("fred", disabled=False)
    assert api("GET", "/session", "bob").json()["user"] == "fred"


def test_a_key_given_away_cancels_builds_that_its_new_owner_may_not_send(api):
    server = api.server
    server.timing = replace(FAST, poll=60, cache=NEVER_AGAIN, sweep=NEVER_AGAIN)
    server.free = 0
    server.restart()
    api.app = make_app(server)
    accounts = server.store.accounts
    accounts.create_user("eve", Role.USER)
    server.engine.submit(files_request(), accounts.identify(api.keys["bob"]), server.zip())
    server.until_waiting(1, "low disk space on the server")
    [key] = accounts.keys("bob")
    response = api("POST", f"/users/bob/keys/{key.id}/give", "anna", json={"to": "eve"})
    assert response.status_code == 204
    reason = "eve may no longer use the project example"
    assert server.result(1) == (State.CANCELLED, None, reason)
    server.free = 100 * GIB


def test_only_an_admin_manages_keys_of_others(api):
    user = api.signed_in()
    accounts = api.server.store.accounts
    admins = accounts.create_key("mine", "anna")
    [bobs] = accounts.keys("bob")
    before = accounts.keys()
    for path, body in (
        ("/users/bob/keys", {"name": "more"}),
        (f"/users/bob/keys/{bobs.id}/give", {"to": "dora"}),
    ):
        for key in ("bob", admins):
            assert error_of(api("POST", path, key, json=body), 403) == NO_KEY_FOR_THIS
        assert error_of(api("POST", path, user, json=body), 403) == "only an admin can do this"
    assert [(key.id, key.user) for key in accounts.keys()] == [(k.id, k.user) for k in before]


# Users


def test_the_list_of_users(api):
    anna, bob, carl = api("GET", "/users", "anna").json()
    assert datetime.fromisoformat(bob.pop("created_at")).tzinfo
    assert bob == {
        "name": "bob",
        "role": "user",
        "disabled": False,
        "must_change_password": True,
        "projects": ["example"],
        "keys": 1,
    }
    assert (anna["name"], anna["role"], anna["keys"]) == ("anna", "admin", 1)
    assert carl["projects"] == ["example", "other"]


def test_a_new_user(api):
    body = {"name": "dora", "role": "user", "projects": ["other"]}
    response = api("POST", "/users", "anna", json=body)
    assert response.status_code == 201
    answer = response.json()
    assert answer.keys() == {"user", "password"}
    assert answer["user"] == api("GET", "/users", "anna").json()[-1]
    assert answer["user"]["projects"] == ["other"] and answer["user"]["must_change_password"]
    assert api.sign_in("dora", answer["password"]).status_code == 200
    response = api("POST", "/users", "anna", json={"name": "DORA", "role": "admin"})
    assert error_of(response, 422) == "there is already a user named dora"
    response = api("POST", "/users", "anna", json={"name": "eve", "role": "admin"})
    assert (response.json()["user"]["role"], response.json()["user"]["projects"]) == ("admin", [])


def test_changing_a_user(api):
    def change(**body):
        response = api("PATCH", "/users/BOB", "anna", json=body)
        assert response.status_code == 200, response.text
        assert response.json() == api("GET", "/users", "anna").json()[1]
        return response.json()

    assert change(projects=["other", "example", "other"])["projects"] == ["example", "other"]
    assert change(role="admin")["projects"] == ["example", "other"]  # what is left out stays
    user = change(role="user", projects=[])
    assert (user["role"], user["projects"], user["disabled"]) == ("user", [], False)
    assert change(disabled=True)["disabled"]
    assert api("GET", "/session", "bob").status_code == 401
    assert not change(disabled=False)["disabled"]
    assert api("GET", "/session", "bob").status_code == 200


def test_the_last_admin_has_to_stay_one(api):
    for body in ({"disabled": True}, {"role": "user"}):
        response = api("PATCH", "/users/anna", "anna", json=body)
        assert error_of(response, 422) == "anna is the last enabled admin, and has to stay one"


def test_resetting_a_password(api):
    token = api.signed_in()
    response = api("POST", "/users/Dora/reset", "anna")
    assert response.status_code == 200 and response.json().keys() == {"password"}
    assert api("GET", "/session", token).status_code == 401
    assert api.sign_in("dora", "a password of dora").status_code == 401
    answer = api.sign_in("dora", response.json()["password"])
    assert answer.json()["session"]["must_change_password"]


def test_an_unknown_user(api):
    for method, path, body in (("PATCH", "", {"disabled": True}), ("POST", "/reset", None)):
        response = api(method, f"/users/nobody{path}", "anna", json=body)
        assert error_of(response, 404) == "there is no user named nobody"


def test_a_project_that_is_not_in_the_configuration(api):
    new = {"name": "dora", "role": "user", "projects": ["example", "gone"]}
    for method, path, body in (
        ("POST", "/users", new),
        ("PATCH", "/users/bob", {"projects": ["gone"]}),
    ):
        response = api(method, path, "anna", json=body)
        assert error_of(response, 422) == "there is no project 'gone' in the configuration"
    assert [user["name"] for user in api("GET", "/users", "anna").json()] == ["anna", "bob", "carl"]


def test_projects_that_are_no_longer_in_the_configuration_can_stay(api, monkeypatch):
    accounts = api.server.store.accounts
    accounts.change_user("bob", projects=["example", "gone"])

    def change(*projects):
        return api("PATCH", "/users/bob", "anna", json={"projects": projects})

    assert change("gone", "other").json()["projects"] == ["gone", "other"]
    for name in ("never", "Gone"):
        response = change("gone", name)
        assert error_of(response, 422) == f"there is no project '{name}' in the configuration"
    assert accounts.user("bob").projects == ("gone", "other")

    # Another admin takes it away right before.
    taken = change_after_the_check(
        api, monkeypatch, lambda accounts: accounts.change_user("bob", projects=["other"])
    )
    assert error_of(change("gone"), 422) == "there is no project 'gone' in the configuration"
    assert taken()
    assert error_of(change("gone"), 422)  # once it is gone, it cannot come back


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"projects": ["other"]}, "bob may no longer use the project example"),
        ({"disabled": True}, "the account bob is disabled"),
    ],
)
def test_a_change_cancels_queued_builds_at_once(api, change, reason):
    server = api.server
    server.timing = replace(FAST, poll=60, cache=NEVER_AGAIN, sweep=NEVER_AGAIN)
    server.free = 0
    server.restart()
    api.app = make_app(server)
    bob = server.store.accounts.identify(api.keys["bob"])
    server.engine.submit(files_request(), bob, server.zip())
    server.until_waiting(1, "low disk space on the server")
    assert api("PATCH", "/users/bob", "anna", json=change).status_code == 200
    assert server.result(1) == (State.CANCELLED, None, reason)
    server.free = 100 * GIB


def test_the_caller_is_looked_at_again_once_the_body_is_there(api):
    """Or an admin could begin a request, and end it long after having become a user."""
    accounts = api.server.store.accounts
    accounts.create_user("eve", Role.ADMIN)  # as the last admin has to stay one
    body = json.dumps({"name": "dora", "role": "admin"}).encode()

    def send(change):
        async def slowly():
            yield body[:5]
            accounts.change_user("anna", **change)
            yield body[5:]

        headers = {"Content-Type": "application/json", "Content-Length": str(len(body))}
        return api("POST", "/users", "anna", headers=headers, content=slowly())

    assert error_of(send({"role": Role.USER}), 403) == "only an admin can do this"
    accounts.change_user("anna", role=Role.ADMIN)
    assert send({"disabled": True}).status_code == 401
    assert "dora" not in [user.name for user in accounts.users()]


# What is sent


BODIES = [
    ("POST", "/session", {"name": "bob", "password": "wrong"}),
    ("POST", "/session/password", {"old": ANNAS, "new": "another password"}),
    ("POST", "/keys", {"name": "new"}),
    ("POST", "/users", {"name": "dora", "role": "user"}),
    ("PATCH", "/users/bob", {"disabled": False}),
    ("POST", "/users/bob/keys", {"name": "new"}),
    ("POST", "/users/bob/keys/1/give", {"to": "carl"}),
]
SECRET = "hunter2-hunter2"


@pytest.mark.parametrize(("method", "path", "body"), BODIES)
def test_a_body_that_is_not_right(api, method, path, body):
    """It is refused without quoting it, as a password may be in any place by mistake."""
    bad = [
        {},
        None,
        [SECRET],
        body | {"more": 1},
        body | {SECRET: 1},
        *(body | {name: {SECRET: SECRET}} for name in body),
        *(body | {name: [SECRET]} for name in body),
    ]
    for wrong in bad:
        response = api(method, path, "anna", json=wrong)
        assert SECRET not in error_of(response, 422), wrong
    for raw in (b"", b"{", SECRET.encode(), b'{"name": "' + SECRET.encode()):
        headers = {"Content-Type": "application/json"}
        response = api(method, path, "anna", headers=headers, content=raw)
        assert SECRET not in error_of(response, 422)
    response = api(method, path, "anna", content=json.dumps(body))  # without its type
    assert error_of(response, 422)
    for raw in (b"\xff", b"[" * 60_000):
        response = api(method, path, "anna", headers=headers, content=raw)
        assert error_of(response, 400)


def test_values_that_are_not_right(api):
    for body in ({"role": SECRET}, {"projects": SECRET}, {"projects": [[SECRET]]},
                 {"disabled": SECRET}):  # fmt: skip
        assert SECRET not in error_of(api("PATCH", "/users/bob", "anna", json=body), 422)


HALF = "\ud800"  # half a character, which JSON can have and UTF-8 cannot


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        *(
            (method, path, body | {name: value + HALF})
            for method, path, body in BODIES
            for name, value in body.items()
            if isinstance(value, str)
        ),
        ("PATCH", "/users/bob", {"projects": [HALF]}),
        ("PATCH", "/users/bob", {HALF: 1}),
        ("POST", "/users", {"name": "dora", "role": "user", "projects": [HALF]}),
    ],
)
def test_half_a_character(api, method, path, body):
    headers = {"Content-Type": "application/json"}
    content = json.dumps(body).encode()  # which writes it as \ud800
    assert error_of(api(method, path, "anna", headers=headers, content=content), 422)


def test_without_a_key_only_a_small_body_is_read(api):
    """Or anybody could fill the server's memory."""
    longest = {"name": "x" * 64, "password": "\U0001f600" * 1024, "remember": True}
    assert api("POST", "/session", json=longest).status_code == 401
    response = api("POST", "/session", json=longest | {"more": "x" * 65536})
    assert error_of(response, 413) == "the request is larger than 65536 bytes"


def test_a_long_name_is_not_kept(api):
    for name, password in (("x" * 65, "wrong"), ("anna", "x" * 1025)):
        assert api.sign_in(name, password).status_code == 422


# The log


def test_each_change_is_in_the_log_and_no_secret(api, caplog):
    caplog.set_level(logging.DEBUG)
    secrets = [ANNAS, WRONG, *api.keys.values()]

    def logged(method, path, key="anna", **options):
        caplog.clear()
        response = api(method, path, key, **options)
        assert response.status_code < 300, response.text
        if response.content:
            answer = response.json()
            if isinstance(answer, dict):
                secrets.extend(
                    answer[name] for name in ("key", "password", "token") if name in answer
                )
        text = "\n".join(_Formatter().format(record) for record in caplog.records)
        assert not [secret for secret in secrets if secret in text + caplog.text]
        lines = [r.getMessage() for r in caplog.records if r.name == account_api.__name__]
        return lines, response

    def only(*args, **options):
        [line] = logged(*args, **options)[0]
        return line

    new = {"name": "dora", "role": "user", "projects": ["other", "example"]}
    [line], response = logged("POST", "/users", json=new)
    assert line == "anna made the account dora: user, projects example, other"
    one_time = response.json()["password"]
    change = {"role": "admin", "disabled": False, "projects": []}
    assert only("PATCH", "/users/DORA", json=change) == (
        "anna changed the account dora: role admin, disabled no, projects none"
    )
    signing_in = {"name": "dora", "password": one_time}
    lines, response = logged("POST", "/session", None, json=signing_in)
    assert lines == []
    token = response.json()["token"]
    secrets.append("a password of dora")
    lines, response = logged(
        "POST", "/session/password", token, json={"old": one_time, "new": "a password of dora"}
    )
    assert lines == ["dora changed the password of dora"]
    token = response.json()["token"]
    lines, response = logged("POST", "/keys", token, json={"name": "pc"})
    assert lines == ["dora made the key pc of dora"]
    pc = response.json()["id"]
    assert only("DELETE", f"/keys/{pc}", token) == "dora revoked the key pc of dora"
    [key] = logged("GET", "/users/bob/keys")[1].json()
    assert only("DELETE", f"/users/BOB/keys/{key['id']}") == "anna revoked the key pc of bob"
    assert only("POST", "/users/DORA/reset") == "anna reset the password of dora"

    caplog.clear()
    for response in (
        api.sign_in("anna", SECRET),
        api.sign_in(SECRET, "wrong"),
        api("POST", "/session/password", "anna", json={"old": SECRET, "new": SECRET}),
        api("POST", "/keys", "anna", json={"name": SECRET, "more": 1}),
        api("DELETE", "/keys/99", "anna"),
        api("PATCH", "/users/bob", "anna", json={"projects": ["gone"]}),
    ):
        assert response.status_code >= 400
    assert SECRET not in caplog.text
    assert not [r for r in caplog.records if r.name == account_api.__name__]

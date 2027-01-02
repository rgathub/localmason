"""Who may do what. The table itself, and that every request is checked against it."""

# ruff: noqa: F811 - the fixtures are imported
import json
import logging

import pytest
from fastapi import APIRouter
from test_app import (
    BUILDS,
    HEALTH,
    WRONG,
    ask,
    bearer,
    error_of,
    make_app,
    people,  # noqa: F401
    server,  # noqa: F401
    web,  # noqa: F401
)
from test_engine import PATIENCE, until
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect

from localmason.protocol import CLOSE_NO_BUILD, State
from localmason.server.access import RULES, Who, methods, refusal, rule
from localmason.server.accounts import Caller, Role

NO_KEY_FOR_THIS = "sign in on the page for this: a key cannot do it"
ONLY_ADMINS = "only an admin can do this"
NEW_PASSWORD_FIRST = "choose a new password first"

OLD_KEY = Caller("laptop", ("key", 1))
KEY = Caller("pc", ("key", 2), 2, "bob", Role.USER, frozenset())
ADMINS_KEY = Caller("pc", ("key", 3), 1, "anna", Role.ADMIN)
USER = Caller("page", ("session", 1), 2, "bob", Role.USER, frozenset())
ADMIN = Caller("page", ("session", 2), 1, "anna", Role.ADMIN)
NEW_USER = Caller("page", ("session", 3), 3, "carl", Role.USER, frozenset(), True)
NEW_ADMIN = Caller("page", ("session", 4), 4, "dora", Role.ADMIN, None, True)


def addresses(routes):
    """All that routes answer. An included router is one entry, which holds its own routes."""
    found = []
    for route in routes:
        if router := getattr(route, "original_router", None):
            assert route.include_context.prefix == ""
            found += addresses(router.routes)
        else:  # fails for any other kind, which has no path
            found += [(method, route.path) for method in getattr(route, "methods", ["WEBSOCKET"])]
    return found


def test_every_address_has_a_rule(server):
    """In the same order, as both the table and the app take the first that fits."""
    app = make_app(server)
    assert addresses(app.routes) == list(RULES)
    more = APIRouter()
    more.add_api_route("/forgotten", lambda: None)
    app.include_router(more)
    assert addresses(app.routes) == [*RULES, ("GET", "/forgotten")]


@pytest.mark.parametrize(
    ("who", "keys", "user", "admin", "new"),
    [
        (Who.ANYONE, None, None, None, None),
        (Who.KNOWN, None, None, None, NEW_PASSWORD_FIRST),
        (Who.WHOEVER, None, None, None, None),
        (Who.NEW_PASSWORD, NO_KEY_FOR_THIS, None, None, None),
        (Who.SIGNED_IN, NO_KEY_FOR_THIS, None, None, NEW_PASSWORD_FIRST),
        (Who.ADMIN, NO_KEY_FOR_THIS, ONLY_ADMINS, None, NEW_PASSWORD_FIRST),
    ],
)
def test_refusals(who, keys, user, admin, new):
    assert [refusal(who, key) for key in (OLD_KEY, KEY, ADMINS_KEY)] == [keys] * 3
    assert (refusal(who, USER), refusal(who, ADMIN)) == (user, admin)
    assert refusal(who, NEW_USER) == refusal(who, NEW_ADMIN) == new


def test_a_rule_is_only_for_its_own_method_and_path():
    assert rule("GET", HEALTH) is Who.ANYONE
    assert rule("GET", f"{BUILDS}/1") is rule("WEBSOCKET", f"{BUILDS}/1/events") is Who.KNOWN
    for method, path in (
        ("HEAD", HEALTH),
        ("OPTIONS", HEALTH),
        ("get", HEALTH),
        ("WEBSOCKET", HEALTH),
        ("GET", f"{BUILDS}/1/events"),
        ("GET", f"{HEALTH}/"),
        ("GET", f"/{HEALTH}"),
        ("GET", f"{BUILDS}/"),
        ("GET", f"{BUILDS}/1/"),
        ("GET", f"{BUILDS}//logs"),
        ("GET", f"{BUILDS}/1/2/logs"),
        ("GET", HEALTH.upper()),
        ("GET", f"{BUILDS}/{{build_id}}/more"),
        ("GET", "*"),
        ("GET", ""),
    ):
        assert rule(method, path) is None, (method, path)
    assert rule("GET", "/api/v1/session") is Who.WHOEVER
    assert rule("DELETE", "/api/v1/users/bob/keys/1") is Who.ADMIN
    assert methods("/api/v1/session") == ["POST", "GET", "DELETE"]
    assert methods(BUILDS) == ["POST", "GET"]
    assert methods(f"{BUILDS}/1/events") == methods("/nothing") == []


def answer(web, method, path, key=None):
    """The status and the error, if it is one. 101 for a WebSocket that is opened."""
    headers = bearer(key) if key else {}
    if method != "WEBSOCKET":
        status, body, _ = web.raw(method, path, headers)
        return status, json.loads(body).get("error") if status >= 400 else None
    try:
        with connect(f"ws://127.0.0.1:{web.port}{path}", additional_headers=headers, proxy=None):
            return 101, None
    except InvalidStatus as refused:
        return refused.response.status_code, json.loads(refused.response.body)["error"]


@pytest.fixture
def callers(server, people):
    """A key or sign-in for each of the callers above, but the old key."""
    accounts = server.store.accounts
    keys = {KEY: people["bob"], ADMINS_KEY: server.key, ADMIN: people["anna"]}
    for caller in (NEW_USER, NEW_ADMIN):
        name = f"new-{caller.role}"
        password = accounts.create_user(name, caller.role)
        keys[caller] = accounts.sign_in(name, password, False)[0]
    password = accounts.reset_password("bob")
    _, bob = accounts.sign_in("bob", password, False)
    return keys | {USER: accounts.change_password(bob, password, "a password of bob")}


@pytest.mark.parametrize(("address", "who"), RULES.items())
def test_who_may_do_what(server, callers, web, address, who):
    method, path = address
    names = dict.fromkeys(("name", "project", "secret"), "nobody")
    path = path.format(build_id=9, key_id=9, image_id="none", **names)
    for key in (None, WRONG):
        assert (answer(web, method, path, key)[0] == 401) == (who is not Who.ANYONE)
    for caller, key in callers.items():
        status, error = answer(web, method, path, key)
        if why := refusal(who, caller):
            assert (status, error) == (403, why)
        else:
            # Past the gate, where there is no such build and nothing was sent.
            assert status not in (401, 403, 405) and error != "Not Found"


def test_an_address_without_a_rule_is_refused(server, people):
    app = make_app(server)

    @app.get("/api/v1/forgotten")
    async def forgotten():
        return "secret"

    for key in people.values():
        response = ask(server, "GET", "/api/v1/forgotten", app, headers=bearer(key))
        assert error_of(response, 404) == "Not Found"


def test_an_unknown_path(server, web):
    for path in ("/nothing", f"{BUILDS}/", f"/{BUILDS}", f"{HEALTH}/", f"{BUILDS}/1/events"):
        assert answer(web, "GET", path)[0] == 401
        assert answer(web, "GET", path, server.key) == (404, "Not Found")
    for path in ("/nothing", BUILDS):
        assert answer(web, "WEBSOCKET", path)[0] == 401
        assert answer(web, "WEBSOCKET", path, server.key) == (404, "Not Found")


@pytest.mark.parametrize(
    ("method", "path", "allowed"),
    [
        ("DELETE", BUILDS, "POST, GET"),
        ("OPTIONS", BUILDS, "POST, GET"),
        ("HEAD", BUILDS, "POST, GET"),
        ("POST", HEALTH, "GET"),
        ("PUT", f"{BUILDS}/1", "GET"),
        ("GET", f"{BUILDS}/1/cancel", "POST"),
    ],
)
def test_another_method(server, web, method, path, allowed):
    assert web.raw(method, path)[0] == 401
    status, _, headers = web.raw(method, path, bearer(server.key))
    assert (status, headers["Allow"]) == (405, allowed)


def test_other_spellings_of_a_path(server, web):
    """They lead to the same place, so the same rule holds. Only the exact one needs no key."""
    for path in ("/api/v1/%68ealth", "/api/v1%2Fhealth", "/api/v1/%62uilds"):
        assert answer(web, "GET", path)[0] == 401
        assert answer(web, "GET", path, server.key) == (200, None)
    for path in (
        "/api/v1/%2568ealth",
        "/api/v1%2F%2Fhealth",
        "/api/v1/x/../health",
        f"{HEALTH}%0A",
    ):
        assert answer(web, "GET", path)[0] == 401
        assert answer(web, "GET", path, server.key) == (404, "Not Found")


def test_another_users_build(server, people, web):
    server.runner.script(1, 1, block=True)
    server.submit()  # which is the admin's
    server.until_started(1)
    for method, what in (("GET", ""), ("GET", "/logs"), ("POST", "/cancel")):
        for build_id in (1, 9):
            found = answer(web, method, f"{BUILDS}/{build_id}{what}", people["bob"])
            assert found == (404, f"there is no build {build_id}")
    for build_id in (1, 9):  # a WebSocket has a close code for it
        with web.follow(build_id, key=people["bob"]) as events:
            with pytest.raises(ConnectionClosed) as end:
                events.recv(PATIENCE)
        assert (end.value.rcvd.code, end.value.rcvd.reason) == (CLOSE_NO_BUILD, "")
    server.runner.release(1, 1)
    assert server.finished(1).state == State.PASSED  # and was not cancelled


def test_the_log_names_the_caller(server, caplog):
    caplog.set_level(logging.INFO)

    def logged(path, key):
        caplog.clear()
        ask(server, "GET", path, headers=bearer(key))

        def lines():
            records = list(caplog.records)
            return [r.getMessage() for r in records if r.name == "localmason.server.http"]

        until(lines)  # it follows the answer
        [line] = lines()
        return line.rpartition(",")[0]

    assert logged(BUILDS, WRONG) == f"127.0.0.1 GET {BUILDS} 401"
    assert logged(BUILDS, server.key) == f"127.0.0.1 laptop GET {BUILDS} 200"
    accounts = server.store.accounts
    token, _ = accounts.sign_in("anna", accounts.create_user("anna", Role.ADMIN), False)
    assert logged(BUILDS, server.key) == f"127.0.0.1 laptop (anna) GET {BUILDS} 200"
    assert logged(BUILDS, token) == f"127.0.0.1 anna GET {BUILDS} 403"
    assert logged("/nothing", token) == "127.0.0.1 anna GET /nothing 404"

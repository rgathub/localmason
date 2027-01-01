"""The part of the API for signing in, and for managing accounts and keys.

access.py has the rules of who may use which address. Each change of an account or a key is
logged, with who did it, and never with a secret. Changes by localmason-admin are not.
"""

import logging
import math
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import date, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi import Path as InPath
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException

from localmason.server import access
from localmason.server.accounts import AccountError, Accounts, Caller, Role, User
from localmason.server.config import Config
from localmason.server.engine import Engine
from localmason.server.http import API, Threads, nobody, unavailable
from localmason.server.passwords import MOST, check_rules
from localmason.server.signin import Patience, own_gateways, refused_from, same_address
from localmason.server.store import Store

AT_ONCE = 2  # hashes of passwords, as each takes 32 MB and a processor
WAITING = 8  # more of them that may wait for their turn
FROM_ONE_ADDRESS = 3  # of all these, so that one device cannot keep out the others

# With a limit pydantic also refuses half a character, a lone surrogate, which the database and
# the log cannot take.
Name = Annotated[str, Field(max_length=64)]
Password = Annotated[str, Field(max_length=MOST)]
KeyId = Annotated[int, InPath(ge=0, le=2**63 - 1)]

logger = logging.getLogger(__name__)


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SignIn(_Body):
    name: Name
    password: Password
    remember: bool = False


class NewPassword(_Body):
    old: Password
    new: Password


class NewKey(_Body):
    name: Name


class NewUser(_Body):
    name: Name
    role: Role
    projects: list[Name] = []


class UserChange(_Body):
    """What is left out, or null, stays as it is."""

    role: Role | None = None
    disabled: bool | None = None
    projects: list[Name] | None = None


class Session(BaseModel):
    """Who the caller is, and what it may do."""

    user: str | None
    role: Role | None
    projects: list[str]  # those of the configuration that it may use
    signed_in: bool
    must_change_password: bool
    client: str


class SignedIn(BaseModel):
    token: str
    session: Session


class KeyView(BaseModel):
    id: int
    name: str
    created_at: datetime
    last_used: date | None


class CreatedKey(BaseModel):
    id: int
    name: str
    key: str


class CreatedUser(BaseModel):
    user: User
    password: str


class OneTimePassword(BaseModel):
    password: str


class Passwords:
    """Everything that hashes a password goes through here, few at a time."""

    def __init__(self, patience: Patience):
        self._patience = patience
        self._threads = Threads(AT_ONCE)
        self._going: Counter[str] = Counter()  # by address, and those that wait, too

    def _check_room(self, address: str) -> None:
        if (
            self._going.total() >= AT_ONCE + WAITING
            or self._going[same_address(address)] >= FROM_ONE_ADDRESS
        ):
            raise unavailable("the server is checking other passwords: try again shortly", 5)

    async def run[T](self, address: str, call: Callable[..., T], *args) -> T:
        self._check_room(address)
        place = Counter([same_address(address)])
        self._going += place
        try:
            return await self._threads.run(call, *args)
        finally:
            self._going -= place  # which also forgets an address that has none left

    async def check[T](self, name: str, address: str, call: Callable[..., T | None], *args) -> T:
        """Make a call that returns None if the password is wrong, unless it is too early."""
        if wait := math.ceil(self._patience.wait(name, address)):
            raise HTTPException(
                429,
                f"too many wrong passwords: try again in {wait} seconds",
                {"Retry-After": str(wait)},
            )
        self._check_room(address)  # before it counts as a try
        self._patience.begin(name, address)
        try:
            found = await self.run(address, call, *args)
        except AccountError:  # about something else, as the password was right
            self._patience.succeeded(name, address)
            raise
        if found is None:
            raise HTTPException(401, "the name or the password is wrong")
        self._patience.succeeded(name, address)
        return found


def _keys(accounts: Accounts, user: str) -> list[KeyView]:
    return [
        KeyView(id=key.id, name=key.name, created_at=key.created_at, last_used=key.last_used)
        for key in accounts.keys(user)
    ]


def _listed(projects: Iterable[str]) -> str:
    return f"projects {', '.join(sorted(set(projects))) or 'none'}"


def _told(change: UserChange) -> str:
    """What was asked for, for the log."""
    said = []
    if change.role is not None:
        said.append(f"role {change.role}")
    if change.disabled is not None:
        said.append(f"disabled {'yes' if change.disabled else 'no'}")
    if change.projects is not None:
        said.append(_listed(change.projects))
    return ", ".join(said)


def account_routes(config: Config, store: Store, engine: Engine, threads: Threads) -> APIRouter:
    accounts = store.accounts
    passwords = Passwords(Patience())

    def as_now(request: Request) -> Caller:
        """The caller, unless it has lost the right to this request since it was begun."""
        caller = accounts.again(request.state.caller)
        if caller is None:
            raise nobody()
        if why := access.refusal(access.rule(request.method, request.scope["path"]), caller):
            raise HTTPException(403, why)
        return caller

    async def check_again(request: Request) -> None:
        """Gate has checked the caller, but before the body came, which can take any time."""
        if hasattr(request.state, "caller"):  # not for who signs in
            request.state.caller = await threads.run(as_now, request)

    # A change is made in another thread call, before which the caller may lose the right to it.
    # So as_now() is called again in the transaction of the change. Only signing out and a new
    # password do without: they look at the sign-in itself.
    routes = APIRouter(prefix=API, dependencies=[Depends(check_again)])

    def session_of(caller: Caller) -> Session:
        return Session(
            user=caller.user,
            role=caller.role,
            projects=[name for name in sorted(config.projects) if caller.may_use(name)],
            signed_in=caller.signed_in,
            must_change_password=caller.must_change_password,
            client=caller.client,
        )

    def address_of(request: Request) -> str:
        return request.client.host if request.client else ""

    async def check_address(request: Request) -> str:
        """Where the request comes from, if somebody may sign in from there."""
        address = address_of(request)
        gateways = await threads.run(own_gateways)
        if why := refused_from(address, engine.build_network, gateways, config.sign_in_from_host):
            raise HTTPException(403, why)
        return address

    def check_projects(names: Iterable[str]) -> None:
        for name in names:
            if name not in config.projects:
                raise AccountError(f"there is no project {name!r} in the configuration")

    @routes.post("/session")
    async def sign_in(request: Request, body: SignIn) -> SignedIn:
        address = await check_address(request)
        token, caller = await passwords.check(
            body.name, address, accounts.sign_in, body.name, body.password, body.remember
        )
        return SignedIn(token=token, session=session_of(caller))

    @routes.get("/session")
    async def who_am_i(request: Request) -> Session:
        return session_of(request.state.caller)

    @routes.delete("/session", status_code=204)
    async def sign_out(request: Request) -> None:
        await threads.run(accounts.sign_out, request.state.caller)

    @routes.post("/session/password")
    async def change_password(request: Request, body: NewPassword) -> SignedIn:
        caller = request.state.caller
        address = await check_address(request)
        try:
            check_rules(body.new)  # here already, as it tells nothing about the old one
        except ValueError as error:
            raise HTTPException(422, str(error)) from None

        def change() -> tuple[str, Caller] | None:
            token = accounts.change_password(caller, body.old, body.new)
            if token is None:
                return None
            logger.info("%s changed the password of %s", caller.user, caller.user)
            now = accounts.identify(token)
            return (token, now) if now else None  # the account was disabled just now

        token, now = await passwords.check(caller.user, address, change)
        return SignedIn(token=token, session=session_of(now))

    @routes.get("/keys")
    async def list_keys(request: Request) -> list[KeyView]:
        return await threads.run(_keys, accounts, request.state.caller.user)

    @routes.post("/keys", status_code=201)
    async def create_key(request: Request, body: NewKey) -> CreatedKey:
        user = request.state.caller.user

        def create() -> CreatedKey:
            with store.db.transaction():  # so that nobody revokes it before its ID is read
                as_now(request)
                key = accounts.create_key(body.name, user)
                [key_id] = [each.id for each in accounts.keys(user) if each.name == body.name]
            logger.info("%s made the key %s of %s", user, body.name, user)
            return CreatedKey(id=key_id, name=body.name, key=key)

        return await threads.run(create)

    def revoke(request: Request, user: str, key_id: int) -> None:
        with store.db.transaction():
            caller = as_now(request)
            found = [key for key in accounts.keys(user) if key.id == key_id]
            if not (found and accounts.revoke_key(key_id, user)):
                raise HTTPException(404, "there is no such key")
        logger.info("%s revoked the key %s of %s", caller.user, found[0].name, found[0].user)

    @routes.delete("/keys/{key_id}", status_code=204)
    async def revoke_key(request: Request, key_id: KeyId) -> None:
        await threads.run(revoke, request, request.state.caller.user, key_id)

    @routes.get("/users")
    async def list_users() -> list[User]:
        return await threads.run(accounts.users)

    @routes.post("/users", status_code=201)
    async def create_user(request: Request, body: NewUser) -> CreatedUser:
        check_projects(body.projects)

        def create() -> CreatedUser:
            password = accounts.create_user(
                body.name, body.role, body.projects, check=lambda: as_now(request)
            )
            logger.info(
                "%s made the account %s: %s, %s",
                request.state.caller.user,
                body.name,
                body.role,
                _listed(body.projects),
            )
            return CreatedUser(user=accounts.user(body.name), password=password)

        return await passwords.run(address_of(request), create)

    @routes.patch("/users/{name}")
    async def change_user(request: Request, name: str, body: UserChange) -> User:
        changes = body.model_dump(exclude_none=True)
        if not changes:
            raise HTTPException(422, "give a role, disabled or projects to change")
        check_projects(body.projects or ())

        def change() -> User:
            user = accounts.change_user(name, **changes, check=lambda: as_now(request))
            engine.look_again()  # its queued builds may have to go
            logger.info(
                "%s changed the account %s: %s", request.state.caller.user, user.name, _told(body)
            )
            return user

        return await threads.run(change)

    @routes.post("/users/{name}/reset")
    async def reset_password(request: Request, name: str) -> OneTimePassword:
        def reset() -> OneTimePassword:
            password = accounts.reset_password(name, check=lambda: as_now(request))
            user = accounts.user(name).name  # as it is written
            logger.info("%s reset the password of %s", request.state.caller.user, user)
            return OneTimePassword(password=password)

        return await passwords.run(address_of(request), reset)

    @routes.get("/users/{name}/keys")
    async def list_keys_of(name: str) -> list[KeyView]:
        return await threads.run(_keys, accounts, name)

    @routes.delete("/users/{name}/keys/{key_id}", status_code=204)
    async def revoke_key_of(request: Request, name: str, key_id: KeyId) -> None:
        await threads.run(revoke, request, name, key_id)

    return routes

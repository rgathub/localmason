"""Users, their keys and their sign-ins, kept in the database, and whom a request comes from.

Of passwords, keys and sign-ins only a hash is stored. Hashing a password takes long, and a
transaction holds up everything else. So that is done before one, which then looks again whether
the account has changed meanwhile.
"""

import hashlib
import json
import re
import secrets
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from time import monotonic

from localmason.server.config import NAME_PATTERN
from localmason.server.database import Database, utc
from localmason.server.passwords import (
    check_password,
    check_rules,
    hash_password,
    one_time_password,
)

DEFAULT_ADMIN, DEFAULT_PASSWORD = "admin", "localmason"  # which a new server starts with
KEYS_PER_USER = 50
SIGN_IN = timedelta(hours=12)
REMEMBERED = timedelta(days=30)
PAGE = "page"  # the client of a sign-in
NOTE_PAUSE = 60  # seconds before "last used" is written again after that failed


class Role(StrEnum):
    USER = "user"
    ADMIN = "admin"


_PROJECTS = "(SELECT json_group_array(project) FROM user_projects WHERE user_id = users.id)"
# One statement for all about a caller, so that it is from one moment.
# Once there is an admin, a key without an owner is not valid. Only an older server leaves one.
_KEY = f"""
SELECT 'key' AS kind, keys.id, keys.name AS client, keys.last_used, keys.user_id,
    users.name AS user, role, disabled, 0 AS must_change, {_PROJECTS} AS projects
FROM keys LEFT JOIN users ON users.id = keys.user_id
WHERE (keys.user_id IS NOT NULL OR NOT EXISTS (SELECT 1 FROM users WHERE role = '{Role.ADMIN}'))
"""
_SESSION = f"""
SELECT 'session' AS kind, sessions.id, '{PAGE}' AS client, sessions.user_id,
    users.name AS user, role, disabled, must_change, {_PROJECTS} AS projects
FROM sessions JOIN users ON users.id = sessions.user_id
"""
_USER = f"""
SELECT *, {_PROJECTS} AS projects,
    (SELECT COUNT(*) FROM keys WHERE user_id = users.id) AS keys FROM users
"""


@dataclass(frozen=True)
class Caller:
    """Who sends a request. One without a user has a key from before the first admin."""

    client: str  # the key's name, or "page"
    credential: tuple[str, int]  # ("key" or "session", its id)
    user_id: int | None = None
    user: str | None = None
    role: Role | None = None
    projects: frozenset[str] | None = None  # None: all
    must_change_password: bool = False  # never for a key, which goes on working meanwhile

    @property
    def signed_in(self) -> bool:
        return self.credential[0] == "session"

    @property
    def is_admin(self) -> bool:
        """A key has only the rights of a user, also if it belongs to an admin."""
        return self.signed_in and self.role is Role.ADMIN

    @property
    def sees_all(self) -> bool:
        return self.is_admin or self.user_id is None

    def may_use(self, project: str) -> bool:
        return self.projects is None or project in self.projects


@dataclass(frozen=True)
class User:
    name: str
    role: Role
    disabled: bool
    must_change_password: bool
    projects: tuple[str, ...]  # sorted
    created_at: datetime
    keys: int  # how many


@dataclass(frozen=True)
class Key:
    id: int
    user: str | None
    name: str
    created_at: datetime
    last_used: date | None


class AccountError(ValueError):
    """Refused. The message is for the person."""


class NoSuchUser(AccountError):
    def __init__(self, name: str):
        super().__init__(f"there is no user named {name}")


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> str:
    return utc(datetime.now(UTC))


def _check_name(kind: str, name: str) -> None:
    if not re.fullmatch(NAME_PATTERN, name):
        raise AccountError(
            f"a {kind} name is up to 64 letters, digits, '.', '_' and '-', "
            "starting with a letter or digit"
        )


def _check_key_name(name: str) -> None:
    """A build from the page says "page" where another names its key."""
    if name.casefold() == PAGE:
        raise AccountError(f'a key cannot be named "{PAGE}", as builds from the page are')


def _view(row: sqlite3.Row) -> User:
    return User(
        name=row["name"],
        role=Role(row["role"]),
        disabled=bool(row["disabled"]),
        must_change_password=bool(row["must_change"]),
        projects=tuple(sorted(json.loads(row["projects"]))),
        created_at=datetime.fromisoformat(row["created_at"]),
        keys=row["keys"],
    )


def _caller(row: sqlite3.Row) -> Caller | None:
    if row["disabled"]:
        return None
    if row["user_id"] is None:
        return Caller(row["client"], (row["kind"], row["id"]))
    role = Role(row["role"])
    return Caller(
        client=row["client"],
        credential=(row["kind"], row["id"]),
        user_id=row["user_id"],
        user=row["user"],
        role=role,
        projects=None if role is Role.ADMIN else frozenset(json.loads(row["projects"])),
        must_change_password=bool(row["must_change"]),
    )


class Accounts:
    """Safe to share between threads."""

    def __init__(self, db: Database):
        self._db = db
        self._note_after = 0.0  # when "last used" may be written, by monotonic()

    # Whom a request comes from

    def identify(self, token: str) -> Caller | None:
        """Whose key or sign-in this is. None if it is not, or no longer, a valid one."""
        if token.startswith("lms_"):
            return self._session("sessions.hash = ?", _hash(token))
        rows = self._db.rows(f"{_KEY} AND keys.hash = ?", (_hash(token),))
        caller = _caller(rows[0]) if rows else None
        today = datetime.now(UTC).date().isoformat()
        if caller and rows[0]["last_used"] != today and monotonic() >= self._note_after:
            # It is only for information, so a key also works while the disk is full, and no
            # request waits for it.
            try:
                self._db.execute_now(
                    "UPDATE keys SET last_used = ? WHERE id = ?", (today, rows[0]["id"])
                )
            except sqlite3.OperationalError:
                self._note_after = monotonic() + NOTE_PAUSE
        return caller

    def again(self, caller: Caller) -> Caller | None:
        """The same caller as it is now. None if its key or sign-in is no longer valid."""
        _, credential_id = caller.credential
        if caller.signed_in:
            return self._session("sessions.id = ?", credential_id)
        rows = self._db.rows(f"{_KEY} AND keys.id = ?", (credential_id,))
        return _caller(rows[0]) if rows else None

    def _session(self, condition: str, value: str | int) -> Caller | None:
        rows = self._db.rows(f"{_SESSION} WHERE {condition} AND expires_at > ?", (value, _now()))
        return _caller(rows[0]) if rows else None

    # Users

    def has_admin(self) -> bool:
        return bool(self._db.rows("SELECT 1 FROM users WHERE role = ? LIMIT 1", (Role.ADMIN,)))

    def ownerless(self) -> tuple[int, int]:
        """How many keys and builds have no owner: what the first admin gets."""
        [[keys, builds]] = self._db.rows(
            "SELECT (SELECT COUNT(*) FROM keys WHERE user_id IS NULL), "
            "(SELECT COUNT(*) FROM builds WHERE user_id IS NULL)"
        )
        return keys, builds

    def create_user(
        self,
        name: str,
        role: Role,
        projects: Iterable[str] = (),
        *,
        password: str | None = None,
        check: Callable[[], None] = lambda: None,
    ) -> str:
        """Return a one-time password, which is random unless one is given. The first admin gets
        all keys and builds without an owner.

        check is called once the password is hashed, and may raise to refuse the change.
        """
        _check_name("user", name)
        password = password or one_time_password()
        stored = hash_password(password)
        with self._db.transaction():
            check()
            first = not self.has_admin()
            if first and role != Role.ADMIN:
                raise AccountError("the first account must be an admin")
            if taken := self._find(name):
                raise AccountError(f"there is already a user named {taken['name']}")
            self._db.execute(
                "INSERT INTO users (name, role, password, must_change, created_at) "
                "VALUES (?, ?, ?, 1, ?)",
                (name, role, stored, _now()),
            )
            user_id = self._user(name)["id"]
            self._allow(user_id, projects)
            if first:
                for table in ("keys", "builds"):
                    self._db.execute(
                        f"UPDATE {table} SET user_id = ? WHERE user_id IS NULL", (user_id,)
                    )
        return password

    def create_default_admin(self) -> bool:
        """Give a server without accounts an admin with a password that everybody knows. It is
        good only for choosing another. Returns whether it did."""

        def still_none() -> None:
            if self.users():  # localmason-admin has made one meanwhile
                raise AccountError("there are accounts already")

        try:
            still_none()
            self.create_user(DEFAULT_ADMIN, Role.ADMIN, password=DEFAULT_PASSWORD, check=still_none)
        except AccountError:
            return False
        return True

    def has_default_password(self) -> bool:
        """Whether anybody could still take over the default admin. Takes as long as a sign-in."""
        row = self._find(DEFAULT_ADMIN)
        if row is None or row["disabled"] or not row["must_change"]:
            return False
        return check_password(DEFAULT_PASSWORD, row["password"])

    def change_user(
        self,
        name: str,
        *,
        role: Role | None = None,
        disabled: bool | None = None,
        projects: Iterable[str] | None = None,
        check: Callable[[], None] = lambda: None,
    ) -> User:
        """Change what is not None. Disabling ends the sign-ins of the user.

        check is called first in the transaction, and may raise to refuse the change.
        """
        with self._db.transaction():
            check()
            row = self._user(name)
            user_id = row["id"]
            new_role = Role(row["role"]) if role is None else role
            new_disabled = bool(row["disabled"]) if disabled is None else disabled
            others = self._db.rows(
                "SELECT 1 FROM users WHERE role = ? AND NOT disabled AND id != ? LIMIT 1",
                (Role.ADMIN, user_id),
            )
            if not others and (new_role != Role.ADMIN or new_disabled):
                raise AccountError(f"{row['name']} is the last enabled admin, and has to stay one")
            self._db.execute(
                "UPDATE users SET role = ?, disabled = ? WHERE id = ?",
                (new_role, new_disabled, user_id),
            )
            if new_disabled:
                self._end_sessions(user_id)
            if projects is not None:
                self._allow(user_id, projects)
            return self.user(name)

    def reset_password(self, name: str, *, check: Callable[[], None] = lambda: None) -> str:
        """Return a new one-time password, and end the sign-ins of the user.

        check is as for create_user().
        """
        password = one_time_password()
        stored = hash_password(password)
        with self._db.transaction():
            check()
            user_id = self._user(name)["id"]
            self._set_password(user_id, stored, must_change=True)
        return password

    def user(self, name: str) -> User:
        return _view(self._user(name))

    def users(self) -> list[User]:
        """In the order they were made."""
        return [_view(row) for row in self._db.rows(f"{_USER} ORDER BY id")]

    def _find(self, name: str) -> sqlite3.Row | None:
        """Names are compared without regard to capitals."""
        rows = self._db.rows(f"{_USER} WHERE name = ?", (name,))
        return rows[0] if rows else None

    def _user(self, name: str) -> sqlite3.Row:
        row = self._find(name)
        if row is None:
            raise NoSuchUser(name)
        return row

    def _allow(self, user_id: int, projects: Iterable[str]) -> None:
        self._db.execute("DELETE FROM user_projects WHERE user_id = ?", (user_id,))
        for project in set(projects):
            self._db.execute("INSERT INTO user_projects VALUES (?, ?)", (user_id, project))

    def _set_password(self, user_id: int, stored: str, *, must_change: bool) -> None:
        self._db.execute(
            "UPDATE users SET password = ?, must_change = ? WHERE id = ?",
            (stored, must_change, user_id),
        )
        self._end_sessions(user_id)

    # Sign-ins

    def sign_in(self, name: str, password: str, remember: bool) -> tuple[str, Caller] | None:
        """A token and whose it is. None does not tell what is wrong, and neither does the time."""
        row = self._find(name)
        stored = row["password"] if row and not row["disabled"] else None
        if not check_password(password, stored):
            return None
        with self._db.transaction():
            row = self._find(name)
            if row["disabled"] or row["password"] != stored:
                return None
            ends = datetime.now(UTC) + (REMEMBERED if remember else SIGN_IN)
            token = self._add_session(row["id"], utc(ends))
            return token, self.identify(token)

    def change_password(self, caller: Caller, old: str, new: str) -> str | None:
        """End all sign-ins of the user and return the token of a new one, which ends when the
        caller's would have. None if the old password is wrong or the sign-in is not valid."""
        if not caller.signed_in:
            raise AccountError("sign in to change the password")
        try:
            check_rules(new)
        except ValueError as error:
            raise AccountError(str(error)) from None
        stored = self._password_of(caller)
        if not check_password(old, stored):
            return None
        if new == old:
            raise AccountError("choose another password than the old one")
        new_stored = hash_password(new)
        with self._db.transaction():
            if self._password_of(caller) != stored:
                return None
            _, session_id = caller.credential
            [[ends]] = self._db.rows("SELECT expires_at FROM sessions WHERE id = ?", (session_id,))
            self._set_password(caller.user_id, new_stored, must_change=False)
            return self._add_session(caller.user_id, ends)

    def sign_out(self, caller: Caller) -> None:
        if caller.signed_in:
            self._db.execute("DELETE FROM sessions WHERE id = ?", (caller.credential[1],))

    def delete_ended_sessions(self) -> None:
        self._db.execute("DELETE FROM sessions WHERE expires_at <= ?", (_now(),))

    def _password_of(self, caller: Caller) -> str | None:
        """The stored password, as long as the caller is still signed in."""
        rows = self._db.rows(
            "SELECT password FROM sessions JOIN users ON users.id = sessions.user_id "
            "WHERE sessions.id = ? AND expires_at > ? AND NOT disabled",
            (caller.credential[1], _now()),
        )
        return rows[0]["password"] if rows else None

    def _add_session(self, user_id: int, ends: str) -> str:
        token = "lms_" + secrets.token_urlsafe(32)
        self._db.execute(
            "INSERT INTO sessions (user_id, hash, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (user_id, _hash(token), _now(), ends),
        )
        return token

    def _end_sessions(self, user_id: int) -> None:
        self._db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))

    # Keys

    def create_key(self, name: str, user: str | None = None) -> str:
        """Return a new key. Only its hash is stored, so it cannot be read back."""
        _check_name("key", name)
        _check_key_name(name)
        key = "lm_" + secrets.token_urlsafe(32)
        with self._db.transaction():
            user_id = None
            if user is not None:
                user_id = self._check_room(user, name)
            elif self.has_admin():
                raise AccountError("a key needs a user to belong to")
            elif self._has_key(None, name):
                raise AccountError(f"there is already a key named {name}")
            self._db.execute(
                "INSERT INTO keys (user_id, name, hash, created_at) VALUES (?, ?, ?, ?)",
                (user_id, name, _hash(key), _now()),
            )
        return key

    def keys(self, user: str | None = None) -> list[Key]:
        """Those of a user, or all. Oldest first."""
        condition, params = "", ()
        if user is not None:
            condition, params = "WHERE user_id = ?", (self._user(user)["id"],)
        rows = self._db.rows(
            "SELECT keys.id, users.name AS user, keys.name, keys.created_at, last_used "
            f"FROM keys LEFT JOIN users ON users.id = user_id {condition} "
            "ORDER BY keys.created_at, keys.id",
            params,
        )
        return [
            Key(
                id=row["id"],
                user=row["user"],
                name=row["name"],
                created_at=datetime.fromisoformat(row["created_at"]),
                last_used=date.fromisoformat(row["last_used"]) if row["last_used"] else None,
            )
            for row in rows
        ]

    def revoke_key(self, key_id: int, user: str | None = None) -> bool:
        """False if there is no such key, or if it is not that user's."""
        if user is None:
            return self._db.execute("DELETE FROM keys WHERE id = ?", (key_id,)) == 1
        with self._db.transaction():
            owner = self._user(user)["id"]
            deleted = self._db.execute(
                "DELETE FROM keys WHERE id = ? AND user_id = ?", (key_id, owner)
            )
        return deleted == 1

    def give_key(self, key_id: int, user: str) -> None:
        """Make it another user's, with the builds that were sent with it."""
        with self._db.transaction():
            row = self._user(user)
            receiver = row["id"]
            rows = self._db.rows("SELECT name, user_id FROM keys WHERE id = ?", (key_id,))
            if not rows:
                raise AccountError("there is no such key")
            [(key_name, owner)] = rows
            if owner == receiver:
                raise AccountError(f"the key {key_name} is {row['name']}'s already")
            _check_key_name(key_name)
            self._check_room(user, key_name)
            self._db.execute("UPDATE keys SET user_id = ? WHERE id = ?", (receiver, key_id))
            self._db.execute("UPDATE builds SET user_id = ? WHERE key_id = ?", (receiver, key_id))

    def _check_room(self, user: str, key_name: str) -> int:
        """Refuse a key that the user cannot have as well, and return the user's ID."""
        row = self._user(user)
        if self._has_key(row["id"], key_name):
            raise AccountError(f"{row['name']} already has a key named {key_name}")
        if row["keys"] >= KEYS_PER_USER:
            raise AccountError(f"a user can have at most {KEYS_PER_USER} keys")
        return row["id"]

    def _has_key(self, user_id: int | None, name: str) -> bool:
        return bool(
            self._db.rows("SELECT 1 FROM keys WHERE user_id IS ? AND name = ?", (user_id, name))
        )

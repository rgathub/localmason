"""Who may do what: one table for every address of the API and of the web page.

Gate checks each request against it. What has no entry is refused, so a route that is forgotten
here cannot be reached. Which builds a caller sees is decided by the store.
"""

from enum import Enum, auto

from starlette.routing import compile_path

from localmason.server.accounts import Caller


class Who(Enum):
    ANYONE = auto()  # also without a key
    KNOWN = auto()  # a key or a sign-in
    WHOEVER = auto()  # the same, also a sign-in that must first choose a password
    NEW_PASSWORD = auto()  # a sign-in, also such a one
    SIGNED_IN = auto()
    ADMIN = auto()  # an admin's sign-in


# In the order of the app's routes, as the first that fits counts there as well.
RULES: dict[tuple[str, str], Who] = {
    ("GET", "/api/v1/health"): Who.ANYONE,
    ("POST", "/api/v1/builds"): Who.KNOWN,
    ("GET", "/api/v1/builds"): Who.KNOWN,
    ("GET", "/api/v1/builds/{build_id}"): Who.KNOWN,
    ("GET", "/api/v1/builds/{build_id}/logs"): Who.KNOWN,
    ("POST", "/api/v1/builds/{build_id}/cancel"): Who.KNOWN,
    ("WEBSOCKET", "/api/v1/builds/{build_id}/events"): Who.KNOWN,
    ("GET", "/api/v1/passes"): Who.KNOWN,
    ("POST", "/api/v1/session"): Who.ANYONE,
    ("GET", "/api/v1/session"): Who.WHOEVER,
    ("DELETE", "/api/v1/session"): Who.NEW_PASSWORD,
    ("POST", "/api/v1/session/password"): Who.NEW_PASSWORD,
    ("GET", "/api/v1/keys"): Who.SIGNED_IN,
    ("POST", "/api/v1/keys"): Who.SIGNED_IN,
    ("DELETE", "/api/v1/keys/{key_id}"): Who.SIGNED_IN,
    ("GET", "/api/v1/users"): Who.ADMIN,
    ("POST", "/api/v1/users"): Who.ADMIN,
    ("PATCH", "/api/v1/users/{name}"): Who.ADMIN,
    ("POST", "/api/v1/users/{name}/reset"): Who.ADMIN,
    ("GET", "/api/v1/users/{name}/keys"): Who.ADMIN,
    ("POST", "/api/v1/users/{name}/keys"): Who.ADMIN,
    ("DELETE", "/api/v1/users/{name}/keys/{key_id}"): Who.ADMIN,
    ("POST", "/api/v1/users/{name}/keys/{key_id}/give"): Who.ADMIN,
    ("GET", "/api/v1/queue"): Who.KNOWN,
    ("POST", "/api/v1/queue/pause"): Who.ADMIN,
    ("POST", "/api/v1/queue/resume"): Who.ADMIN,
    ("POST", "/api/v1/builds/{build_id}/first"): Who.ADMIN,
    ("GET", "/api/v1/projects"): Who.KNOWN,
    ("GET", "/api/v1/builds/{build_id}/artifacts"): Who.KNOWN,
    ("POST", "/api/v1/builds/{build_id}/artifacts/link"): Who.KNOWN,
    # Whoever has the address, which holds a secret and works once.
    ("GET", "/api/v1/downloads/{secret}"): Who.ANYONE,
    ("GET", "/api/v1/storage"): Who.ADMIN,
    ("DELETE", "/api/v1/storage/caches/{project}"): Who.ADMIN,
    ("DELETE", "/api/v1/storage/packages"): Who.ADMIN,
    ("DELETE", "/api/v1/storage/images/{image_id}"): Who.ADMIN,
    # The files of the web page, which hold nothing secret.
    ("GET", "/"): Who.ANYONE,
    ("GET", "/page/app.js"): Who.ANYONE,
    ("GET", "/page/api.js"): Who.ANYONE,
    ("GET", "/page/dom.js"): Who.ANYONE,
    ("GET", "/page/signin.js"): Who.ANYONE,
    ("GET", "/page/account.js"): Who.ANYONE,
    ("GET", "/page/builds.js"): Who.ANYONE,
    ("GET", "/page/build.js"): Who.ANYONE,
    ("GET", "/page/newbuild.js"): Who.ANYONE,
    ("GET", "/page/keys.js"): Who.ANYONE,
    ("GET", "/page/users.js"): Who.ANYONE,
    ("GET", "/page/storage.js"): Who.ANYONE,
    ("GET", "/page/style.css"): Who.ANYONE,
    ("GET", "/page/icon.svg"): Who.ANYONE,
}
# Compiled by Starlette, so that a path fits here exactly if it fits the route.
_PATTERNS = [(method, compile_path(path)[0], who) for (method, path), who in RULES.items()]


def rule(method: str, path: str) -> Who | None:
    """None if there is no such address, or not with this method. The path is the decoded one."""
    for known, pattern, who in _PATTERNS:
        if known == method and pattern.match(path):
            return who
    return None


def methods(path: str) -> list[str]:
    """The HTTP methods that a path has."""
    return [
        method for method, pattern, _ in _PATTERNS if method != "WEBSOCKET" and pattern.match(path)
    ]


def refusal(who: Who, caller: Caller) -> str | None:
    """Why a caller may not do this, or None."""
    if who in (Who.ANYONE, Who.WHOEVER):
        return None
    if caller.must_change_password and who is not Who.NEW_PASSWORD:
        return "choose a new password first"
    if who is Who.KNOWN:
        return None
    if not caller.signed_in:
        return "sign in on the page for this: a key cannot do it"
    if who is Who.ADMIN and not caller.is_admin:
        return "only an admin can do this"
    return None

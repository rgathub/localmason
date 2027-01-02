"""The web page: a few fixed files, read once and served from memory.

No path is made from what a request says, so no other file can be asked for. The files hold nothing
secret and are served without a key: what the page shows, it asks the API for.
"""

from pathlib import Path

from fastapi import APIRouter, Response

FOLDER = Path(__file__).parent / "page"
# From each path to the file and its content type. Each path has a rule in access.py as well.
FILES: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/page/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/page/api.js": ("api.js", "text/javascript; charset=utf-8"),
    "/page/dom.js": ("dom.js", "text/javascript; charset=utf-8"),
    "/page/signin.js": ("signin.js", "text/javascript; charset=utf-8"),
    "/page/account.js": ("account.js", "text/javascript; charset=utf-8"),
    "/page/builds.js": ("builds.js", "text/javascript; charset=utf-8"),
    "/page/build.js": ("build.js", "text/javascript; charset=utf-8"),
    "/page/newbuild.js": ("newbuild.js", "text/javascript; charset=utf-8"),
    "/page/keys.js": ("keys.js", "text/javascript; charset=utf-8"),
    "/page/users.js": ("users.js", "text/javascript; charset=utf-8"),
    "/page/storage.js": ("storage.js", "text/javascript; charset=utf-8"),
    "/page/style.css": ("style.css", "text/css; charset=utf-8"),
    "/page/icon.svg": ("icon.svg", "image/svg+xml"),
}
_HEADERS = {
    # Only what this server serves itself, and nothing inline. Nobody may frame the page.
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
        "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


def page_routes() -> APIRouter:
    """Reads the files, so that a missing one stops the start and not a later request."""
    router = APIRouter()
    for path, (name, kind) in FILES.items():
        router.add_api_route(path, _serve((FOLDER / name).read_bytes(), kind), methods=["GET"])
    return router


def _serve(content: bytes, kind: str):
    async def page_file() -> Response:
        return Response(content, media_type=kind, headers=_HEADERS)

    return page_file

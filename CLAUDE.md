# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

LocalMason is a self-hosted build server and its command-line client, in one Python package. The server (FastAPI,
SQLite, the Docker SDK) queues commands and runs each step in a container. To use LocalMason from another project,
see `docs/claude-instructions.md` instead.

## Commands

```sh
uv sync
uv run ruff check . && uv run ruff format --check .
uv run pytest                                  # all but the Docker and browser tests; takes several minutes
uv run pytest tests/test_engine.py -k name     # one test
uv run pytest -m browser tests/browser         # the web page, in a browser
sh tools/check_image.sh IMAGE                  # does a built server image run a build? Linux with Docker
```

The browser tests need Playwright's Chromium, or an installed browser that `LOCALMASON_TEST_BROWSER` names, such as
`msedge`. The tests in `tests/docker` need Linux, root and Docker. `CONTRIBUTING.md` has both. CI runs everything on
every pull request. The image is published only from a `v*.*.*` tag, which must match the version in
`pyproject.toml` and have a section in `CHANGELOG.md`.

## Architecture

`ARCHITECTURE.md` has the whole picture, and each module's docstring has its rules. The ones that matter most:

- Only `server/runner.py` talks to Docker. It touches only containers with this server's labels.
- A client never chooses an image, a mount, a privilege or a limit.
- When in doubt a build ends as `error`, never as `passed`. Store why a build is stopped before stopping it.
- `protocol.py`, `source.py`, `gittree.py` and `client/` must not import anything from the `server` extra.
- `server/app.py` is async on one thread: whatever can block goes through `Threads`.
- The server unpacks as root, so every path and link is checked first. Nothing in `workspace.py` follows a link.

## Rules

- This repository is public. No real addresses, keys, tokens, email addresses or configuration in files or commits.
- Every container that the code, a script or a guide creates has a name that begins with `localmason`.
- Keep the examples in the documentation working: `tests/test_docs.py` checks them.
- Add a line to `CHANGELOG.md` for what users notice.

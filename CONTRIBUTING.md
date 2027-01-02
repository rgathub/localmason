# Contributing to LocalMason

Thanks for helping. Bug reports, fixes and small improvements are all welcome.
Everyone taking part is expected to follow the [code of conduct](CODE_OF_CONDUCT.md).

## Reporting a bug

Open an issue with the bug report form. The most useful things to include are:

- the versions of the client (`localmason --version`) and the server
  (`docker exec localmason localmason-admin --version`);
- what each of them runs on;
- the command, and the last lines that the client printed;
- the lines around the problem from `docker logs localmason`.

Never post a key or a token, and remove private paths and names.

Security problems go through [SECURITY.md](SECURITY.md), not public issues.

## Setting up

You need Git and [uv](https://docs.astral.sh/uv/), which also gets the right Python.

```sh
uv sync
uv run pytest
```

[ARCHITECTURE.md](ARCHITECTURE.md) shows how the parts fit together.

## Making a change

1. Fork the repository and create a branch from `main`.
2. Write a test that fails without your change, where that's practical.
3. Run the same checks as CI, which runs them on Linux and Windows:

   ```sh
   uv run ruff check .
   uv run ruff format --check .
   uv run pytest -n auto    # with as many processes as there are cores
   ```

4. If your change affects how containers run, run the Docker tests too. They need Linux, root and Docker,
   and only touch containers that they made:

   ```sh
   docker build -t localmason:test .
   docker pull python:3.13-slim-trixie
   data=$(mktemp -d)
   sudo env LOCALMASON_TEST_IMAGE="$(docker image inspect -f '{{.Id}}' python:3.13-slim-trixie)" \
     LOCALMASON_TEST_SERVER_IMAGE="$(docker image inspect -f '{{.Id}}' localmason:test)" \
     LOCALMASON_TEST_DATA="$data" LOCALMASON_TEST_HOST_DATA="$data" \
     .venv/bin/pytest -m docker tests/docker    # -n 3 --dist loadgroup runs three at a time
   ```

5. If it affects the web page, run its tests in a browser too. They use Playwright's Chromium, or an installed
   browser that you name, such as `msedge` or `chrome`:

   ```sh
   uv run playwright install chromium    # not needed with LOCALMASON_TEST_BROWSER=msedge
   uv run pytest -n auto -m browser tests/browser
   ```

6. If it affects the server image, build it and check that it runs a build:

   ```sh
   docker build -t localmason:check .
   sh tools/check_image.sh localmason:check
   ```

7. What reads bytes from others, such as a zip or a registry's list, has a fuzz target in `fuzz/`.
   `uv run pytest` runs each with a few hundred inputs. Atheris, which searches for more, runs on Linux only,
   and in CI on pull requests and each week:

   ```sh
   uv run --group fuzz python fuzz/fuzz_zip.py -max_total_time=120
   ```

   It writes an input that it fails on to a file, which the same command takes in place of the option.

8. Update the documentation when a command or a setting changes, and add a line to `CHANGELOG.md`. Tests hold
   the examples in the documentation to the code.
9. Open a pull request against `main`. CI must pass before it can be merged.

## The logo

The logo is `docs/logo.svg`, and `src/localmason/server/page/icon.svg` is the same file. GitHub shows
`docs/social-preview.png` when somebody shares a link to the repository. After a change of the logo, make that
picture again, with a browser as for the tests:

```sh
uv run python tools/social_preview.py
```

GitHub does not take it from the repository. Its owner uploads it in the repository's **Settings**, under
**General**, **Social preview**: **Edit**, then **Upload an image**.

## Guidelines

- **The Docker socket is as powerful as root.** Only `runner.py` talks to Docker. Clients can never choose an
  image, a mount, a privilege or a limit, and the server touches only containers that carry its own labels.
- **Never a wrong pass.** When something is unclear, a build ends as `error`, not as `passed`.
- **The client stays small.** What it imports must not need anything from the `server` extra.
- **Dependencies:** keep them few, and pin GitHub Actions to commits. Use `uv add`, commit `uv.lock`, and record
  what the server image gains in `THIRD_PARTY_NOTICES.md`.
- **A new kind of project** needs an image and a configuration entry, not a change to the server. See
  [docs/projects.md](docs/projects.md).

By contributing, you agree that your contributions are licensed under the
[MIT License](LICENSE).

<p align="center"><img src="docs/logo.svg" alt="" width="96" height="96"></p>

# LocalMason

[![CI](https://github.com/rgathub/localmason/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/rgathub/localmason/actions/workflows/ci.yml)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/rgathub/localmason/badge)](https://scorecard.dev/viewer/?uri=github.com/rgathub/localmason)

LocalMason is a build server that you run yourself, with a command-line client. You send it a
command and the files to run it on. It queues the command, runs it in a Docker container with fixed
limits, and tells you whether it passed.

It is for a person or a small team with a spare Linux machine, such as a home server, and a PC that is
too busy with tests. Several people, scripts or AI coding sessions can share one server: builds wait in
one queue instead of competing for one processor.

```text
your PC                              your server
localmason client  -- HTTP -->  localmason server  -- Docker -->  one container per step of a build
```

- **Your files as they are.** A build runs on your Git working folder with its uncommitted changes, or
  on a commit that the server fetches from GitHub.
- **Results you can trust.** Every build records the Git tree ID of its files. Later you can ask whether
  exactly the files of a commit have passed.
- **Any language.** A project is a Docker image and a few lines of configuration.
- **Accounts.** Each person has their own keys. A user sends builds only to the projects that an admin allows,
  and sees only their own builds.
- **A web page.** Watch builds and their logs, start builds from GitHub, and manage the queue, keys and users in a
  browser, also on a phone.
- **Files from builds.** Get what a build made, such as an app, back into your working folder.

LocalMason does not build Docker images, or run Windows or GPU jobs.

## What is new

| New | What you get |
| --- | --- |
| Files from builds | `--get` brings what a build made back to your folder |
| Package cache | Projects can share one store of downloads |
| Cleaning up | An admin can see what caches and old images take, and remove them |

## Quick start

You need a Linux machine with Docker and cgroup version 2, and Git on your PC.

1. **Set up the server.** [docs/unraid.md](docs/unraid.md) has every step. It is written for Unraid, and
   only the folders differ elsewhere. At the end you have an address, such as `http://server:8090`, an
   admin account and a key.
2. **Add a project** to the server's configuration: [docs/projects.md](docs/projects.md).
3. **Install the client** on your PC with [uv](https://docs.astral.sh/uv/):

   ```text
   uv tool install git+https://github.com/rgathub/localmason
   ```

4. **Set two environment variables** on your PC: `LOCALMASON_URL` to the address and `LOCALMASON_KEY` to
   the key.
5. **Run something**, from inside a Git repository:

   ```text
   localmason run --project example --files . -- python -m pytest
   ```

## Commands

```text
localmason run --project example --files . -- python -m pytest
localmason run --project example --github owner/name@main -- python -m pytest
localmason run --project example --files . --get dist/app -- python tools/build.py
localmason get 42
localmason status 42
localmason watch 42
localmason logs 42
localmason cancel 42
localmason list
localmason check HEAD --project example -- python -m pytest
```

| Command | What it does |
| --- | --- |
| `run` | Sends a build, and follows it to its result. With `--detach` it returns once the build is queued |
| `get` | Fetches the files of a build that was sent with `--get` |
| `status` | Shows the state of a build, or its result |
| `watch` | Follows a build from the start of its log to its result |
| `logs` | Prints the log of a build as far as it goes |
| `cancel` | Cancels a queued or running build |
| `list` | Lists the latest builds |
| `check` | Asks whether a command has passed on exactly the files of a commit, with the project's present settings |

A key belongs to an account, and these commands know only the builds of that account, also `check`. The build
of another user is like one that does not exist.

Everything after the first `--` is the command, and it is passed on unchanged. No shell reads it on the
server. For shell features, run a shell: `-- sh -c "make && make test"`.

`--files` sends the whole Git repository around the folder: tracked files as they are now, and untracked
files that Git does not ignore. The `.git` folder is never sent. `--tracked-only` and `--exclude` leave out
untracked files: see [what is sent](docs/projects.md#what-is-sent).

`--get PATH` brings back a file or folder that the build made, if it passes, and replaces what an earlier build put
there. It refuses to replace anything else, unless you allow it for files that Git ignores: see
[files from a build](docs/projects.md#files-from-a-build). The server needs
[a folder for them](docs/unraid.md#files-from-builds).

Ctrl+C stops following and leaves the build running. `--json` prints one JSON object as the result; all
commands but `logs` have it. `localmason run --help` explains every option. The client is also installed
under the shorter name `lmason`. `localmason --version` prints its version.

The client ignores proxy settings and does not follow redirects.

Most of this also works in a browser, at the server's address: see [the page](docs/unraid.md#the-page). Only files
from your PC need the client.

## Exit codes

These are the codes of `run`, `get`, `watch` and `status`:

| Code | Meaning |
| --- | --- |
| 0 | The build passed |
| its own | The build failed. This is the exit code of the command or setup command that failed, or 1 if there is none |
| 120 | The server cannot be reached or failed, or it could not run the build. This says nothing about your code |
| 121 | The build timed out |
| 122 | The build was cancelled |
| 123 | Wrong usage, settings, key or request |
| 124 | The build is not finished yet. Only `status` and `get` return this |
| 125 | The build passed, but its files could not be fetched. Only `run --get` and `get` return this |
| 130 | You stopped the client with Ctrl+C. The build goes on |
| 143 | The system stopped the client (SIGTERM). The build goes on |

A command can return one of these codes itself, so read the last line of the output as well. It always
names the state, such as `Build 42 passed` or `Build 42 failed: exit code 1`. For 125 it is `Build 42 passed, but its
files were not fetched: ...`.

With `--detach`, and for `logs`, `cancel` and `list`, 0 means only that the request worked. `check` returns
0 if there is such a pass and 1 if there is none.

## Risks that you accept

Read this before you install it.

- **The server holds the Docker socket, and access to that socket is equal to root on the host.** A
  serious bug in LocalMason could give somebody control of the whole machine. To lower the risk, clients
  cannot choose images, mounts, privileges or limits, and builds never get the socket.
- **Builds are not for untrusted code.** They run without root and with limits, but they share the kernel of the
  machine and can use the internet, so they can also send away what they read. They cannot reach each other or
  the private addresses of your home network, apart from what you allow. They can still look up names there, and
  reach what is open at [your public address](docs/unraid.md#what-builds-can-reach). If you set
  `block_home_network = false`, they reach every device on your network, the host and its guest shares included.
- **Traffic is not encrypted.** Keys, passwords, files and logs travel as plain HTTP, also those of the web page. Use
  LocalMason on a network you trust, and never make it reachable from the internet. For the page, you can
  [put HTTPS in front](docs/unraid.md#https-with-a-proxy).
- **Whoever may send builds to a project can read what its builds get**, such as the files of its private
  repository. Allow each user only the projects that they may see.
- **Builds of one project share a package cache**, so one build can change what the next one finds there, also
  the build of another user. Users of one project have to trust each other.
- **A shutdown can falsify a result.** If the machine or its Docker service shuts down or restarts during a
  build, and its command answers the stop signal with exit code 0, the build can be recorded as passed. If
  only Docker restarts, it can also be recorded as failed. Neither counts: run the build again.
- **Without swap limits in the kernel, as on Unraid,** a build stays within its memory only while the
  machine has no swap.

## More

- [Set up the server](docs/unraid.md)
- [Add a project](docs/projects.md)
- [Instructions for Claude Code](docs/claude-instructions.md)
- [How it is built](ARCHITECTURE.md)
- [What has changed](CHANGELOG.md)

Bug reports and fixes are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md). Please report security problems
privately, as [SECURITY.md](SECURITY.md) says.

## Licence

[MIT](LICENSE). [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) lists what the server image contains from others.

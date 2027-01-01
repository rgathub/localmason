# LocalMason: design

LocalMason is a self-hosted build server and its command-line client.

Status: approved by the owner on 2026-12-31, with the total resource limit added at their request. Later the same day the owner asked for support for other kinds of project, such as Java, and for the short command name `lmason`. Date: 2026-12-31.

Items marked **(my call)** were chosen by Claude and not stated by the owner.

## Intent

Several Claude Code sessions run tests and builds at once on one Windows PC and push it to 100% CPU, while a home Unraid server is mostly idle. Move that work to the server through one shared queue, and make each result easy for a person or a Claude session to read.

## Goals

- Submit files plus a command through an authenticated API. The server queues the job, runs it and reports the result.
- Accept two kinds of source: a commit fetched from GitHub, or uploaded files that may be uncommitted.
- Follow progress by WebSocket or by polling.
- Fetch logs during and after a build.
- Provide a small client that queues a build, shows progress, and shows success or failure details.
- Run the server as a Docker container on Unraid.

## Non-goals for version 1

- Unity builds, Windows-only builds and GPU jobs.
- Building Docker images inside a build.
- Access from the internet, a web dashboard, or multiple servers.
- Downloading files that a build produces **(my call)**. Version 1 returns the result and logs only.
- Replacing GitHub Actions, or changing the owner's rule that tests must pass on this PC before a push.

## What would make it a failure

- A build slows down the server's other containers noticeably.
- A build is given access to server secrets, Unraid's folders or Docker. Shares that allow guest access over the network are covered under Accepted risks.
- A result is reported as passed when the command failed, never ran, or ran on different files.
- A session cannot tell a failed test from a broken build server.

## Approaches considered

1. **A new container per build. Chosen by the owner.** Clean start, separate tools and limits per project. The server needs the Docker socket, which is equivalent to root on Unraid.
2. Everything inside the server container. Simpler, no socket, but builds could affect each other or read the server's keys, and one image would need every tool.
3. A separate Docker inside the setup. Keeps builds off the main Docker, but normally needs a privileged container and extra upkeep.

## Overview

```text
Windows PC                         Unraid
localmason client --HTTP/WebSocket--> localmason server container --Docker socket--> build container (one per build)
                                   | SQLite, logs, config
                                   +-- fetches commits from GitHub
```

Technology **(my call)**: Python 3.13, FastAPI, SQLite. The client is a Python command-line tool installed with `uv tool install`. Both live in one repository, `localmason`, which is planned to be open source.

Because the repository will be public, it holds only generic code, documentation and example configuration. The real configuration, project list, server address, keys and tokens stay outside it, on the server or in environment variables. Commits use the author's GitHub no-reply address. The owner picks a licence before it is published.

## Source

### GitHub commit

- The client sends `owner/name` and a commit, branch or tag. The server resolves it to a full commit ID when the build is accepted, and records it.
- Only repositories listed in the server configuration are allowed.
- Private repositories use a fine-grained GitHub token with read-only Contents access to the chosen repositories. The owner creates it. It is given to the server container only, and never to a build, a log or an API response.
- An unpushed commit fails with a message that suggests uploading files instead.

### Uploaded files

- The client uploads a zip of the project as Git would commit it: tracked files with their current changes, plus untracked files not covered by `.gitignore`. Deleted files are left out.
- It uses a temporary Git index, so the owner's real index and working files are never touched.
- The zip holds the exact content Git would store, including Linux line endings where Git normalizes them, and keeps executable bits. Export attributes and `core.autocrlf` must not alter it.
- Before uploading, the client prints the file count and size, and lists untracked files that are included.
- `--tracked-only` leaves out all untracked files, and `--exclude <pattern>` leaves out chosen untracked files. Use these for stray files that will not be committed, because an extra file changes the fingerprint **(my call)**. Changes to tracked files are always sent.
- Untracked files that look like secrets (`.env`, private keys, credential files such as `.npmrc` and `.netrc`) stop the upload until excluded, ignored or allowed by name **(my call)**.
- An untracked nested Git repository is skipped with a notice.
- Upload limit: 500 MB **(my call)**. Submodules and Git LFS are rejected with a clear message.
- The server rejects zip entries with absolute paths, `..`, or links that point outside the workspace, and limits the unpacked size to 2 GB.
- The folder must be a Git repository. A GitHub remote is not needed.

### Fingerprint

Every build records the Git tree ID of its source. The server recomputes it from the unpacked files and rejects a mismatch. If a later commit has the same tree ID, its files are identical to those tested.

`localmason check <commit> --project P -- <command>` succeeds only if a build with the same project, tree ID, command and project configuration version passed.

Neither kind of source includes a `.git` folder **(my call)**. If PanelGlide's tests turn out to need one, the trial will show it and this is revisited.

## Projects and build images

The server has a configuration file, edited by the owner on Unraid and never through the API. For each project it sets:

- the approved build image, pinned by image ID
- optional setup commands that run before the submitted command, such as `pip install`
- CPU, memory and time limits
- the GitHub repository, if any

A client names a project and supplies a command. It cannot supply an image, mounts, network settings, extra privileges or higher limits.

Build image Dockerfiles live in the `localmason` repository and are built on Unraid over SSH. The first is for PanelGlide: Python 3.13, Node 24, 7-Zip with RAR support, and Playwright's Chromium with its system packages, matching its GitHub checks.

The server knows nothing about languages: a new kind of project needs an image and a configuration entry, and no change to the server. The repository includes a Java image, example entries for Python, Node and Java, and a guide to adding others. An image that declares a `VOLUME` is refused, because its data would escape the disk limits. Projects whose tests start their own Docker containers are not supported, because builds cannot reach Docker.

## Running a build

States: `queued`, `preparing`, `running`, then one of `passed`, `failed`, `timed_out`, `cancelled` or `error`. `failed` means setup or the command returned a non-zero code, and the result says which. `error` means the build could not be run, for example because its source was unusable or Docker failed.

- **Total limit:** the server configuration sets the most CPU and memory that LocalMason may use, covering its own container and all running builds. The owner's setting is 14 threads and 32 GB.
- The server container is capped at 1 CPU and 2 GB, which leaves 13 CPUs and 30 GB for builds **(my call)**.
- The server reserves each build's full limits before starting it. A build that does not fit waits, and the client shows that reason. Builds start strictly in the order received, so a large build is not overtaken forever by small ones. At most two run at once.
- Docker enforces each container's limits, so the total holds even if a build tries to use more. A project whose limits exceed the build share is rejected when the configuration loads.
- Default limits per build: 6.5 CPUs, 15 GB RAM with no extra swap, so two fit together **(my call)**. A project may be given up to 13 CPUs and 30 GB, and then runs alone. Other defaults: 2048 processes, 1 GB shared memory for Chromium, and 30 minutes. Low CPU priority, so other containers come first.
- Each setup command and the submitted command runs in its own container, one after another, on the build's workspace. This shows exactly which step failed. Only the workspace and package cache carry over between steps **(my call)**.
- The build runs as a non-root user with all Linux capabilities dropped and privilege gain disabled.
- The only mounts are that build's workspace and a per-project cache for downloaded packages. No Docker socket, Unraid shares or server data.
- The command is passed as a list of arguments, not joined into a shell string. Someone who wants shell features runs `sh -c`. It may have at most 1,024 arguments and 128 KB (131,072 bytes) in all.
- Workspaces live on the cache disk, not in Docker's own storage, which is often small on Unraid. They are deleted when the build ends.
- The container's own filesystem is read-only, so builds cannot fill Docker's storage. Setup installs into the workspace, and `/tmp` is a 2 GB memory-backed folder that counts towards the build's memory limit.
- Workspace use is limited to 20 GB per build and the package cache to 20 GB per project **(my call)**. The server checks every few seconds and stops a build that goes over; it ends as `failed` with the reason "disk limit". A build can overshoot briefly between checks. Folders nested so deeply that their path is longer than 32 KB count as over the limit. A cache over its limit is cleared when no build is using it. Until then the project's next build waits at the head of the queue, with the reason shown.
- If the cache disk has less than 50 GB free, builds wait in the queue and the client shows that reason. They start once space is available, and can still be cancelled.
- After a start, builds wait until Docker has answered once, as containers of earlier builds may still be running. The client shows that reason too.
- Cancel and timeout stop the whole container: 10 seconds to exit, then a forced stop.

If the server restarts, queued builds stay queued. If their project's settings have changed, queued builds and builds still in setup end as `error` and must be submitted again. Build containers keep running, and the server finds them again by label and resumes their logs. A running build whose container is gone becomes `error`, never `passed`. So does a build whose container ended before the machine last started, because it was probably cut off.

## API

All paths are under `/api/v1`. Every request except `/health` needs `Authorization: Bearer <key>`.

| Request | Purpose |
|---|---|
| `POST /builds` | Submit a build. Returns its ID and queue position |
| `GET /builds` | List recent builds, filtered by project or state |
| `GET /builds/{id}` | State, times, queue position, source, exit code, last log lines |
| `GET /builds/{id}/logs?offset=N` | Log text from a byte offset |
| `POST /builds/{id}/cancel` | Cancel a queued or running build |
| `GET /builds/{id}/events` | WebSocket: state changes, queue position and live log output |
| `GET /passes` | Look up a pass by project, tree ID, command and configuration version |
| `GET /health` | Whether the server and Docker are working |

- A submission carries a unique request ID, so a retry after a lost connection does not queue a second build.
- A submission with a field that the server does not know is refused, because an older server would otherwise run something else than a newer client asked for. Clients ignore unknown fields in answers.
- WebSocket messages carry the log offset. After a dropped connection the client reconnects from the last offset, or falls back to polling every 2 seconds.
- A build can report a percentage by printing a line in the form `##progress 40 message`. Otherwise the client shows elapsed time and live output, never an invented percentage.

### Authentication

- Each client has its own named key, created, listed and revoked by a command run inside the server container. The key is shown once and stored as a hash.
- Any valid key can see and cancel all builds **(my call)**, since there is one owner.
- The client reads the key from `LOCALMASON_KEY` and the address from `LOCALMASON_URL`. Keys are never accepted in a URL.

## Client

```text
localmason run --project panelglide --files . -- python tools/test.py server --jobs 4
localmason run --project panelglide --github owner/panelglide@2b05c5a -- python tools/test.py server --jobs 4
localmason status 42 | localmason watch 42 | localmason logs 42 | localmason cancel 42 | localmason list | localmason check ...
```

The client is also installed as `lmason`, which does the same thing.

- `run` follows the build by default. `--detach` returns the build ID at once.
- Ctrl+C stops following and leaves the build running; the client prints how to resume or cancel **(my call)**.
- `--version` prints the version, also for `localmason-admin`.
- Output is plain lines when not in a terminal, so Claude sessions can read it. `--json` gives the final result as JSON.
- On failure it prints the exit code, duration, source, which step failed, the last 30 log lines and the command for the full log.

Exit codes: 0 only for `passed`. A failed build returns its own exit code. Reserved codes **(my call)**: 120 server error or unreachable, 121 timed out, 122 cancelled, 123 bad request or key, 124 not finished yet, which only `status` returns **(my call)**, 130 stopped with Ctrl+C **(my call)**, 143 stopped by SIGTERM **(my call)**. The final line always names the state, because a build's own code could match a reserved one.

## Deployment

- One container on Unraid, port 8090, restarted automatically, reachable on the home network only. It must not be exposed to the internet.
- Data in `/mnt/cache/appdata/localmason`: configuration, database, logs, workspaces and package caches. Workspaces and caches are excluded from backups.
- Logs and build records are kept for 30 days. A log is capped at 200 MB; a build that exceeds the cap continues and its log is marked as cut off.

## Use by Claude sessions

Version 1 includes a short instruction text telling Claude sessions when and how to use the client. The owner approves it before it goes into the global `CLAUDE.md`.

Until the owner changes the push rule, a LocalMason pass does not replace the test run on this PC before a push. LocalMason then takes over test runs during development only, and `localmason check` is for information.

## Accepted risks

- If the machine or its Docker service shuts down during a build, a command that answers the stop signal by exiting with 0 can be recorded as passed. The server lowers this risk but cannot rule it out. Run a build again if the machine restarted during it.
- Where the kernel cannot limit swap, as on Unraid, "no extra swap" holds only while the machine has no swap.
- The server holds the Docker socket, so a serious bug in it could give control of Unraid. The narrow API, approved images and fixed container settings limit this.
- Builds have internet access to download packages, and can reach other devices on the home network, including Unraid itself and any share that allows guest access. On Docker's default `bridge` network they can also reach other containers there directly, including ports that were never published. A Docker network of their own, which the Unraid guide recommends, prevents that. Blocking the rest needs firewall rules on Unraid and is left for later. Version 1 is for the owner's own projects, not untrusted code.
- Traffic, including the key, is unencrypted HTTP on the home network.
- Builds of the same project share a package cache.

## Testing and acceptance

Automated tests cover the queue, state changes, authentication, zip safety, fingerprints, restart recovery and client exit codes. Then, on Unraid:

1. PanelGlide's server and browser tests pass from both source kinds, with the same test count as a known good run.
2. A deliberately failing test is reported as failed with its details.
3. Uncommitted files are tested, then committed, and `localmason check` finds the pass. Changing one byte makes it fail.
4. Three submissions at once: two run, one waits. While two CPU-heavy and memory-heavy builds run, LocalMason and its builds together stay within 14 CPUs and 32 GB.
5. The server restarts during a build and the result is still correct.
6. A build has no mount or variable that exposes the Docker socket, the GitHub token, API keys or Unraid's folders.
7. The server's existing containers keep running throughout.
8. A small Java project builds and tests with Maven, with no change to the server. Its second build uses the packages cached by the first.

## Left to the builder

Code structure, libraries beyond those named, database layout, exact message formats, log storage details and the look of the client's progress display.

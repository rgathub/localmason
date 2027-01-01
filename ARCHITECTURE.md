# Architecture

LocalMason takes a command and the files to run it on, queues it, runs it in Docker containers with fixed limits,
and says whether it passed. This document covers how the parts fit together and why. [README.md](README.md)
covers use, and [CONTRIBUTING.md](CONTRIBUTING.md) the development workflow.

## Goals that shape the design

- **Never a wrong pass.** The reason for stopping a build is stored before anything is stopped. A build whose
  container is gone, or ended before the machine last started, ends as `error`.
- **The server decides what a build gets.** It holds Docker's socket, which is as powerful as root. A client names
  a project and gives a command. Images, mounts, privileges and limits come from the server's configuration.
- **The machine stays usable.** One total covers the server and all builds. A build that does not fit waits.
- **Results belong to files.** Each build records the Git tree ID of its files, so that a later commit of the
  same files can be matched to its pass.
- **Nothing about languages.** A new kind of project is an image and a few lines of configuration.
- **One container, no other services.** The queue and the results are in SQLite, and logs are files.

## Overview

```
  client                          server container                        Docker
  snapshot ──── zip ─────► HTTP API ─────► uploads ──► workspace ◄─── /work of each step
  or a commit              (http, app)     or github                    ▲
                                │                                       │
  output ◄── WebSocket ─────────┤                                       │
             or polling         ▼                                       │
                             engine ──────► runner ──── socket ───► one container
                             (queue)          │                     per step
                                │             └── output ──► logs
                                ▼
                              store (SQLite)
```

## The life of a build

1. The client makes a zip of the Git working folder (`client/snapshot.py`), or names a commit on GitHub.
2. The server checks the key, the rights and the limits (`server/http.py`), unpacks the files safely, and works
   out their tree ID itself (`source.py`, `server/uploads.py`), or fetches the commit (`server/github.py`).
3. The build waits in the queue. Builds start strictly in the order received, once their processors, memory and
   disk space are free.
4. Each setup command, then the command, runs in a container of its own on the same workspace. They run as user
   64000 without capabilities, with a read-only system. Only `/work` and `/cache` are mounted.
5. A second thread watches the build's time and disk use, and stops it when it goes over.
6. The result is stored, and the workspace is deleted. The log stays for 30 days.

If the server restarts, build containers keep running. It finds them again by their labels, and goes on.

## Modules

In `src/localmason`, shared by both sides:

- **`protocol.py`**: the messages of the API and shared constants.
- **`source.py`**: the files of a build: their tree ID, and reading and writing them safely.
- **`gittree.py`**: reads trees and files from what Git writes.

In `client/`:

- **`cli.py`**: the commands. **`output.py`**: what they print.
- **`snapshot.py`**: turns a working folder into a zip, without changing the repository.
- **`api.py`**: the connection: requests, trying again, and following a build.

In `server/`:

- **`app.py`**: the HTTP and WebSocket API, and the server program. **`http.py`**: the key, the rights, the limits
  and the form of errors, for every request. **`access.py`**: the table of who may do what.
- **`engine.py`**: the queue and the builds: scheduling, running, cancelling, recovery and cleaning up.
- **`runner.py`**: the only code that talks to Docker.
- **`database.py`**: the SQLite database, its tables and their upgrade. **`store.py`**: builds in it.
  **`accounts.py`**: users, keys and sign-ins in it. **`passwords.py`**: hashing passwords.
- **`logs.py`**: one file for each build.
- **`uploads.py`**, **`github.py`**: where files come from. **`workspace.py`**: the folders that builds use.
- **`config.py`**: the configuration. **`admin.py`**: `localmason-admin`, which manages keys.

The full design, with the reasons for each limit, is in
[docs/superpowers/specs](docs/superpowers/specs/2026-12-31-localmason-design.md).

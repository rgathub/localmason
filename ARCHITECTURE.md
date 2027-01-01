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
2. The server checks the key or sign-in, the rights and the limits (`server/http.py`), unpacks the files safely, and
   works out their tree ID itself (`source.py`, `server/uploads.py`), or fetches the commit (`server/github.py`).
3. The build waits in the queue. Builds start strictly in the order received, once their processors, memory and
   disk space are free. Only an admin can move one to the front, or pause the queue, which then starts nothing.
4. Each setup command, then the command, runs in a container of its own on the same workspace. They run as user
   64000 without capabilities, with a read-only system. Only `/work` and `/cache` are mounted. A container is removed
   once the next one runs, and the last one when the build ends.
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

- **`app.py`**: the HTTP and WebSocket API, and the server program. **`http.py`**: the key or sign-in, the rights,
  the limits and the form of errors, for every request. **`access.py`**: the table of who may do what.
- **`account_api.py`**: the routes `/session`, `/keys` and `/users`: signing in, and managing keys and accounts.
  **`signin.py`**: waiting after wrong passwords, and where a sign-in may come from.
- **`pages.py`**: the files of the web page, in `page/`, served without a key and with a strict content policy.
  They are plain HTML, CSS and JavaScript modules, without a framework or a build step. **`app.js`** chooses the view,
  **`api.js`** sends the requests and keeps the sign-in, and **`dom.js`** makes elements from text. Each view
  has a file.
- **`queue_api.py`**: the routes `/queue`, `/projects` and `/builds/{id}/first`: what the queue looks like, pausing it
  and moving a build to its front.
- **`engine.py`**: the queue and the builds: scheduling, running, cancelling, recovery and cleaning up.
- **`runner.py`**: the only code that talks to Docker.
- **`database.py`**: the SQLite database, its tables and their upgrade. **`store.py`**: builds in it.
  **`accounts.py`**: users, keys and sign-ins in it. **`passwords.py`**: hashing passwords.
- **`logs.py`**: one file for each build.
- **`uploads.py`**, **`github.py`**: where files come from. **`workspace.py`**: the folders that builds use.
- **`config.py`**: the configuration. **`admin.py`**: `localmason-admin`, which manages accounts and keys.

## The web page

The page is one more client of the HTTP API and has no rights of its own. It sends the token of a sign-in in the
`Authorization` header, as the client does with its key. There is no cookie, so another website cannot use the sign-in.
A browser cannot send that header with a WebSocket, so the page asks for news every 2 seconds, or every 10 if nothing
runs or waits, and not at all while its tab is hidden.

Commands, logs and names come from builds and users, so they are only ever inserted as text. The content policy is the
second line of defence: nothing inline runs, and nothing is loaded from elsewhere.

## Who may do what

An account is a **user** or an **admin**. There are two ways in. A **key** is for the client, and has the rights of a
user, also if it belongs to an admin. A **sign-in** with name and password has the full rights of the account.

- `http.py` turns each request into a `Caller` and checks it against the table in `access.py`. An address without
  an entry there is refused, so a new route cannot be reached by mistake.
- Every query for builds that a client asks for takes the `Caller` (`store.py`). A user sees their own builds, of
  the projects that they may use. Another user's build answers 404 with the same text as one that does not exist, for
  its log and events too.
- An upload or a fetch from GitHub takes a while, so the right to send a build is checked again in the transaction
  that queues it. The scheduler cancels queued builds whose owner is disabled or may not use their project any
  more. It looks in the database, so this also works for changes by `localmason-admin`, which is another process.
  An open WebSocket looks at its key or sign-in every few seconds.
- Nobody can sign in from the network of builds, nor from the server's gateway unless `sign_in_from_host` is set.
  After wrong passwords the next tries wait, and only two passwords are hashed at once, as each takes 32 MB.
- Of passwords only a salted scrypt hash is stored, and of keys and sign-ins only a hash. Changes of accounts and
  keys over the API are logged with who made them, and never with a secret. Changes by `localmason-admin` are not.
- The database is upgraded when it is opened, in one transaction. Keys and builds from before have no owner until
  the first admin is made, who gets them all.
- A server that starts without any account makes the admin `admin` with a password that everybody knows. A sign-in
  with it can only choose another password, and the log warns at each start until that is done.

The full design, with the reasons for each limit, is in
[docs/superpowers/specs](docs/superpowers/specs/2026-12-31-localmason-design.md).

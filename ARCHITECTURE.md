# Architecture

LocalMason takes a command and the files to run it on, queues it, runs it in Docker containers with fixed limits,
and says whether it passed. This document covers how the parts fit together and why. [README.md](README.md)
covers use, and [CONTRIBUTING.md](CONTRIBUTING.md) the development workflow.

## Goals that shape the design

- **Never a wrong pass.** The reason for stopping a build is stored before anything is stopped. A build whose
  container is gone, or ended before the machine last started, ends as `error`. A restart of the machine is told by the
  ID that Linux gives each run of it, which is stored with each step, and not by the clock.
- **Never a lost pass.** Once the command has passed, that is stored before anything else is done. No trouble with the
  build's files, cancel, limit or restart changes it.
- **The server decides what a build gets.** It holds Docker's socket, which is as powerful as root. A client names
  a project and gives a command. Images, mounts, privileges and limits come from the server's configuration.
- **A build reaches no private address** that the configuration does not name. It reaches the internet, which includes
  your own public addresses. If the block cannot be made sure, the build ends as `error`.
- **The machine stays usable.** One total covers the server and all builds. A build that does not fit waits.
- **Results belong to files.** Each build records the Git tree ID of its files, so that a later commit of the
  same files can be matched to its pass.
- **Nothing about languages.** A new kind of project is an image and a few lines of configuration.
- **One container, no other services.** The queue and the results are in SQLite, and logs are files. Only the
  [package cache](#the-package-cache), if it is switched on, is a second container, which the server looks after itself.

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
   once the next one runs, and the last one when the build ends. They share a network that is [closed
   off](#the-network-of-a-build) before the first of them starts.
5. A second thread watches the build's time and disk use, and stops it when it goes over.
6. If the command passed, that is stored at once. Then the [files to keep](#files-from-builds) are packed, if there are
   any.
7. The result is stored, and the workspace is deleted. The log stays for 30 days.

If the server restarts, build containers keep running. It finds them again by their labels, and goes on.

## Modules

In `src/localmason`, shared by both sides:

- **`protocol.py`**: the messages of the API and shared constants.
- **`source.py`**: the files of a build: their tree ID, and reading and writing them safely.
- **`gittree.py`**: reads trees and files from what Git writes.

In `client/`:

- **`cli.py`**: the commands. **`output.py`**: what they print.
- **`snapshot.py`**: turns a working folder into a zip, without changing the repository.
- **`files.py`**: puts the files of a build into place, without destroying anybody's work.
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
- **`artifact_api.py`**: the routes `/builds/{id}/artifacts` and `/downloads`: handing out the files of builds.
- **`storage.py`**: which package caches and images there are, and why an image has to stay. **`storage_api.py`**: the
  routes `/storage`, to show and clean them up.
- **`engine.py`**: the queue and the builds: scheduling, running, cancelling, recovery and cleaning up.
- **`runner.py`**: the only code that talks to Docker. **`netrules.py`**: the firewall rules of a build's network, and
  the program that sets them.
- **`packages.py`**: the package cache, a program of its own. **`package_store.py`**: what it keeps on the disk.
- **`database.py`**: the SQLite database, its tables and their upgrade. **`store.py`**: builds in it.
  **`accounts.py`**: users, keys and sign-ins in it. **`passwords.py`**: hashing passwords.
- **`logs.py`**: one file for each build.
- **`uploads.py`**, **`github.py`**: where files come from. **`workspace.py`**: the folders that builds use.
- **`artifacts.py`**: packing the files that a build keeps, and the folder where the zips are.
- **`config.py`**: the configuration. **`admin.py`**: `localmason-admin`, which manages accounts and keys, and cleans up.

## The network of a build

Unless `block_home_network` is false, two more containers of the server's own image belong to each build. So they do in
any case to a build that uses the [package cache](#the-package-cache):

1. The **helper**, `localmason-build-N-net`, is on the network from the configuration. It has no rights and only sleeps.
2. `localmason-build-N-rules` joins the helper's network, sets the rules with iptables, reads them back, and ends. Only
   this container has the capability `NET_ADMIN`.

Each step then joins the helper's network, without that capability. So it cannot change the rules, and the host's own
firewall stays as it is. The rules refuse every private or special IPv4 address but those in `allow`, all of IPv6, and
whatever comes in from outside. Names are looked up by Docker. Where it leaves that to the build, port 53 of exactly
those name servers is open.

- No step starts without the rules. If they cannot be set, the helper is removed and the build ends as `error`.
- Setting them takes some seconds, so it happens once for each helper. The server remembers in memory which helpers
  have them. After a restart of the server it sets them again before the next step, as the former one may have ended
  too early.
- A helper that was restarted has lost its rules. So the server never restarts one. It makes a new one if one has
  stopped, and sets the rules again if somebody else restarted it.
- Helpers have the label `localmason.role` and no step, so stopping a build leaves them alone. They go last when its
  containers are removed.

## The package cache

With `[packages] enabled = true`, one more container of the server's image passes on packages from PyPI, npm and
crates.io, and stores them. It runs as a user of its own, without rights, and its only mount is `data/packages`.

- **Two networks.** The cache is on the network of builds, which leads to the internet, and on `localmason-packages`,
  which the server makes and which leads nowhere. The helper of a build that uses the cache joins the second one
  before it starts. The rules open the three ports of the cache there, and keep the builds on it apart, also if
  `block_home_network` is false. With the block they refuse the machine's own address there, which is the gateway. If
  Docker does not tell it, no build uses the cache. Nobody can sign in from that network. Builds look up `localmason-package-cache`, an
  alias on that network alone. No container has it as its name, as Docker would then also give the address on the
  other network, which the rules refuse.
- **One thread of the engine** looks after the container: it starts it, and makes it anew if its image or settings
  have changed, which a label with a hash of them tells. Docker restarts it after a crash. Builds keep their network
  meanwhile. One that does not work for 5 minutes is made anew, but only while no build uses it. If the cache is
  switched off, it is removed once no build uses it, and its folder stays.
- **Each build decides once,** before its first step. It waits up to a minute, as part of its time, for a look at the
  cache that began after it asked and found it healthy. Otherwise it runs without the cache and says so in its log.
  The decision is stored, so it also holds after a restart of the server.
- **pip** is told of the cache by variables, which the project's `env` overrides, **npm** by `/work/home/.npmrc`, and
  **Cargo** by `/work/.cargo/config.toml`. A project's own settings come first.

## Cleaning up

- **A package cache** that an admin wants cleared is a row in the table `cleanups`, so that `localmason-admin`, which is
  another process, can ask for it as well, and a restart forgets nothing. Builds of that project wait and those of
  others may pass. Once no build uses the cache, a thread of the engine moves it away with one rename. The cache of all
  projects also needs its container to stop first. As long as a build uses it, new ones do not wait and run without it.
  If the folder can never be moved, as with a disk mounted there, the row is dropped and the log says why. Else the
  builds of that project would wait for ever.
- **The last use** of each project's cache is stored when a build ends. After `cache_keep_days` the same thread clears
  it. A cache of which no use is known counts as used when the server starts.
- **An image** can go only if it is LocalMason's own: by its label `localmason.image`, or by a name that is `localmason`
  or begins with `localmason-`. Whatever is built on an image for builds inherits the label, so one that also has
  another name is taken for somebody else's.
- **An image is kept** if it is the server's own, the newest other one of a server, one that a project names or one that
  any container uses, also a stopped one. All are kept if another LocalMason server is on the machine, as its projects
  are not known, or if the server cannot tell which image it runs. `runner.py` looks at all of this again right before it
  deletes one. It never uses force, so Docker refuses too.
- **`localmason-admin` reads the configuration file,** which may have changed since the server started. So each start
  stores the images that it has loaded, in the table `loaded`, and the command keeps those as well. A build can only have
  one of them. If none are stored, the command deletes nothing.
- No build starts while an image is being deleted. If Docker hangs, builds start again after a minute, as the image is
  none that a project names.

## Files from builds

With `artifacts_dir`, a request can name files and folders that the server keeps if the build passes.

1. The engine stores `passed` with the build as soon as the command ends with 0, in time and without a cause to stop.
   From then on nothing else can be its end, which the database also holds to. After a restart this comes first.
2. The containers go, and the build gives back its share and its place among the running builds.
3. A thread packs the files into a zip under a temporary name, and renames it. The build's worker waits for it for 10
   minutes at most. The folder may be a share that hangs, so no lock is held while anything there is touched.
4. The build ends as `passed`, with the zip's size and SHA-256, or with the reason why there is none.

- Builds write what they like, so each folder and file is opened from the one above it, by one name and without
  following a link. Links and special files are left out. A file that changes while it is read refuses all.
- The name of a zip is in the database before the zip is in the folder, and is taken out only once the zip is deleted.
  So the server deletes only what it knows, and nothing is forgotten after a crash. A build's record waits for its zip.
- A workspace is moved away with one rename before anything in it is deleted. So a server that starts again finds it
  whole or gone, and never packs a part. After a restart of the machine nothing is packed, as what the build wrote may
  not have reached the disk.
- Two builds are collected at a time, and the memory for names is limited. Each attempt is counted in the database before
  it begins, and there are two, in case it is what the server ends of. While a thread hangs on the folder, later builds
  do not wait for it.
- Before a zip is written, old ones are deleted until the most that it can take fits into `artifacts_total`.
- Downloads read the folder in four threads of their own. One that hangs keeps its place until its thread is back, so a
  fifth is refused, and no other route has to wait.
- A browser cannot send a key with a download. So the page asks for an address that holds a secret, works once and only
  for 60 seconds, and has the rights that its maker has at that moment. The log shows it without the secret.

The client (`client/files.py`) replaces a path in a working folder only if an earlier download put everything there and
it is unchanged, or if the person allows it and Git ignores the rest. It checks the length, the checksum and every name
in the zip first.

1. It unpacks into a new folder in `.git/localmason`, and writes down what it is about to do.
2. It renames each old path into that folder, looks whether it is still the same, and renames the new one into place.
3. Once all are in place it notes their checksums, and only then deletes the old ones.

If this is broken off, it goes by what is on the disk: it moves the new files away if they are unchanged, and puts the
old ones back. After a crash the next call does that, before anything else. If the
person has changed the new files meanwhile, the old ones stay where they are. That is said and written down, and no
later call touches them. A lock keeps out a second client in the same working folder.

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
- Builds cannot reach the server at a private address unless `block_home_network` is false or `allow` names it. In any
  case, nobody can sign in from the network of builds, nor from the server's gateway unless `sign_in_from_host` is
  set. After wrong passwords the next tries wait, and only two passwords are hashed at once, as each takes 32 MB.
- Of passwords only a salted scrypt hash is stored, and of keys and sign-ins only a hash. Changes of accounts and
  keys over the API are logged with who made them, and never with a secret. Changes by `localmason-admin` are not.
- The database is upgraded when it is opened, in one transaction. Keys and builds from before have no owner until
  the first admin is made, who gets them all.
- A server that starts without any account makes the admin `admin` with a password that everybody knows. A sign-in
  with it can only choose another password, and the log warns at each start until that is done.

The full design, with the reasons for each limit, is in
[docs/superpowers/specs](docs/superpowers/specs/2026-12-31-localmason-design.md).

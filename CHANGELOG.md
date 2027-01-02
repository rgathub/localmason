# Changelog

## [Unreleased]

Nothing has been released yet. If you built the server yourself before it had accounts, "Upgrade" in `docs/unraid.md`
says what is new for you.

- A server in one Docker container that queues builds and runs each step in a container of its own, with
  limits on processors, memory, time and disk use for each build and for all together.
- Builds from uploaded files, uncommitted changes included, or from a commit on GitHub.
- An HTTP API with named keys, and a WebSocket for progress and live output.
- Accounts for users and admins: each key belongs to one, and sends builds only to allowed projects and sees only
  its owner's builds. Keys from a server without accounts go on working, and the first admin gets them.
- A new server starts with the admin `admin` and the password `localmason`, which has to be changed at the first
  sign-in. Until then the server warns in its log.
- A web page at the server's address, also for a phone. Watch and cancel builds, read and save their logs, start
  builds from GitHub, ask whether something has passed, change your password, and make and revoke your keys.
- Admins can manage accounts and everybody's keys on the page. They can also pause the queue, also over a restart, and
  move a waiting build to its front. The API can do all that the page does.
- The database changes when this version first starts, and an older server cannot use it afterwards. Keep a copy from
  before, as "Upgrade" in `docs/unraid.md` says.
- Over the API one can ask whether a branch, tag or commit on GitHub has passed, also if its files were uploaded.
- With Docker Compose, your own changes now belong into `docker-compose.override.yml`, as an upgrade deletes the folder
  with `docker-compose.yml`. Move them there before you upgrade: see "Upgrade" in `docs/unraid.md`.
- The guide makes the network of builds so that builds cannot reach each other, and the server warns if they can.
- Builds reach the internet, but no longer each other or private addresses, such as those of your home network and
  this server, also with an existing configuration. They use only IPv4. Open single addresses with `allow =
  ["192.0.2.5:5432"]`, or switch the block off with `block_home_network = false`: see "What builds can reach" in
  `docs/unraid.md`.
- The server can keep files that a build made, if it passed: for 7 days, in a folder of your choice, which can be on a
  slow disk or a share. Set `artifacts_dir` and add its mount, as "Files from builds" in `docs/unraid.md` says. Trouble
  with the files never changes the result of a build. Without that setting nothing changes.
- `localmason run --get PATH` brings files that a passed build made back to the same place in your working folder, and
  `localmason get BUILD` does so later. Both replace only what an earlier build put there and what is unchanged since.
  `--replace` allows it for what Git ignores, and `--to FOLDER` puts the files elsewhere. The new exit code 125 means
  that the build passed, but its files were not fetched.
- On the page, a build shows the files that it kept, with a button to download them, or why there are none. The form for
  a new build takes the paths of files to keep.
- A build of which the server is packing the files shows as "collecting files".
- Builds of all projects can share what they download from PyPI, npm and crates.io, so that each package is downloaded
  once. Switch it on with `enabled = true` under `[packages]`, as "The package cache" in `docs/unraid.md` says. It takes
  disk space, 0.5 CPUs and 512 MB. If it does not work, builds run without it. By default nothing changes.
- Admins can see how much disk space the package caches take, clear them, and delete old images of LocalMason, under
  "Storage" on the page, with `localmason-admin storage` or over the API. A build that runs is never stopped for it, and
  images that are in use or the way back to the version before are kept. A project's package cache that no build has
  used for 60 days is now cleared by itself (`cache_keep_days`), counted from this upgrade on. See "Clean up" in
  `docs/unraid.md`.
- A build that has passed stays passed: cancelling it in the moments until it has ended has no effect any more.
- At most 200 builds wait in the queue, and 50 of one user (`max_queued`, `max_queued_each`). More are refused,
  and the client tries again for 10 minutes.
- A new key cannot be named `page`, as builds from the page are. Keys that have the name go on working.
- A command-line client, `localmason`, also installed as `lmason`: `run`, `status`, `watch`, `logs`, `cancel`,
  `list` and `check`, which tells whether exactly the files of a commit have passed.
- Images for Java, PanelGlide, Python 3.11 and Rust for Windows builds, and examples for Python, Node, Java and
  Rust projects.
- A logo, on the web page and in the README.

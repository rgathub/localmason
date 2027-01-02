# Before the first release: design

Six parts, built on one branch and merged as one pull request, as the owner asked on 2027-01-01. Choices that the owner
has not made are marked **(my call)**. The owner approved this design on 2027-01-01.

1. Files from builds (`--get`)
2. A logo
3. A package cache for all projects
4. Cleaning up caches and old images
5. Smaller things: the home network, fuzz tests, a limit for the queue, the name `page`
6. Three more projects: bookwright, aesthete and fehrust

The version stays 0.1.0, and nothing is released.

## Must not happen

- A build that failed shows as passed, or a pass is lost because its files could not be collected.
- One project changes the packages that another project gets.
- Something is deleted that is not LocalMason's own, or that a build or a configured project still uses.
- A build starts without its network rules although they are switched on.
- An existing configuration stops working after the upgrade.

## 1. Files from builds

As approved in [the earlier design](2026-12-31-build-files-and-web-page-design.md), part 2, with the "Files" buttons of
part 3. The owner's folder is one in an existing share, such as `/mnt/user/backup/localmason`, mounted as
`/artifacts`.

What the engine needs for it, as it would undo a stored pass today:

- After a restart it looks at the stored pass before anything else: a cancelled, missing or stopped container no longer
  changes it.
- While files are collected, the build keeps its workspace but counts as no CPU, memory or running build.
- A request without `artifacts` is stored as before, so a repeated one is still recognized after the upgrade.
- The address for one download holds its secret where the server's log does not show it.

## 2. Logo

The owner chose the arch with its keystone on 2027-01-01. It is one SVG, drawn for this project, that is readable at 16 pixels
and on light and dark backgrounds. It goes on the web page and its tab, at the top of the README, and into a 1280 x 640
picture for GitHub's social preview, which only the owner can upload, in the repository's settings.

## 3. Package cache

Today each project has a folder `/cache`, so each project downloads the same package once more. The folder stays, as it
also holds what tools build from packages. In front of it comes one shared store of downloads.

- **What it is:** a small proxy for PyPI, npm and crates.io, part of LocalMason's own image. The server starts it as a
  second container, `localmason-packages` (with the instance's name, if it has one), and starts it again or replaces it
  when needed. `[packages] enabled = true` switches it on. It is off by default **(my call)**, as it needs disk space.
- **Not Maven** for now **(my call)**: no project uses it, and Maven Central reliably gives only old checksums (SHA-1).
- **Why no build can spoil it:** builds can only ask it for packages. It asks only these three registries, checks where
  they redirect to, and passes on no keys. It stores a file only if it matches the registry's own checksum: SHA-256 for
  PyPI and crates.io, `integrity` for npm. Old npm packages with only SHA-1 are passed on and not stored. It has neither
  Docker's socket nor the server's data, only `data/packages`, and runs as a user of its own.
- **What is stored:** package files, which never change once published. Lists of versions are asked for again after 5
  minutes, and an old list is used only while the registry does not answer.
- **How builds use it:** pip through `PIP_INDEX_URL` and `PIP_TRUSTED_HOST`, npm through `.npmrc` in the build's home
  folder, Cargo through `/work/.cargo/config.toml`. The project's own settings win. Lock files of npm and Cargo stay as
  they are.
- **Not uv by default:** `uv sync --locked` fails when another index is set (tried on this repository). Such projects
  keep their own `/cache`, as today. One that uses only `uv pip` can switch it on in its `env`.
- **If it is down:** each build decides once, before its first step, whether to use it. It waits at most a minute, then
  runs without it **(my call)**. If it fails later, the build's package commands fail with a message that names it.
- **Limit:** `limit = "50g"` in the data folder, on the cache drive. What was not used for longest goes first.
- **Its share:** 0.5 CPU and 512 MB, which count towards the totals. On the owner's server, where two builds of 9.5
  fill the total of 20 exactly, PanelGlide goes to 9.25, so that two still run at once **(my call)**.

Other ways: one shared `/cache` folder is simpler, but any build could change what the others install. Ready-made
proxies such as devpi and Verdaccio need one service for each language.

## 4. Cleaning up

An admin gets a page **Storage**, and the same as `localmason-admin storage` on the server. It shows:

- **Package caches:** each project's size and last use, and the shared store, each with a button to clear it. A build
  that is running goes on and is never stopped for this: the cache is cleared after it, and new builds of that project
  wait until then while others may pass. The cache of a project that is no longer configured can be deleted.
- **Images:** LocalMason's own images with size and age, and why one is kept. Its own are those with LocalMason's label,
  which all its Dockerfiles get, or a name that is `localmason` or begins with `localmason-`. The label also finds old
  images that lost their name when a new one was built.
- **Kept:** the image that the server runs, the newest other server image as the way back, every image that a configured
  project names, and every image that any container uses. An image that the configuration before the last upgrade may
  need is marked as such.
- **With a second LocalMason server on the same machine**, no image can be deleted, as neither knows the other's
  projects. The page says so.
- **Never:** other images, volumes, build caches of Docker, or a general prune. The page says so.

Nothing is deleted without a click, except one thing: a project's cache that no build has used for `cache_keep_days`,
60 by default **(my call)**. The last use is stored from the upgrade on, so nothing goes in the first 60 days. Images are
deleted without force, one name at a time, so Docker itself refuses one in use.

Unraid's Docker page calls every image without a container an orphan, so the images of projects still show there
between builds. The Storage page explains that.

## 5. Smaller things

### Home network

What runs in a build can reach the internet, but no private address: not the router, not the server's own ports, no
other device. It works with Docker alone, on any Linux machine, and leaves the host's firewall as it is.

1. For each build the server starts a helper, `localmason-build-N-net`, from the image that it runs itself. It does
   nothing but hold the build's network.
2. A second, short-lived container sets the rules in that network, and ends. Only it has the rights for that. The server
   reads the rules back before the first step starts.
3. Every step joins that network without these rights, so a build cannot change the rules.

- **Blocked:** all private, link-local and other special IPv4 ranges, all IPv6, and every connection from outside into
  the build. All IPv6, as devices at home can have public IPv6 addresses, which no range tells apart.
- **Allowed:** name lookups. Docker makes them for the build from outside its network. Only where it does not, port 53 of
  exactly those servers is open. Also the package cache, and addresses in `allow = ["192.0.2.5:5432"]`.
- **On by default**, `block_home_network = true`, also with an existing configuration **(my call)**. A build that needs
  something at home gets it through `allow`. If the rules cannot be set, the build ends as `error`.
- Helper and package cache share one more network, made by the server, as containers on the recommended one cannot reach
  each other. Builds stay apart on it, also when the home network is not blocked. Signing in from it is refused.
- It costs two small containers per build, not per step. The helper goes with the build. After a restart of the server
  or the machine it is found by its label, and made again if it is gone and a step has yet to start.
- Looking up names still works, so a build can learn that a name exists at home, but cannot connect to it.

Tried by hand on the owner's server on 2027-01-01: local address, Docker's gateway, router and another build
refused, internet, name lookup and package cache fine, with a read-only system and only the right `NET_ADMIN`.

### Fuzz tests

ClusterFuzzLite as in aesthete and bookwright has only Python 3.11, and LocalMason needs 3.13. So the same kind of fuzzer,
Atheris, runs directly in this project's environment (tried on 3.13), on pull requests for a few minutes and each week
for longer. Targets are what reads foreign bytes: zips of
sent files, Git's trees, the messages of the API, the package proxy's lists, and the client's reading of a zip with build
files.

### Queue and names

- `max_queued = 200` builds may wait. One user can have at most 50 of them. The next one is refused with a
  message. The client tries again for 10 minutes, as it does today when the server is busy, and then returns its code for
  trouble with the server.
- A new key cannot be named `page`. A build from the page has no key, so an old key with that name is
  also shown correctly.

## 6. Three more projects

Each gets an entry in `docs/projects.md` and, after the merge, in the owner's configuration.

| Project | Image | What runs on LocalMason | What stays elsewhere |
| --- | --- | --- | --- |
| bookwright | Python 3.11, new in `images/python` | lint, tests, building the packages | the same tests on Windows |
| aesthete | the `dev` stage of its own Dockerfile | format, clippy, tests | building and smoke-testing its Docker image, as builds get no Docker |
| fehrust | Rust with the Windows target, new in `images/rust-windows` | format, clippy, building the program and its tests for Windows (x64) | running its tests, ARM64, the installer |

Tried on the owner's server on 2027-01-01: fehrust's format check, clippy, release build and the compiling of its tests
all succeed on Linux, in about a minute together. This uses Rust's `windows-gnu` target, while fehrust is released with
`windows-msvc`, so it finds most mistakes but is not the released program.

So for fehrust a pass on LocalMason is not the full suite, and the owner's rule "test before every push" still needs its
tests on the PC. The list of projects in the owner's global instructions is changed once each has passed there.

Nothing is changed in the three repositories.

## Order of work

Home network, package cache (which needs its exception), files, cleanup with its page, queue and names, fuzz tests,
images and entries, logo. Each is reviewed on its own, then the whole. The full tests and a trial in `-dev` containers
run before the one pull request is opened.

## Trial, before the pull request

On the owner's server, with a copy of the data, in `-dev` containers:

- PanelGlide's web app is built, fetched with `--get`, and opened on the PC.
- All four projects build, twice, with the package cache on. The second time nothing is downloaded that is in the store.
- From inside a build, the router, the server and another device are refused, and the internet works.
- An old image and a cache are deleted on the Storage page, and everything that must stay is still there.
- The server is restarted in the middle of a build, with the network rules on.

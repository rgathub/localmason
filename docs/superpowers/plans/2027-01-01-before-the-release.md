# Before the first release: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Files from builds, a shared package cache, a blocked home network, cleaning up, a queue limit, fuzz tests, images
for three more projects and a logo, in one pull request.

**Architecture:** A helper container holds each build's network, and a second, short-lived one sets its firewall rules. The
package cache is a small proxy in LocalMason's own image that runs as a container of its own. A build that passed is stored
as such before its files are packed. All Docker calls stay in `server/runner.py`, all decisions about builds in
`server/engine.py`.

**Tech stack:** Python 3.13, FastAPI, uvicorn, httpx, pydantic, Docker SDK, SQLite, plain JavaScript modules, pytest,
Playwright, Atheris.

**Spec:** `docs/superpowers/specs/2027-01-01-before-the-release-design.md` ("the design"). Files from builds:
`docs/superpowers/specs/2026-12-31-build-files-and-web-page-design.md`, part 2 ("the files design").

## Global constraints

- Version stays 0.1.0. No tags, no releases, no pushes by implementers.
- This repository is public: no real addresses, keys, tokens, email addresses or configuration in files or commits.
- Every container's name begins with `localmason`. Names of one server's containers end in `-INSTANCE` if it has one.
- Only `server/runner.py` talks to Docker. It touches only what carries this server's labels, except for reading.
- `protocol.py`, `source.py`, `gittree.py` and `client/` import nothing from the `server` extra.
- `server/app.py` is async on one thread: whatever can block goes through `Threads`.
- When in doubt a build ends as `error`, never as `passed`. Why a build is stopped is stored before it is stopped.
- Nothing in `workspace.py`, and nothing that reads what a build wrote, follows a link.
- The page has no framework, no build step, nothing inline and no `innerHTML`. Every new file of it is in `pages.py` and `access.py`.
- An existing configuration and database work unchanged after the upgrade. Database entries are only appended.
- Tests must not depend on timing: wait for a condition, and set no tight upper limit. Browser tests follow the helpers in `tests/browser/conftest.py`.
- Each task updates the guides it changes and adds lines to `CHANGELOG.md` for what users notice. `tests/test_docs.py` passes.
- Only the controller runs anything on the Unraid server. Implementers write the Docker tests but cannot run them here.
- Commits end with `Co-Authored-By: Claude Opus 5.6 <noreply@anthropic.com>` and use the repository's configured identity.

## Review focus

1. The server ends between making the helper and setting its rules: the next step must not run without rules (task 2).
2. A build's command passes, and then the share hangs or the build is cancelled: it is `passed` (task 5).
3. `localmason get` when the folder on the PC holds a file that the user changed: nothing is replaced (task 6).
4. The package cache is down or slow in the middle of `pip install`: the message names it, and the next build runs without it (task 4).
5. Someone clears a cache while a build of that project runs: that build goes on (task 7).

---

### Task 1: The rules of a build's network

**Files:** Create `src/localmason/server/netrules.py`, `tests/test_netrules.py`. Modify `config.py`, `Dockerfile`,
`examples/localmason.toml`, `tests/test_config.py`, `tests/test_packaging.py`.

**Interfaces, produces:**
- `Config.block_home_network: bool = True`, `Config.allow: tuple[tuple[str, int], ...] = ()` (IPv4 address, port),
  `Config.server_image: str | None = None`. In the file they are top-level: `block_home_network`, `allow = ["192.0.2.5:5432"]`,
  `server_image` (an image ID as in projects).
- `netrules.Plan(block: bool, packages: tuple[str, ...], ports: tuple[int, ...], allow: tuple[tuple[str, int], ...])`, frozen,
  with `to_json() -> str` and `from_json(text) -> Plan`. `packages` are the IPv4 subnets of the package network.
- `netrules.resolvers(resolv_conf: str) -> list[str]`, `netrules.rules4(plan, resolvers) -> str`, `netrules.rules6() -> str`
  (inputs of `iptables-restore`), `netrules.main(argv) -> int`, run as `python -m localmason.server.netrules JSON`.

**Decisions:**
- IPv4, table `filter` only, never `nat`: Docker's own name lookup lives there. Policy of INPUT and FORWARD is DROP. INPUT allows
  `lo` and ESTABLISHED,RELATED. OUTPUT: `lo`, ESTABLISHED,RELATED; then, if `block`: udp and tcp 53 to each resolver, tcp `ports` to
  each subnet in `packages`, tcp to each of `allow`, and REJECT for `BLOCKED`. Without `block` OUTPUT has nothing more.
- `BLOCKED`: 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.0.0.0/24, 192.168.0.0/16,
  198.18.0.0/15, 224.0.0.0/4, 240.0.0.0/4.
- IPv6: policy DROP for all three chains with only `lo` allowed, also without `block`. If `/proc/net/if_inet6` is missing or
  empty the kernel has no IPv6 and this is skipped.
- `resolvers`: each `nameserver` that is IPv4 and not loopback. If Docker's own (127.0.0.11) is there: also the addresses in the
  comment `# ExtServers: [...]` that are not written as `host(...)`, as Docker asks those from the host's network. Seen on
  Docker 29: `# ExtServers: [host(192.0.2.1)]`.
- `main` applies with `iptables-restore` and `ip6tables-restore`, reads back with `iptables -S` and `ip6tables -S`, and returns 0 only
  if policies and the number of rules in each chain are as intended. Any failure prints one line and returns 1.
- `Dockerfile`: `apk add` gets `iptables`; `LABEL localmason.image=server`. Both files in `images/` get `LABEL localmason.image=build`.
  The Debian comment at the top of `Dockerfile` names `iptables` too.

- [ ] **Step 1: failing tests** in `tests/test_netrules.py`: `test_host_resolvers_are_not_allowed` (the ExtServers line above gives
  `[]`), `test_resolvers_asked_from_the_container_are_allowed` (`# ExtServers: [192.0.2.1 host(192.0.2.2)]` gives
  `["192.0.2.1"]`), `test_a_plain_resolv_conf` (`nameserver 192.0.2.1` and an IPv6 one give `["192.0.2.1"]`),
  `test_what_is_allowed_comes_before_what_is_blocked` (index of every ACCEPT in OUTPUT < index of the first REJECT),
  `test_every_private_range_is_blocked` (for 10.1.2.3, 172.20.0.1, 192.168.1.1, 169.254.1.1, 100.64.0.1, 127.0.0.2 some BLOCKED network
  contains it), `test_without_the_block_builds_are_still_apart` (INPUT DROP, no REJECT), `test_nat_is_never_touched` (`*nat` in neither),
  `test_a_plan_survives_json`, `test_main_fails_if_the_rules_read_back_differ` (with `subprocess.run` replaced). In
  `test_config.py`: defaults as above for a file without them, `allow = ["example.com:1"]`, `["192.0.2.5"]` and `["192.0.2.5:0"]` refused.
- [ ] **Step 2:** `uv run pytest tests/test_netrules.py tests/test_config.py -q` fails on the missing module.
- [ ] **Step 3: implement.** Validate `allow` with `ipaddress.IPv4Address`, ports 1 to 65535.
- [ ] **Step 4:** the same command passes, and `uv run ruff check . && uv run ruff format --check .`.
- [ ] **Step 5: commit** "Work out the firewall rules of a build's network".

### Task 2: Builds cannot reach the home network

**Files:** Modify `runner.py`, `engine.py` (only the warning about open networks), `tests/fakes.py`, `tests/test_runner.py`,
`tests/docker/test_runner_docker.py`, `tools/check_image.sh`, `.github/workflows/ci.yml`, `ARCHITECTURE.md`, `README.md` (risks),
`docs/unraid.md` (steps 4, 5, "Who can sign in", "Notes"), `docs/projects.md` ("What a build gets"), `CONTRIBUTING.md`.

**Interfaces:**
- Consumes: `netrules.Plan`, the `Config` fields of task 1.
- Produces, in `runner.py`: `ROLE_LABEL = "localmason.role"` with values `"network"`, `"rules"`, later `"packages"`;
  `DockerRunner.own_image() -> str`; `DockerRunner._network_of(build_id) -> str` (the ID of a helper whose rules are set).

**Decisions:**
- With `block_home_network` (or, from task 4, packages) `start()` first calls `_network_of`, and the step's `network_mode` is
  `container:ID`. Otherwise all stays as today.
- Helper: `localmason-build-N-net[-INSTANCE]`, labels instance, build and role `network`, no step label. Image `own_image()`, entrypoint
  `["sleep"]`, command `["infinity"]`, user 64000:64000, all capabilities dropped, no-new-privileges, read-only, `init`, 0.05 CPU,
  32 MB without swap, 16 processes, `cpu_shares`, no health check, no restart policy, network `config.network`.
- Rules: `localmason-build-N-rules[-INSTANCE]`, role `rules`, `network_mode=container:HELPER`, command
  `python -m localmason.server.netrules JSON`, root with only `NET_ADMIN`, read-only, tmpfs `/tmp` and `/run` of 1 MB, 128 MB, 0.5 CPU,
  60 seconds at most. It is removed afterwards. A code other than 0 raises `RunnerError` with its last output line.
- `_network_of` keeps in memory which helper IDs have their rules. A running helper that is not in there, as after a restart of
  this server, gets them again: setting them twice changes nothing. One that is not running is removed and made anew. So a
  helper without rules is never used.
- `own_image()`: `config.server_image`, or the image ID of the container whose ID begins with this machine's hostname. If neither
  works: `RunnerError("cannot tell which image this server runs: set server_image in the configuration")`. Cached.
- `_containers(build, step)` still lists only steps, by the step label. `labelled()` and `remove()` also take those with a role. `remove()`
  removes steps first, then helpers. `stop()` and `remove_before()` leave helpers alone.
- `network()` reports `open_between_builds=False` when helpers are used, as their INPUT policy refuses other builds.
- `FakeRunner` needs no helpers.
- Docker tests get `server_image` from `LOCALMASON_TEST_SERVER_IMAGE`. CI builds it first with `docker build -t localmason:test .`.

- [ ] **Step 1: failing tests** in `test_runner.py`, in the style of those there: `test_steps_join_the_helpers_network`,
  `test_the_helper_has_no_rights`, `test_only_the_rules_container_may_change_the_network` (`cap_add == ["NET_ADMIN"]` on it alone),
  `test_rules_are_set_once_for_each_helper`, `test_rules_are_set_again_after_a_restart_of_the_server` (a new `DockerRunner`),
  `test_a_stopped_helper_is_replaced`, `test_no_step_starts_if_the_rules_fail` (no step container created, helper removed),
  `test_stop_leaves_the_helper`, `test_remove_takes_the_helper_last`, `test_a_helper_alone_is_labelled`,
  `test_without_the_block_steps_are_on_the_network_itself`.
- [ ] **Step 2:** they fail. **Step 3: implement. Step 4:** `uv run pytest tests/test_runner.py tests/test_engine.py -q` passes.
- [ ] **Step 5: Docker tests** `test_a_build_reaches_the_internet_and_nothing_at_home` (a second container on another network and the
  gateway are refused, `pypi.org:443` is reached), `test_builds_cannot_reach_each_other`, `test_a_build_cannot_change_its_rules`
  (`ip6tables`/`iptables` from a step fails, using the server image as the project's), `test_an_allowed_address_is_reached`.
  `check_image.sh` lets its real build try the gateway, and fails if that connects.
- [ ] **Step 6: guides**, then commit "Keep builds out of the home network".

### Task 3: The package proxy

**Files:** Create `src/localmason/server/packages.py` (the program and its three sites), `src/localmason/server/package_store.py`
(files and lists on disk), `tests/test_packages.py`, `tests/test_package_store.py`. Modify `pyproject.toml` only if something is missing:
httpx is there already.

**Interfaces, produces:**
- `packages.PORTS = {"pypi": 8101, "npm": 8102, "crates": 8103}`, `packages.HOST = "localmason-packages"`.
- `packages.create_sites(store: PackageStore, client: httpx.AsyncClient) -> dict[str, ASGIApp]`, `packages.main() -> int`, run as
  `python -m localmason.server.packages`; reads `LOCALMASON_PACKAGES_LIMIT` (bytes); folder `/packages`.
- `PackageStore(folder: Path, limit: int)`: `find(algorithm, digest) -> Path | None` (also marks it as used),
  `receive(algorithm, digest) -> Incoming` with `write(data)`, `finish() -> bool` (stores only if the digest fits) and `discard()`;
  `list(registry, name) -> StoredList | None` (`body, kind, etag, fetched_at`), `keep_list(...)`, `trim()`.

**Decisions:**
- Files are stored by their digest: `files/sha256/ab/abcd…`, `files/sha512/…`. So nobody can put another file in the place of one,
  whatever address they ask for.
- While a file arrives from the registry it is passed on and hashed at the same time, as pip gives up after 15 seconds without
  data. If the digest does not fit, nothing is stored and the connection breaks before its end. pip, npm and Cargo also check it.
- PyPI, `GET /simple/{project}/`: upstream `https://pypi.org/simple/{project}/` as `application/vnd.pypi.simple.v1+json`, answered as that
  or as HTML, by `Accept`. File addresses become `/files/{sha256}/{path on files.pythonhosted.org}`. Only files of that host with a
  sha256 are rewritten, others are left out. `….metadata` beside a file is passed on and not stored.
- npm, `GET /{name}` (also `@scope%2fname` and `@scope/name`): upstream `https://registry.npmjs.org`, full or short by `Accept`, each stored
  apart, unchanged. `GET /{name}/-/{file}.tgz`: the digest is the `integrity` (sha512) of the version whose `dist.tarball` has
  this path. Without one it is passed on and not stored. `POST /-/npm/v1/security/advisories/bulk` and `…/audits/quick` are passed on,
  10 MB at most, so that `npm audit` works.
- crates.io: `GET /index/config.json` gives `{"dl": "http://localmason-package-cache:8103/crates"}`; `GET /index/{path}` is the sparse index from
  `https://index.crates.io`; `GET /crates/{name}/{version}/download` has its digest from the index (`cksum`) and comes from
  `https://static.crates.io/crates/{name}/{name}-{version}.crate`.
- Lists are fresh for 300 seconds, then asked for with `If-None-Match`. If the registry does not answer or says 5xx, an old list is used
  and that is logged. 404 is passed on and not stored. A list is 100 MB at most.
- Redirects are followed by hand, up to 3, only to `https` on: pypi.org, files.pythonhosted.org, registry.npmjs.org, index.crates.io,
  static.crates.io. No header of a build is passed on but `Accept` and the body of the two POST requests.
- Errors are short text that begins with `LocalMason's package cache:`.
- `trim()` runs at the start, every 10 minutes and after 1 GB received: the files used longest ago go until 90 % of the limit are left.

- [ ] **Step 1: failing tests** with `httpx.MockTransport` as the registries: for each registry `test_…_is_downloaded_once` (second request
  makes no upstream call for the file), `test_a_wrong_checksum_is_never_stored`, `test_a_made_up_digest_stores_nothing` (asking for
  `/files/{digest of A}/{path of B}`), `test_an_old_list_is_used_while_the_registry_is_down`, `test_a_redirect_elsewhere_is_refused`,
  `test_the_keys_of_a_build_are_not_passed_on` (`Authorization`), `test_old_npm_packages_are_passed_on_but_not_stored`,
  `test_scoped_npm_names`, `test_html_for_an_old_pip`, `test_paths_cannot_leave_the_registry` (`..`, `%2e%2e`, `//`), `test_the_least_used_goes_first`,
  `test_a_broken_download_leaves_nothing`.
- [ ] **Step 2:** they fail. **Step 3: implement. Step 4:** `uv run pytest tests/test_packages.py tests/test_package_store.py -q` passes.
- [ ] **Step 5: commit** "Add a proxy that keeps packages".

### Task 4: Builds use the package cache

**Files:** Modify `config.py`, `runner.py`, `engine.py`, `workspace.py`, `database.py`, `store.py`, `tests/fakes.py`, their tests, the
Docker tests, `examples/localmason.toml`, `docs/projects.md`, `docs/unraid.md`, `ARCHITECTURE.md`.

**Interfaces:**
- Consumes: `packages.PORTS`, `packages.HOST`, `Plan.packages`, `Plan.ports`, `_network_of`.
- Produces: `Config.packages_limit: int | None` (None is off; from `[packages] enabled = false, limit = "50g"`);
  `Runner.start(build_id, step, project, command, *, packages: bool = False)`; `Runner.ensure_packages() -> bool` (whether it runs and is
  healthy); `Runner.stop_packages() -> None`; `Folders.packages`; `Folders.use_packages(build_id) -> None`; column `builds.packages`
  (0, 1 or NULL for undecided) in `InternalRow.packages`.

**Decisions:**
- Container `localmason-packages[-INSTANCE]`, role `packages`, label `localmason.settings` with a hash of image and options: if that differs
  it is made anew. User 64001:64001, no capabilities, read-only, tmpfs `/tmp` 64 MB, 0.5 CPU, 512 MB, mount `data/packages` at `/packages`,
  health check every 5 seconds on port 8101 `/health`, restart `unless-stopped`.
- Network `localmason-packages[-INSTANCE]`, internal, made by the server, with the instance's label. The proxy is on `config.network` and on
  this one, there with the alias `localmason-packages`. Helpers are connected to it only for builds with `packages`. A helper is then
  used even with `block_home_network = false`. `network()` adds its subnets, so that nobody signs in from there.
- The engine's sweeper calls `ensure_packages` at the start and every 30 seconds if it is on. If it is off, a leftover proxy and its
  network are removed; the folder stays until cleared.
- Before its first step each build decides once: it waits up to 60 seconds for `ensure_packages()`, as part of its time, then stores 0 or 1.
  With 0 it writes `LocalMason: the package cache is not available, so this build runs without it` to the log.
- `use_packages` writes `home/.npmrc` (`registry=http://localmason-package-cache:8102/`) and `.cargo/config.toml` in the workspace:
  `[source.crates-io] replace-with = "localmason"`, `[source.localmason] registry = "sparse+http://localmason-package-cache:8103/index/"`. Both
  belong to the build's user.
- Steps with `packages` get `PIP_INDEX_URL=http://localmason-package-cache:8101/simple/` and `PIP_TRUSTED_HOST=localmason-package-cache`, which the
  project's `env` overrides. Nothing is set for uv. The guide says how a project that uses only `uv pip` sets `UV_DEFAULT_INDEX`, and
  why `uv sync --locked` must not.
- `build_cpus` and `build_memory` are smaller by 0.5 and 512 MB if it is on. The guide says so, with the example of two builds that no
  longer fit at once.

- [ ] **Step 1: failing tests:** `test_the_cache_takes_its_share`, `test_a_build_uses_the_cache_if_it_runs`, `test_a_build_runs_without_it_after_a_minute`
  (with a short `Timing.packages`), `test_the_decision_outlives_a_restart`, `test_the_projects_own_index_wins`, `test_a_proxy_with_old_settings_is_replaced`,
  `test_the_proxy_gets_neither_socket_nor_data` (exactly one mount), `test_nobody_signs_in_from_the_package_network`,
  `test_a_build_from_before_the_upgrade_runs_without_it`.
- [ ] **Step 2:** they fail. **Step 3: implement. Step 4:** `uv run pytest tests/test_runner.py tests/test_engine.py tests/test_config.py tests/test_database.py tests/test_workspace.py -q`.
- [ ] **Step 5: Docker test** `test_pip_gets_a_package_through_the_cache_twice`: the second time the proxy's log shows no request to the registry for the file.
- [ ] **Step 6: guides**, commit "Let builds share downloaded packages".

### Task 5: The server keeps files of a build

**Files:** Create `src/localmason/server/artifacts.py`, `tests/test_artifacts.py`. Modify `protocol.py`, `config.py`, `database.py`,
`store.py`, `engine.py`, `workspace.py` (shared helpers for opening without links), `docker-compose.yml`, `examples/localmason.toml`, `docs/unraid.md`.

**Interfaces, produces:**
- `protocol.BuildRequest.artifacts: list[str] | None = None`; `protocol.check_artifact_path(text) -> str` (shared with the client);
  `protocol.Artifacts(size, files, skipped, sha256, expires_at)`; `BuildView.artifacts: Artifacts | None = None`,
  `BuildView.artifacts_reason: str | None = None`, `BuildView.artifacts_requested: list[str] = []`.
- `Config.artifacts_dir: Path | None`, `artifact_limit = 1g`, `artifacts_total = 20g`, `artifacts_keep_days = 7`.
- `artifacts.collect(source: Path, paths, out: Path, limit: int, stop: Callable[[], bool]) -> Collected(size, files, skipped, sha256)`; raises
  `CollectError` with a message for the client. `MAX_FILES = 50_000`.
- `Engine.artifact(build_id, caller) -> Path` raises `KeyError` (none) or `Gone`.

**Decisions:** all of "On the server" and "Limits" of the files design, and the four points in part 1 of the design. In addition:
- A path: relative, `/` as separator, no empty part, `.` or `..`, no backslash, colon or NUL, no `.git` as its first part, not the root,
  1,024 bytes, 20 paths, none inside another.
- Database entry: columns `passed INTEGER NOT NULL DEFAULT 0`, `artifact_name`, `artifact_size`, `artifact_files`, `artifact_skipped`, `artifact_sha256`,
  `artifact_expires_at`, `artifacts_reason`. What was asked for is in `request`, where `artifacts` is left out if it is None.
- After code 0 in time and without a cause, `_run` stores `passed = 1` and `exit_code = 0` under the lock and sets `run.passed`. From then on `_stop`,
  `_judge_time` and recovery leave the result alone. Containers go, `cpus` and `memory` become 0, and the build does not count for
  `max_running`. The scheduler is woken.
- Recovery of a row with `passed = 1` skips the containers and collects again. A missing workspace gives `passed` with a reason.
- Collecting runs in a thread of its own, 600 seconds at most (`Timing.collect`). Given up, the thread may end later: it then
  deletes its own temporary file and changes nothing else.
- Zip: deflate, entries sorted, times fixed to 1980-01-01, mode only 644 or 755. Names that Windows cannot have are refused by the
  client, not here.
- At the start: `artifacts_dir` must exist, be a mount point (`os.path.ismount`) and be writable, or the server does not start and says which.
- Owner and mode as in the files design. If `chown` or `chmod` is not possible on the share, that is logged once and goes on.

- [ ] **Step 1: failing tests** in `test_artifacts.py`: folder and file, a missing path refuses all, limit before packing, 50,001 files, links and
  sockets are skipped and counted, a folder swapped for a link while it is read (Linux), the same input gives the same digest, `stop` ends it.
  In `test_engine.py`: `test_a_pass_is_stored_before_its_files_are_collected`, `test_nothing_changes_a_stored_pass` (parametrized: cancel,
  timeout, disk limit, restart, containers gone, reboot), `test_collecting_gives_back_the_share`, `test_a_share_that_hangs_still_ends_as_passed`,
  `test_a_failed_build_has_no_files`, `test_the_oldest_of_who_has_most_goes_first`, `test_only_known_zips_are_deleted`, `test_a_zip_goes_before_its_record`,
  `test_a_repeated_request_from_before_the_upgrade_is_recognized`, `test_files_are_refused_without_a_folder`.
- [ ] **Step 2:** they fail. **Step 3: implement. Step 4:** `uv run pytest tests/test_artifacts.py tests/test_engine.py tests/test_store.py tests/test_database.py tests/test_protocol.py -q`.
- [ ] **Step 5: guides** (the folder, its mount, who can read it), commit "Keep files that a build made".

### Task 6: Getting the files

**Files:** Create `src/localmason/server/artifact_api.py`, `src/localmason/client/files.py`, `tests/test_artifact_api.py`, `tests/test_files.py`. Modify
`access.py`, `http.py`, `app.py`, `client/cli.py`, `client/api.py`, `client/output.py`, `README.md`, `docs/claude-instructions.md`, `docs/projects.md`.

**Interfaces:**
- Consumes: `Engine.artifact`, the models of task 5.
- Produces: `GET /api/v1/builds/{build_id}/artifacts` (KNOWN), `POST /api/v1/builds/{build_id}/artifacts/link` (KNOWN) →
  `{"path": "/api/v1/downloads/SECRET"}`, `GET /api/v1/downloads/{secret}` (ANYONE; once, within 60 seconds, 404 otherwise).
  Client: `run --get PATH… [--to DIR] [--replace]`, `get BUILD [--to DIR] [--replace]`, exit code `NOT_FETCHED = 125`.
  `files.Place`: `check(paths)`, `put(zip_path, paths)`; `files.note_build(repo, url, build_id)`, `files.was_sent_from(repo, url, build_id) -> bool`.

**Decisions:** all of "Use", "What the client may replace", "Exit codes" and "API" of the files design. In addition:
- The client keeps its notes in `<git dir>/localmason/`: `builds.json` (the last 500, with the server's address) and `files.json` (path →
  sha256 of each file put there). Written to a temporary file and renamed.
- Every name in the zip is checked: below a requested path, no `..`, no absolute path, no drive, no name that Windows reserves or that ends in a
  dot or space, no two that differ only in case on Windows, no link, and at most the announced size when unpacked.
- Replacing: unpack in `<git dir>/localmason/get-RANDOM/`, rename the old path there, rename the new one into place, and on failure rename the
  old one back. Then delete.
- In the server's log the address of a download is `/api/v1/downloads/…`, without its secret.
- At most four downloads at once, then 503 with `Retry-After`. The answer has `Content-Length`, `Content-Disposition: attachment;
  filename="localmason-PROJECT-ID.zip"`, `X-Content-Type-Options: nosniff` and `Cache-Control: no-store`.

- [ ] **Step 1: failing tests**, server: another user's build is 404, never kept is 404, deleted is 410, a link works once and not after 60
  seconds, its secret is not in the log, a fifth download is 503. Client: `test_run_puts_the_files_in_place`, `test_get_in_another_repository_is_refused`,
  `test_a_changed_file_is_never_replaced`, `test_replace_overrides_only_ignored_files`, `test_a_tracked_file_is_never_replaced`, `test_to_must_be_new_or_empty`,
  `test_a_broken_download_is_tried_three_times`, `test_a_wrong_checksum_replaces_nothing`, `test_harmful_names_are_refused` (parametrized),
  `test_a_file_in_use_leaves_the_old_ones` (Windows), `test_code_125_when_the_files_are_missing`, `test_a_failed_build_keeps_its_code`,
  `test_an_older_server_is_named_in_the_message`, `test_detach_fetches_nothing`, `test_github_needs_to`.
- [ ] **Step 2:** they fail. **Step 3: implement. Step 4:** `uv run pytest tests/test_artifact_api.py tests/test_files.py tests/test_cli.py tests/test_app.py tests/test_access.py -q`.
- [ ] **Step 5: guides**, commit "Get files back from a build".

### Task 7: Cleaning up, on the server

**Files:** Create `src/localmason/server/storage.py` (what there is, and what may go), `src/localmason/server/storage_api.py`, `tests/test_storage.py`,
`tests/test_storage_api.py`. Modify `runner.py`, `engine.py`, `database.py`, `store.py`, `config.py`, `admin.py`, `access.py`, `app.py`, `docs/unraid.md`.

**Interfaces, produces:**
- `Runner.images() -> ImageList(images: tuple[Image, ...], other_server: bool)`, `Image(id, names, size, created_at, kind: "server" | "build" | None, used: bool)`;
  `Runner.delete_image(image_id) -> None`.
- `GET /api/v1/storage` (ADMIN) → `{caches: [{project, size, last_used, configured, clearing}], packages: {size, limit, clearing} | null,
  images: [{id, names, size, created_at, kept: str | null}], other_server: bool}`; `DELETE /api/v1/storage/caches/{project}`,
  `DELETE /api/v1/storage/packages`, `DELETE /api/v1/storage/images/{image_id}` (ADMIN), 409 with the reason if it is kept.
- `localmason-admin storage`, `storage clear-cache PROJECT`, `storage clear-packages`, `storage delete-image ID`.
- `Config.cache_keep_days: int = 60` in `[limits]`.

**Decisions:**
- Own images: label `localmason.image`, or a name whose repository is `localmason` or begins with `localmason-`. Checked again in `delete_image`.
- Kept, with these reasons in this order: `another LocalMason server runs here`, `the server runs it`, `the way back to the version before`
  (the newest other `server` image), `project NAME uses it`, `a container uses it`. Everything else can go. For build images the page
  warns that an older configuration may name it.
- Another server: a container without role label, whose image has `localmason.image=server` or whose command is `python -m localmason.server.app`,
  and which is not this one.
- `delete_image` removes the names one by one and then the ID, never with force. While an image goes, no build starts (the engine's
  lock is not held: a flag makes the scheduler wait).
- Clearing a cache is a row in the new table `cleanups (target TEXT PRIMARY KEY, asked_at TEXT)`, so that `localmason-admin` can ask for it as well.
  The cache thread does it: a hold of its own kind, with the reason `waiting until the project's package cache is cleared, as an
  admin asked`, which stops no build and lets builds of other projects pass. Once no build of the project runs, the folder goes as today.
- The store of packages: `stop_packages()`, rename `data/packages` to the trash, `ensure_packages()`.
- Table `cache_uses (project TEXT PRIMARY KEY, last_used TEXT)`, set when a build ends. The upgrade sets it to now for every cache folder
  found at the first start. After `cache_keep_days` the sweep clears a cache in the same way.
- Sizes are measured by the cache thread and remembered, not for each request: `size` is null until then.

- [ ] **Step 1: failing tests:** one for each reason an image is kept, `test_a_foreign_image_is_never_listed`, `test_an_image_with_two_names_goes`,
  `test_a_running_build_outlives_the_clearing_of_its_cache`, `test_other_projects_pass_a_cache_that_is_cleared`, `test_a_cleanup_outlives_a_restart`,
  `test_a_cache_goes_after_sixty_days_and_not_before`, `test_an_upgrade_counts_from_now`, `test_no_build_starts_while_its_image_goes`, and for
  the routes: a user and a key are refused, and each change is logged with its admin.
- [ ] **Step 2:** they fail. **Step 3: implement. Step 4:** `uv run pytest tests/test_storage.py tests/test_storage_api.py tests/test_engine.py tests/test_runner.py tests/test_admin.py tests/test_access.py -q`.
- [ ] **Step 5: guides** (replacing the advice on removing images by hand), commit "Let admins clean up caches and images".

### Task 8: Files and storage on the page

**Files:** Create `page/storage.js`, `tests/browser/test_storage.py`, `tests/browser/test_files.py`. Modify `page/app.js`, `page/build.js`, `page/builds.js`,
`page/newbuild.js`, `page/style.css`, `pages.py`, `access.py`, `tests/serve.py`, `docs/unraid.md` ("The page").

**Decisions:**
- A build's page shows "Files": size, number, until when, the left-out links if any, and a button "Download". It asks for a link and then
  goes to that address. Without files it shows `artifacts_reason`. While collecting: "collecting files". The list of builds marks those with files.
- The form for a new build gets "Files to keep", one path per line.
- "Storage" is in the menu for admins only. Caches with "Clear", images with "Delete" or why they are kept, and the package store. Each asks
  first, as deleting an account does, naming what goes. The text says that Unraid shows images of projects as orphans and that they must stay,
  and that nothing else of Docker is touched.

- [ ] **Step 1: failing browser tests:** download gives the zip's bytes, a second click works too, a build without files shows its reason, a user
  sees no Storage and gets no data, clearing and deleting ask first, a kept image has no button, a refusal is shown as text, both at phone width.
- [ ] **Step 2:** they fail. **Step 3: implement. Step 4:** `LOCALMASON_TEST_BROWSER=msedge uv run pytest -m browser tests/browser -q` and `uv run pytest tests/test_pages.py tests/test_access.py -q`.
- [ ] **Step 5: commit** "Show files and storage on the page".

### Task 9: Queue limit, the name `page`, and fuzz tests

**Files:** Create `fuzz/` with `common.py`, `fuzz_zip.py`, `fuzz_gittree.py`, `fuzz_protocol.py`, `fuzz_packages.py`, `fuzz_files.py`, `.github/workflows/fuzz.yml`,
`tests/test_fuzz_targets.py`. Modify `config.py`, `store.py`, `engine.py`, `app.py`, `accounts.py`, `page/build.js`, `pyproject.toml`, `uv.lock`, `CONTRIBUTING.md`.

**Decisions:**
- `[limits] max_queued = 200`, `max_queued_each = 50`. Checked in the transaction that adds the build, after looking for the earlier same
  request. `QueueFull` becomes 503 with `Retry-After: 30` and the message `the queue is full: 200 builds are waiting` or `you have 50 builds waiting
  already, which is the most for one user`. The client already tries again and ends with its code for trouble.
- `BuildView.from_page: bool = False`: `client = 'page'` and no `key_id`. The page and client use it. Creating or giving a key named `page`, in any case, is
  refused: `a key cannot be named "page", as builds from the page are`. Keys that have it go on working.
- Group `fuzz = ["atheris>=3.1; sys_platform == 'linux'"]`. Each target has `def one_input(data: bytes) -> None`, which allows only the errors that
  the code documents, and runs Atheris only under `if __name__ == "__main__"`. `test_fuzz_targets.py` runs each with a few fixed and 200 seeded random inputs on every system.
- Targets: `read_zip` and `unpack` into a temporary folder, with the check that nothing is written outside; `gittree`; `BuildRequest` and
  `check_artifact_path`; the parsing of the three registries' lists; the client's check of a zip of files.
- Workflow: pull requests that change `src/`, `fuzz/` or `uv.lock` run 120 seconds per target in a matrix, Mondays 20 minutes. A finding is uploaded as an artifact.
  Actions pinned by commit as in `ci.yml`, `permissions: contents: read`.

- [ ] **Step 1: failing tests** for both limits, a repeated request while the queue is full, `from_page` with an old key of that name, and the refusal. **Step 2:** they fail.
- [ ] **Step 3: implement. Step 4:** `uv run pytest tests/test_store.py tests/test_engine.py tests/test_app.py tests/test_accounts.py tests/test_fuzz_targets.py -q`.
- [ ] **Step 5: commit** "Limit the queue, reserve the name page, and add fuzz tests".

### Task 10: Images for three projects, and the logo

**Files:** Create `images/python/Dockerfile`, `images/rust-windows/Dockerfile`, `docs/logo.svg`, `docs/social-preview.png`, `tools/social_preview.py`. Modify
`page/icon.svg`, `README.md`, `docs/projects.md`, `.github/workflows/ci.yml` (matrix), `.github/dependabot.yml` if it lists the images, `tests/test_docs.py`, `tests/test_packaging.py`.

**Decisions:**
- `images/python`: `python:3.11-slim-trixie`, nothing else but the label. Entry bookwright: a venv, `pip install .`, `ruff==0.17.8`, `build`; command
  `sh -c "ruff check . && python -m unittest discover -s tests -v && python -m build"`.
- aesthete: the image is `docker build --target dev -t localmason-aesthete -f docker/Dockerfile .` in its repository. Entry with
  `env = { CARGO_HOME = "/cache/cargo", CARGO_TARGET_DIR = "/work/target" }`; command `cargo fmt --check && cargo clippy --all-targets --locked -- -D warnings &&
  cargo test --locked`. Its licence checks and smoke test stay on GitHub, as builds get no Docker.
- `images/rust-windows`: `rust:1-slim-trixie`, `gcc-mingw-w64-x86-64`, rustfmt, clippy, target `x86_64-pc-windows-gnu`. Entry fehrust with the same `env`; command:
  format, clippy, release build and `cargo test --no-run`, the last three with `--locked --target x86_64-pc-windows-gnu`. The guide says that this
  does not run the tests.
- `RUSTUP_HOME` stays in the image and is readable for user 64000. `CARGO_HOME` in `/cache` needs `PATH` to keep the image's `/usr/local/cargo/bin`.
- Logo B, the same file as `page/icon.svg` and `docs/logo.svg`, a test compares them:

```svg
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
  <path fill="#c2562a" d="M6 58V36A26 26 0 0 1 21.5 12.2L27.7 26.5A11 11 0 0 0 20 36V58Z"/>
  <path fill="#c2562a" d="M58 58V36A26 26 0 0 0 42.5 12.2L36.3 26.5A11 11 0 0 1 44 36V58Z"/>
  <path fill="#eda06f" d="M24 6H40L34.6 24.5H29.4Z"/>
</svg>
```

- README: the logo above the title, 96 pixels, centred, with empty alternative text, and a table of what is new: files, package cache, cleaning
  up. The sentence "It does not give you files that a build made" goes.
- `social_preview.py` renders 1280 x 640 with Playwright: the logo, "LocalMason" and "Your own build server". CONTRIBUTING says how to upload it.

- [ ] **Step 1: failing tests:** the two logos are the same, each folder in `images/` is in CI's matrix and has the label, and the examples load. **Step 2:** they fail.
- [ ] **Step 3: implement. Step 4:** `uv run pytest tests/test_docs.py tests/test_packaging.py tests/test_pages.py -q`.
- [ ] **Step 5: commit** "Add images for more projects, and the logo".

### After the tasks (controller)

- [ ] Docker tests and image check on Unraid after tasks 2, 4, 5 and 7, in `-dev` containers.
- [ ] Review of the whole branch, one round of fixes.
- [ ] The trial of the design's last section, with `localmason-dev` on port 8091 and a copy of the data, with all four projects.
- [ ] The full suite on the final commit, then push, one pull request, Auto-fix.

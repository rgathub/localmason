# LocalMason Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a self-hosted server that queues commands and runs them in limited Docker containers on Unraid, plus a command-line client that submits builds and follows them.

**Architecture:** One Python package holds the server and the client. The server is a FastAPI app with a SQLite queue and one scheduler. It starts sibling containers through the Docker socket. Each build has one workspace, and each step (every setup command, then the submitted command) runs in its own container on that workspace, so the failing step is always known. Logs are files, and both polling and WebSocket read them by byte offset.

**Tech Stack:** Python 3.13, FastAPI, uvicorn, pydantic, `docker` SDK, SQLite (standard library), httpx, websockets, pytest, ruff, uv.

**Spec:** `docs/superpowers/specs/2026-12-31-localmason-design.md`

## Global Constraints

- The repository will be public. No real addresses, keys, tokens, personal email or real configuration in any file or commit. Examples use `owner/name` and `http://server:8090`.
- Commit locally on branch `feat/first-version`. Do not create a GitHub repository, push or publish.
- Commits use the repo's configured no-reply email. Do not override it.
- Total for LocalMason and its builds: 14 CPUs and 32 GB. Server container: 1 CPU and 2 GB. Builds share 13 CPUs and 30 GB. At most two run at once, strictly in the order received.
- Default per build: 6.5 CPUs, 15 GB with no extra swap, 2048 processes, 1 GB shared memory, 30 minutes, workspace 20 GB. Package cache: 20 GB per project.
- Upload limit 500 MB; unpacked limit 2 GB; log cap 200 MB; builds wait below 50 GB free disk; records and logs kept 30 days.
- States: `queued`, `preparing`, `running`, `passed`, `failed`, `timed_out`, `cancelled`, `error`.
- Client exit codes: 0 only for `passed`; the build's own code for `failed`; 120 server error or unreachable; 121 timed out; 122 cancelled; 123 bad request or key. A `failed` build with no usable exit code returns 1.
- Builds never receive the Docker socket, server data, configuration, API keys or the GitHub token.
- Build user is `64000:64000`, because Unraid gives real users IDs from 1000.
- **Development on Unraid:** every container and image created there while building LocalMason ends in `-dev`: server `localmason-dev`, builds `localmason-build-<id>-<step>-dev`, test containers `localmason-test-<purpose>-dev`, images `localmason-dev` and `localmason-panelglide-dev`. Data is in `/mnt/cache/appdata/localmason-dev` and the port is 8091. The names without a suffix, and port 8090, are kept for the owner's real deployment.
- On Unraid, never stop, change or remove a container, image or folder that does not belong to LocalMason's `-dev` set. No `docker system prune` or similar. All heavy test containers together stay within 14 CPUs and 32 GB.
- Unit tests must pass on Windows and Linux without Docker. Tests that need Docker are marked `docker` and run on Unraid.

## Review Focus

1. **Windows line endings:** files with CRLF in the working folder must give the same tree ID as the later commit. Test in Task 5.
2. **Odd build output** (invalid UTF-8, a multi-byte character split between chunks, no final newline): the log stays readable and offsets stay valid. Test in Task 7.
3. **Unraid or Docker restarts during a build:** the build ends as `error` with "interrupted", not as a test failure. Test in Task 7.
4. **Lost connection while submitting:** a retry does not run the build twice, and a partial upload never queues. Test in Task 8.
5. **A build runs out of memory:** the client says "out of memory", not just exit code 137. Test in Task 7.

## File Structure

| File | Responsibility |
|---|---|
| `src/localmason/protocol.py` | Models and constants shared by client and server |
| `src/localmason/server/config.py` | Load and validate the TOML configuration |
| `src/localmason/server/store.py` | SQLite: builds and API keys |
| `src/localmason/source.py` | Source entries, Git tree ID, safe zip reading and writing |
| `src/localmason/server/github.py` | Resolve and fetch GitHub commits |
| `src/localmason/server/runner.py` | The only file that talks to Docker |
| `src/localmason/server/logs.py` | Append and read build logs |
| `src/localmason/server/engine.py` | Scheduling, running, cancelling, recovery, cleanup |
| `src/localmason/server/app.py` | HTTP, WebSocket and authentication |
| `src/localmason/server/admin.py` | `localmason-admin` key commands |
| `src/localmason/client/snapshot.py` | Turn a Git working folder into a zip |
| `src/localmason/client/api.py` | HTTP and WebSocket client |
| `src/localmason/client/cli.py` | `localmason` command and output |
| `Dockerfile`, `images/panelglide/Dockerfile` | Server image, first build image |
| `examples/localmason.toml`, `README.md`, `docs/unraid.md`, `docs/claude-instructions.md` | Example configuration and instructions |

---

### Task 1: Package, shared models and configuration

**Files:** Create `pyproject.toml`, `.gitignore`, `src/localmason/__init__.py`, `src/localmason/protocol.py`, `src/localmason/server/__init__.py`, `src/localmason/server/config.py`, `examples/localmason.toml`. Test: `tests/test_config.py`.

**Interfaces, produced:**

```python
# protocol.py (pydantic models)
class State(StrEnum): QUEUED, PREPARING, RUNNING, PASSED, FAILED, TIMED_OUT, CANCELLED, ERROR
FINAL: frozenset[State]
class GitHubSource(BaseModel): kind: Literal["github"]; repo: str; ref: str
class FilesSource(BaseModel): kind: Literal["files"]; tree: str; head: str | None; dirty: bool
class BuildRequest(BaseModel): request_id: UUID; project: str; command: list[str]; source: GitHubSource | FilesSource
class BuildView(BaseModel):
    id: int; project: str; command: list[str]; state: State
    source_kind: str; repo: str | None; commit: str | None; tree: str | None; dirty: bool
    config_version: str; client: str
    position: int | None; waiting_reason: str | None
    created_at: datetime; started_at: datetime | None; finished_at: datetime | None
    exit_code: int | None; reason: str | None; step: str | None
    progress: int | None; progress_message: str | None; log_size: int; log_cut: bool
class BuildDetail(BuildView): tail: list[str]          # last 30 lines
class LogChunk(BaseModel): offset: int; next_offset: int; text: str; complete: bool

# server/config.py
@dataclass(frozen=True) class Project: name, image, github: str | None, setup: tuple[tuple[str, ...], ...], env: dict[str, str], cpus: float, memory: int, timeout: int; version: str
@dataclass(frozen=True) class Config: instance: str, data_dir: Path, host_data_dir: str, network: str, build_cpus: float, build_memory: int, server_cpus: float, server_memory: int, max_running: int, min_free_disk: int, projects: dict[str, Project]
def load_config(path: Path) -> Config            # raises ConfigError
def check_own_limits(config: Config, cgroup: Path = Path("/sys/fs/cgroup")) -> None   # raises ConfigError
```

- [ ] **Step 1: Create the branch and package.** `git switch -c feat/first-version`. `pyproject.toml`: name `localmason`, `requires-python = ">=3.13"`, base dependencies `httpx`, `websockets`, `pydantic`; extra `server` with `fastapi`, `uvicorn`, `python-multipart`, `docker`; dev group with `pytest`, `ruff`; scripts `localmason = localmason.client.cli:main` and `localmason-admin = localmason.server.admin:main`; pytest marker `docker`, excluded by default. `.gitignore` covers `.venv`, caches, `.env`, `/localmason.toml` and `/data`.
- [ ] **Step 2: Write failing tests** using the example file as the valid input:

```python
def test_example_loads():
    c = load_config(EXAMPLE)
    assert (c.build_cpus, c.build_memory, c.max_running) == (13, 30 * GIB, 2)
    assert (c.projects["example"].cpus, c.projects["example"].memory, c.projects["example"].timeout) == (6.5, 15 * GIB, 1800)

@pytest.mark.parametrize("change, message", [
    ({"cpus": 13.5}, "more CPU than builds may use"),
    ({"memory": "31g"}, "more memory than builds may use"),
    ({"image": "python:3.13"}, "must be an image ID"),       # only sha256:<64 hex>
    ({"setup": ["pip install x"]}, "list of lists"),
])
def test_bad_project_rejected(change, message): ...
def test_instance_name(): ...                                # "" by default, "dev" accepted, "Dev x" rejected (lowercase letters, digits, hyphens)
def test_unknown_setting_rejected(): ...                     # a misspelt limit must not be ignored
def test_version_changes_with_image_setup_env_and_limits(): ...
def test_own_limits():      # cpu.max "100000 100000", memory.max 2 GiB pass; "max" or higher values raise ConfigError
```

- [ ] **Step 3:** Run `uv run pytest tests/test_config.py`. Expected: import errors.
- [ ] **Step 4: Implement.** Build share = total minus server share. `Project.version` is the SHA-256 of the project's settings as sorted JSON. The example sets every limit in Global Constraints under `[limits]`, with `total_cpus = 14`, `total_memory = "32g"`, `server_cpus = 1`, `server_memory = "2g"`.
- [ ] **Step 5:** Run `uv run pytest` and `uv run ruff check .`. Expected: pass.
- [ ] **Step 6:** Commit with the design and this plan: `add package, configuration and design`.

### Task 2: Build and key storage

**Files:** Create `src/localmason/server/store.py`, `src/localmason/server/admin.py`. Test: `tests/test_store.py`, `tests/test_admin.py`.

**Consumes:** `State`, `BuildRequest`, `BuildView`, `Project.version`.

**Produces:**

```python
class Store:
    def __init__(self, path: Path)
    def add(self, request: BuildRequest, *, client: str, config_version: str, commit: str | None, tree: str | None) -> tuple[BuildView, bool]   # False when request_id existed
    def get(self, build_id: int) -> BuildView | None
    def list(self, project: str | None = None, state: State | None = None, limit: int = 20) -> list[BuildView]   # newest first
    def queued(self) -> list[BuildView]          # oldest first
    def active(self) -> list[BuildView]          # preparing or running
    def update(self, build_id: int, **fields) -> BuildView
    def finish(self, build_id: int, state: State, *, exit_code: int | None = None, reason: str | None = None) -> bool   # False if already final
    def find_pass(self, project: str, tree: str, command: list[str], config_version: str) -> BuildView | None
    def delete_older_than(self, when: datetime) -> list[int]      # final builds only
    def create_key(self, name: str) -> str       # returned once, "lm_" + secrets.token_urlsafe(32)
    def key_name(self, key: str) -> str | None
    def list_keys(self) -> list[tuple[str, datetime]]
    def revoke_key(self, name: str) -> bool
```

- [ ] **Step 1: Write failing tests:** the same `request_id` returns the same build and `False`; positions are 1, 2, 3 for three queued builds; `finish` on a final build returns `False` and changes nothing; `find_pass` ignores failed builds and any difference in project, tree, command or version; data survives reopening; the raw key is absent from the database file's bytes; a revoked key returns `None`; a duplicate key name is refused.
- [ ] **Step 2:** Run them. Expected: fail.
- [ ] **Step 3: Implement.** SQLite in WAL mode, one connection behind a lock. Keys are stored as SHA-256. The store also keeps `step_index`, `step_log_offset` and `cancel_requested` for the engine, readable through `internal(build_id) -> InternalRow`. Admin commands: `key create NAME`, `key list`, `key revoke NAME`.
- [ ] **Step 4:** Run all tests and ruff. Expected: pass. Commit: `add build and key storage`.

### Task 3: Source entries, tree ID and safe zip

**Files:** Create `src/localmason/source.py`. Test: `tests/test_source.py`.

**Produces:**

```python
@dataclass(frozen=True) class Entry: path: str; mode: Literal["100644", "100755", "120000"]; data: bytes
class SourceError(ValueError)
def tree_id(entries: Iterable[Entry]) -> str
def write_zip(entries: Iterable[Entry], out: Path) -> None
def read_zip(path: Path, max_unpacked: int = 2 * 1024**3) -> Iterator[Entry]    # raises SourceError
def unpack(entries: Iterable[Entry], target: Path) -> str                       # writes files, returns tree_id
```

- [ ] **Step 1: Write failing tests:**
  - `tree_id` equals `git write-tree` for a fixture with nested folders, an executable, a symbolic link, a non-ASCII name, and both `a.txt` and `a/b`.
  - `read_zip` rejects `../x`, `/x`, `C:/x`, `a\\..\\x`, any `.git` path part in any letter case, duplicate names, a link target of `/etc/passwd` or `../../x`, and an entry whose parent is a link.
  - A zip whose headers understate its size stops at `max_unpacked` while reading.
  - Zip round trip keeps modes and bytes.
  - A Git LFS pointer raises `SourceError` naming the file.
- [ ] **Step 2:** Run them. Expected: fail.
- [ ] **Step 3: Implement.** Compute Git's SHA-1 blob and tree hashes directly, sorting folders as if their names end in `/`. Modes travel in the zip's Unix attributes. Process one file at a time so memory stays under the server's 2 GB. `unpack` validates all paths and links before writing anything.
- [ ] **Step 4:** Run all tests and ruff. Expected: pass. Commit: `add source handling and fingerprints`.

### Task 4: GitHub source

**Files:** Create `src/localmason/server/github.py`. Test: `tests/test_github.py`.

**Consumes:** `Entry`, `SourceError`.

**Produces:**

```python
class GitHub:
    def __init__(self, token: str | None, api: str = "https://api.github.com", web: str = "https://github.com")
    def resolve(self, repo: str, ref: str) -> str                      # full commit ID; raises SourceError
    def entries(self, repo: str, commit: str, scratch: Path) -> Iterator[Entry]
```

- [ ] **Step 1: Write failing tests** with a fake HTTP transport and a local bare repository: branch, tag and short ID resolve to 40 characters; not found gives a message containing `push it first, or use --files`; entries match `git ls-tree` with raw bytes even when `.gitattributes` has `export-ignore` and `eol=crlf`; a submodule raises `SourceError`; the token is in no exception text and in no process argument list.
- [ ] **Step 2:** Run them. Expected: fail.
- [ ] **Step 3: Implement.** Resolve with `GET /repos/{repo}/commits/{ref}`. Fetch with `git fetch --depth 1` into a bare scratch repository, passing the token through `GIT_CONFIG_*` environment variables. Read with `git ls-tree -rz` and `git cat-file --batch`, never with a checkout.
- [ ] **Step 4:** Run all tests and ruff. Expected: pass. Commit: `add GitHub source`.

### Task 5: Client snapshot of a working folder

**Files:** Create `src/localmason/client/__init__.py`, `src/localmason/client/snapshot.py`. Test: `tests/test_snapshot.py`.

**Consumes:** `Entry`, `write_zip`, `SourceError`.

**Produces:**

```python
@dataclass(frozen=True) class Snapshot: zip_path: Path; tree: str; head: str | None; dirty: bool; files: int; size: int; untracked: list[str]; skipped: list[str]
def take_snapshot(folder: Path, out: Path, *, tracked_only: bool = False, exclude: Sequence[str] = (), allow_secret: Sequence[str] = ()) -> Snapshot
```

- [ ] **Step 1: Write failing tests** with real temporary repositories:
  - Snapshot of edited, deleted, new and ignored files; then `git add -A && git commit`; `HEAD^{tree}` equals `snapshot.tree`.
  - The same with CRLF files and `core.autocrlf=true`, and with `* text=auto` (Review Focus 1).
  - `git status --porcelain`, the index bytes and the object count are the same before and after.
  - `tracked_only` and `exclude=["*.csv"]` leave out untracked files, but a changed tracked `.csv` is still included.
  - An untracked `.env`, `server.pem` or `id_ed25519` raises `SourceError` naming it; `allow_secret`, `exclude` and `.gitignore` each clear it; `.env.example` is accepted.
  - A nested repository is in `skipped`; a submodule, unresolved merge, LFS pointer or folder outside Git raises `SourceError`.
  - It works in a linked worktree, in a repository with no commits, and from a subfolder (it always takes the whole repository).
- [ ] **Step 2:** Run them. Expected: fail.
- [ ] **Step 3: Implement.** Copy the index to a temporary file and set `GIT_INDEX_FILE`. Send new objects to a temporary `GIT_OBJECT_DIRECTORY`, with the real one as an alternate. Run `git add -u`, then add the chosen untracked files with `--pathspec-from-file` and literal paths. Then `write-tree`, `ls-tree` and `cat-file --batch`. `dirty` means the tree differs from `HEAD^{tree}`. Secret names: `.env`, `.env.*` except `example`, `sample` and `template`; `*.pem`, `*.key`, `*.pfx`, `*.p12`, `*.kdbx`; `id_rsa*`, `id_ed25519*`; `credentials.json`.
- [ ] **Step 4:** Run all tests and ruff. Expected: pass. Commit: `add working folder snapshots`.

### Task 6: Docker runner

**Files:** Create `src/localmason/server/runner.py`, `tests/fakes.py`. Test: `tests/test_runner.py`, `tests/docker/test_runner_docker.py`.

**Consumes:** `Config`, `Project`.

**Produces:**

```python
@dataclass(frozen=True) class StepResult: exit_code: int; oom: bool
class Runner(Protocol):
    def start(self, build_id: int, step: int, project: Project, command: Sequence[str]) -> None
    def find(self, build_id: int, step: int) -> Literal["running", "exited"] | None
    def output(self, build_id: int, step: int) -> Iterator[bytes]      # from the beginning, until exit
    def wait(self, build_id: int, step: int) -> StepResult
    def stop(self, build_id: int) -> None                              # 10 seconds, then forced
    def remove(self, build_id: int) -> None
    def labelled(self) -> set[int]
    def healthy(self) -> bool
class DockerRunner(Runner): def __init__(self, config: Config)
def container_options(config: Config, project: Project, build_id: int, step: int, command: Sequence[str]) -> dict
# tests/fakes.py: class FakeRunner(Runner), with scripted output, exit codes and blocking steps
```

- [ ] **Step 1: Write failing tests** for `container_options`:

```python
assert o["nano_cpus"] == 6_500_000_000
assert o["mem_limit"] == o["memswap_limit"] == 15 * GIB
assert o["pids_limit"] == 2048 and o["shm_size"] == GIB and o["cpu_shares"] == 256
assert o["user"] == "64000:64000" and o["cap_drop"] == ["ALL"]
assert o["security_opt"] == ["no-new-privileges"] and o["read_only"] and o["init"]
assert o["tmpfs"] == {"/tmp": "size=2g,mode=1777,exec"}
assert {(m["Source"], m["Target"]) for m in o["mounts"]} == {
    (f"{HOST}/workspaces/7", "/work"), (f"{HOST}/cache/example", "/cache")}
assert o["entrypoint"] == ["python"] and o["command"] == ["-V"]       # the image's own entrypoint never applies
assert not o.get("privileged") and "restart_policy" not in o
```

Also assert that the environment holds only the values from Step 3 and the project's `env`, and that a server variable named `GITHUB_TOKEN` is absent.

- [ ] **Step 2:** Run them. Expected: fail.
- [ ] **Step 3: Implement.** Working folder `/work/src`; `HOME=/work/home`; `PATH` starts with `/work/venv/bin`; pip, npm and uv caches point into `/cache`. Use bind mounts that fail when the source is missing. Labels are `localmason.instance`, `localmason.build` and `localmason.step`. Names are `localmason-build-<id>-<step>`, plus `-<instance>` when one is set. Every lookup, stop and removal filters by instance, so a dev server never touches another server's builds. Docker's log is `json-file`, one file of at most 500 MB, so output cannot fill Docker's storage.
- [ ] **Step 4: Write tests marked `docker`** (instance `dev`): a runner for instance `dev` neither lists nor removes a container labelled for another instance; output and exit code are returned; the root filesystem is read-only; `/work` is writable; `/var/run/docker.sock` is absent; a process using more than its memory gives `oom=True`; `stop` ends a process that ignores the stop signal within 15 seconds; the effective capability set is empty.
- [ ] **Step 5:** Run unit tests and ruff here. Then run the Docker tests on Unraid in `localmason-test-runner-dev`, with a data folder under `localmason-dev/test`. Expected: all pass and no test containers remain. Commit: `add Docker runner`.

### Task 7: Logs and build engine

**Files:** Create `src/localmason/server/logs.py`, `src/localmason/server/engine.py`. Test: `tests/test_logs.py`, `tests/test_engine.py`.

**Consumes:** `Store`, `Runner`, `GitHub`, `read_zip`, `unpack`, `Config`.

**Produces:**

```python
class LogFile:
    def __init__(self, path: Path, cap: int = 200 * 1024**2)
    def write(self, data: bytes) -> list[tuple[int, str]]    # progress lines found
    def rewind(self, offset: int) -> None
    def read(self, offset: int, limit: int = 262144) -> tuple[str, int]     # text, next offset
    def tail(self, lines: int = 30) -> list[str]
    size: int; cut: bool
class Engine:
    def __init__(self, config, store, runner, github, free_disk: Callable[[], int])
    async def start(self) -> None        # recover, then schedule
    async def close(self) -> None        # leaves build containers running
    def submit(self, request: BuildRequest, client: str, upload: Path | None) -> BuildView
    def cancel(self, build_id: int) -> BuildView
    def log(self, build_id: int) -> LogFile
```

- [ ] **Step 1: Write failing log tests:** invalid bytes become `�`; a character split over two writes is kept whole; reads never split a character; an offset inside a character or past the end is handled without an exception; missing final newline appears in `tail`; `##progress 40 halfway` returns `(40, "halfway")`; `##progress 400` is ignored; writing past the cap sets `cut` and stops growth (Review Focus 2).
- [ ] **Step 2: Write failing engine tests** with `FakeRunner`:

```python
def test_two_run_third_waits(): ...            # third: waiting_reason == "waiting for 1 build ahead or free CPU and memory"
def test_large_build_is_not_overtaken(): ...   # 6.5 running, 13 queued, 6.5 queued: neither queued build starts
def test_limits_never_exceeded(): ...          # reserved <= 13 CPUs and 30 GB after every start
def test_low_disk_waits_then_starts(): ...     # waiting_reason == "low disk space on the server"
def test_setup_failure(): ...                  # failed, step == "setup 1", its exit code; command never starts
def test_oom(): ...                            # failed, reason == "out of memory" (Review Focus 5)
def test_disk_limit(): ...                     # failed, reason == "disk limit"
def test_timeout_covers_setup_and_command(): ...  # timed_out
def test_cancel_queued_and_running(): ...      # cancelled, even when the command exits 0 while stopping
def test_tree_mismatch(): ...                  # error, reason mentions "do not match"; nothing starts
def test_bad_zip_or_failed_fetch_is_error(): ...  # error with the SourceError message
def test_docker_failure_is_error(): ...        # error, never failed
def test_recovery_running(): ...               # replays output from the step's start; no duplicates or gaps
def test_recovery_missing_container(): ...     # error
@pytest.mark.parametrize("code", [137, 143])
def test_recovery_interrupted(code): ...       # error, reason == "interrupted by a server restart" (Review Focus 3)
def test_recovery_finished_while_down(): ...   # exit 0 continues with the next step or passes
def test_cleanup(): ...                        # workspace, upload and containers gone; records older than 30 days gone
```

- [ ] **Step 3:** Run them. Expected: fail.
- [ ] **Step 4: Implement.** One scheduler loop. Blocking work runs in threads. `preparing` covers fetching, unpacking and setup; `running` covers the command. Save the step index and log offset before each step starts. On recovery, rewind the log to that offset and replay the container's output. A build that was still fetching or unpacking starts that work again. Timeouts are measured from `started_at`, so a restart does not extend them. Check disk use every 5 seconds without following links. Clear a project's cache over 20 GB only when that project has no active build. Workspace layout is `src`, `home` and `venv`, owned by `64000:64000` (skipped on Windows).
- [ ] **Step 5:** Run all tests and ruff. Expected: pass. Commit: `add logs and build engine`.

### Task 8: HTTP and WebSocket API

**Files:** Create `src/localmason/server/app.py`. Test: `tests/test_app.py`.

**Consumes:** `Engine`, `Store`, `Config`.

**Produces:** `create_app(config: Config, store: Store, engine: Engine) -> FastAPI` and `main()`, with the spec's routes under `/api/v1`.

- `POST /builds`: JSON `BuildRequest` for GitHub; multipart with `request` (JSON) and `source` (zip) for files. Returns 201, or 200 for a repeated `request_id`, with a `BuildView`.
- `GET /builds/{id}` returns `BuildDetail`. `GET /builds/{id}/logs` returns `LogChunk`. `GET /passes` takes `project`, `tree` or `commit`, and repeated `command`; it uses the current configuration version and returns a `BuildView` or 404.
- WebSocket `/builds/{id}/events?offset=N` sends `{"type": "state", "build": BuildView}` and `{"type": "log", "chunk": LogChunk}`, then closes with 1000 after the final state and all log text.
- Errors are `{"error": "<message>"}`: 401 key, 404 unknown build, 409 cancelling a finished build, 411 missing length, 413 too large, 422 bad request.

- [ ] **Step 1: Write failing tests:** every route, WebSocket included, refuses a missing, wrong or revoked key, except `/health`; the key check happens before any upload is read; a key in the query string is refused; an unknown project or empty command gives 422; a repository other than the project's own gives 422; upload over 500 MB gives 413; the same request sent twice gives one build, and an upload cut short gives none (Review Focus 4); logs resume from an offset; the WebSocket sends state, log and final messages in order and resumes from an offset; `/health` gives 503 when Docker is unreachable and shows no configuration.
- [ ] **Step 2:** Run them. Expected: fail.
- [ ] **Step 3: Implement.** Authentication and the length check are ASGI middleware covering HTTP and WebSocket, because FastAPI reads uploads before running dependencies. On the stop signal, `main()` closes the engine before the web server finishes its open requests. Uploads go to `<data>/uploads`. The WebSocket checks the store and log every 250 ms, with no separate message system. Disable the interactive API pages. `main()` runs `check_own_limits` first and reads `LOCALMASON_CONFIG` (default `/config/localmason.toml`) and the optional `LOCALMASON_GITHUB_TOKEN`.
- [ ] **Step 4:** Run all tests and ruff. Expected: pass. Commit: `add API`.

### Task 9: Command-line client

**Files:** Create `src/localmason/client/api.py`, `src/localmason/client/cli.py`. Test: `tests/test_cli.py`.

**Consumes:** `take_snapshot`, the Task 8 API, `protocol.py`.

**Produces:** `main(argv: Sequence[str] | None = None) -> int`, plus:

```python
class Api:
    def __init__(self, url: str, key: str)
    def submit(self, request: BuildRequest, source: Path | None) -> BuildView     # retries with the same request_id
    def get(self, build_id: int) -> BuildDetail
    def follow(self, build_id: int, offset: int = 0) -> Iterator[BuildView | LogChunk]
    # and logs, cancel, list, find_pass
```

- [ ] **Step 1: Write failing tests** against a real local server with `FakeRunner`: exit codes 0, 7 (build returned 7), 120, 121, 122 and 123; the last line always names the state; failure output has the exit code, duration, source, step, last 30 lines and `localmason logs <id>`; `--detach` returns after queueing; `--json` prints only one JSON object to standard output; a dropped WebSocket resumes with no missing or repeated text; a refused WebSocket falls back to polling every 2 seconds; Ctrl+C leaves the build running and prints the `watch` and `cancel` commands; `check` returns 0 with a pass and 1 without; output with characters the Windows console lacks does not crash; the key never appears in output; everything after `--` is sent unchanged.
- [ ] **Step 2:** Run them. Expected: fail.
- [ ] **Step 3: Implement.** Declare `lmason` in `[project.scripts]` as a second name for `localmason`; usage and error text show the name it was called by, and a test checks that both names point to the same function. Implement `run`, `status`, `watch`, `logs`, `cancel`, `list` and `check` with argparse, as in the spec. `run` needs exactly one of `--files` or `--github`. `check <commit>` finds the tree with local Git. Terminal control codes from builds are removed unless output is a terminal. Settings come from `LOCALMASON_URL` and `LOCALMASON_KEY`.
- [ ] **Step 4:** Run all tests and ruff. Expected: pass. Commit: `add client`.

### Task 10: Images and documentation

**Files:** Create `Dockerfile`, `.dockerignore`, `images/panelglide/Dockerfile`, `images/java/Dockerfile`, `examples/java/` (a small Maven project with one test), `README.md`, `docs/unraid.md`, `docs/projects.md`, `docs/claude-instructions.md`.

- [ ] **Step 1: Server image.** `python:3.13-alpine` with Git and CA certificates if all unit and Docker tests pass on it, otherwise `python:3.13-slim`; record both sizes. It has Git 2.32 or later, installing `localmason[server]`, starting `python -m localmason.server.app` on port 8090. `.dockerignore` allows only what the build needs.
- [ ] **Step 2: PanelGlide image.** Python 3.13, Node 24, 7-Zip with RAR support, and Playwright's Chromium with its system packages in a folder readable by user 64000. Match the Playwright version in PanelGlide's `requirements/dev.txt`.
- [ ] **Java image and other projects.** `images/java`: a current long-term JDK and Maven, no `VOLUME`, usable by user 64000. `docs/projects.md` explains how to add a new kind of project: choose or build an image, find its ID, add the entry, run it; what is refused and why; and the limits and exclude rules. It has example entries for Python, Node and Java that keep downloads in `/cache` (Maven through `MAVEN_ARGS`, Gradle through `GRADLE_USER_HOME`). The example configuration gets the same entries.
- [ ] **Step 3: `docs/unraid.md`.** Cover building images, finding an image ID, creating the folders, the run command, keys, the GitHub token, upgrades, backups and removal. The run command includes:

```text
--name localmason --restart unless-stopped --cpus 1 --memory 2g --memory-swap 2g -p 8090:8090
-v /var/run/docker.sock:/var/run/docker.sock
-v /mnt/cache/appdata/localmason/data:/data
-v /mnt/cache/appdata/localmason/config:/config:ro
```

- [ ] **Step 4: `README.md` and `docs/claude-instructions.md`.** The README states what LocalMason does, the client commands and exit codes, and the spec's accepted risks, with the Docker socket first. The instructions tell Claude sessions when to use LocalMason, how to read exit codes, and that it does not replace the test run on the PC before a push.
- [ ] **Step 5: Verify.** Build all images. Run `docker run --rm --entrypoint localmason-admin <image> --help`; expected: usage text. Run `git grep -nE "gmail|192\.168\.|lm_[A-Za-z0-9_-]{20}|github_pat_"`; expected: no real values. Commit: `add images and documentation`.

### Task 11: Trial on Unraid

The owner approved testing directly on Unraid with `-dev` names on 2026-12-31. Record results in `docs/superpowers/plans/2026-12-31-localmason-trial.md`, without private details.

- [x] **Step 1:** Note which containers are running. Build all images on Unraid. Run the `docker` tests in a temporary container, using a separate test data folder. Expected: all pass and no `localmason-build-*-dev` containers remain.
- [x] **Step 2:** Deploy `localmason-dev` on port 8091 with `instance = "dev"`. Its configuration stays on Unraid. PanelGlide's setup creates `/work/venv`, installs `requirements/dev.txt` with hashes, installs the project, then runs `npm ci` and `npm run build` in `web`. The owner stores the client key in `LOCALMASON_KEY` and creates a GitHub token only if a private repository is needed.
- [ ] **Step 3:** Work through the spec's eight acceptance checks. The Java check uses `examples/java`. Docker's disk on this server is slow and stays where it is, by the owner's decision, so record container overhead separately from build time. For check 4, sample `docker stats` while two builds use all the CPU and memory they can. Expected: LocalMason and its builds stay within 14 CPUs and 32 GB. Open: check 1 is partly met, see the [trial record](2026-12-31-localmason-trial.md).
- [x] **Step 4:** If PanelGlide's tests need a `.git` folder or more than the default limits, stop and ask the owner before changing the design.
- [ ] **Step 5:** Compare the running containers with Step 1, remove test data, commit the trial record, and report to the owner: results, timings against this PC, and the proposed `CLAUDE.md` text for approval.

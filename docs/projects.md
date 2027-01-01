# Projects

A project is a name, a Docker image with the tools it needs, and a few settings. LocalMason knows nothing
about languages: a new kind of project needs an image and an entry in the configuration, and no change to
the server.

## Add a project

**1. Choose an image.** It needs the language and the tools of your project, but not its packages: setup
commands install those. Often an official image will do, such as `python:3.13-slim` or `node:24-slim`. This
repository has two more: [images/java](../images/java/Dockerfile) and
[images/panelglide](../images/panelglide/Dockerfile), which has Python, Node, 7-Zip and Chromium.

**2. Get it onto the server.** LocalMason never downloads an image by itself. On the server, one of:

```text
docker pull python:3.13-slim
docker build -t localmason-java images/java
```

**3. Find its ID.** The configuration names images by ID, so that an image cannot change unnoticed:

```text
docker image inspect -f '{{.Id}}' python:3.13-slim
```

**4. Add an entry** to `localmason.toml`, like those below, with this ID as `image`.

**5. Restart the server**, which reads its configuration only when it starts, and look at its log:

```text
docker restart localmason
docker logs --tail 20 localmason
```

Builds that are already running their command go on. If you changed the settings of a project, its builds
that are queued or still in setup end in error and have to be sent again. Earlier passes of that project no
longer count for `localmason check`.

An admin may use the new project at once. Every other account needs it on its list first: see
[Users and keys](unraid.md#users-and-keys).

**6. Try it**, from inside the project's Git repository on your PC:

```text
localmason run --project example --files . -- python -m pytest
```

When you update an image, its ID changes: put the new one into the configuration. Keep the old image until
you have done that.

## Settings of a project

| Setting | Meaning | Default |
| --- | --- | --- |
| `image` | The ID of the image | required |
| `github` | The repository, as `owner/name`. Needed only to build commits from GitHub | none |
| `setup` | Commands that run before the submitted one. Each is a list of arguments | none |
| `env` | Environment variables for all commands. Every build can read them, so put no secrets here | none |
| `cpus` | CPUs for one build | 6.5 |
| `memory` | Memory for one build | 15g |
| `timeout` | Seconds for the whole build, setup included | 1800 |

The server's own settings are explained in [examples/localmason.toml](../examples/localmason.toml).

## What a build gets

Each setup command, and then the submitted command, runs in a new container. If one fails, the build stops
there, and the result names it. Only two folders carry over from one command to the next:

| Folder | What it is |
| --- | --- |
| `/work` | The workspace of this build, which is deleted at its end. Your files are in `/work/src`, where every command starts |
| `/cache` | The package cache of the project, which all its builds share |

- It runs as user and group `64000`, which has no name in the container. It cannot become root.
- Everything outside `/work`, `/cache` and `/tmp` is read-only, so a build cannot install system packages.
  Put those into the image.
- `/tmp` is in memory. It holds 2 GB at most, counts towards the memory limit, and is empty for each command.
- `HOME` is `/work/home`.
- `PATH` begins with `/work/venv/bin`, so the commands after the one that makes a Python environment there
  use it.
- pip, npm and uv keep their downloads in `/cache`. LocalMason sets `HOME`, `PATH`, `PIP_CACHE_DIR`,
  `npm_config_cache` and `UV_CACHE_DIR`, and `env` cannot change them.
- The image's own entrypoint, user and health check are not used.
- There is no `.git` folder. Tools that ask Git for a version number need another way.

No shell reads the commands. For `&&`, `*` or `$NAME`, use `["sh", "-c", "..."]`.

Many programs start one process for each CPU of the whole server, not of the build's share. Tell them how
many to use, for example with `--jobs 6`.

A build can report its progress by printing a line such as `##progress 40 running the tests`.

## Examples

Replace the zeros with the ID of your image.

### Python

With the image `python:3.13-slim`:

```toml
[projects.example]
image = "sha256:0000000000000000000000000000000000000000000000000000000000000000"
github = "owner/name"
setup = [
    ["python", "-m", "venv", "/work/venv"],
    ["pip", "install", "-r", "requirements.txt"],
]
env = { CI = "true" }
```

```text
localmason run --project example --files . -- python -m pytest
```

### Node

With the image `node:24-slim`:

```toml
[projects.node-example]
image = "sha256:0000000000000000000000000000000000000000000000000000000000000000"
setup = [["npm", "ci"]]
env = { CI = "true" }
```

```text
localmason run --project node-example --files . -- npm test
```

If the web app is in a folder of its own, use `["npm", "--prefix", "web", "ci"]`.

### Java with Maven

With the image from `images/java`, which has JDK 25 and Maven:

```toml
[projects.java-example]
image = "sha256:0000000000000000000000000000000000000000000000000000000000000000"
env = { MAVEN_ARGS = "-B -ntp -Dmaven.repo.local=/cache/maven" }
```

To try it with the small project in `examples/java`, from inside this repository:

```text
localmason run --project java-example --files . -- mvn -f examples/java test
```

Maven reads `MAVEN_ARGS` from version 3.9.0 on.

### Java with Gradle

With the same image, and the Gradle wrapper of your project, which downloads Gradle into the cache:

```toml
[projects.gradle-example]
image = "sha256:0000000000000000000000000000000000000000000000000000000000000000"
env = { GRADLE_USER_HOME = "/cache/gradle", GRADLE_OPTS = "-Dorg.gradle.daemon=false" }
```

```text
localmason run --project gradle-example --files . -- sh gradlew test
```

Gradle does not support two containers that write to the same user home at once. If two builds of one
project run at the same time, one can fail while it waits for a lock. To prevent that, give the project more
than half of the CPUs that builds may use, and then only one fits at a time.

### Official Java images

Checked on 2026-12-31 in Docker Hub:

- **Gradle:** `gradle:9.9.4-jdk25-noble` declares a volume, `/home/gradle/.gradle`, so LocalMason refuses it.
  Use the wrapper as above.
- **Maven:** `maven:3.9.16-eclipse-temurin-25` declares none, so it can be used in place of `images/java`.

### A larger project: PanelGlide

PanelGlide has a Python server, a web app and browser tests. With the image from `images/panelglide`:

```toml
[projects.panelglide]
image = "sha256:0000000000000000000000000000000000000000000000000000000000000000"
github = "owner/panelglide"
setup = [
    ["python", "-m", "venv", "/work/venv"],
    ["pip", "install", "--require-hashes", "-r", "requirements/dev.txt"],
    ["pip", "install", "--no-deps", "--no-build-isolation", "-e", "."],
    ["npm", "--prefix", "web", "ci", "--no-fund", "--no-audit"],
    ["npm", "--prefix", "web", "run", "build"],
]
```

```text
localmason run --project panelglide --files . -- python tools/test.py server --jobs 4
localmason run --project panelglide --files . -- python tools/test.py browser --jobs 3
```

The image holds the Chromium of one Playwright version. After an update of Playwright in
`requirements/dev.txt`, change the version and hashes in the image's Dockerfile too, and build it again.

## Limits

These are the defaults. You can change all but the last three, for one project or for the whole server.

| Limit | Default | At the limit |
| --- | --- | --- |
| CPUs for one build | 6.5 | The build gets no more |
| Memory for one build | 15 GB | The build fails, normally with the reason "out of memory" |
| Time for one build | 30 minutes | The build is stopped: timed out |
| Workspace of one build | 20 GB | The build fails with the reason "disk limit" |
| Package cache of a project | 20 GB | The project's running builds fail with the reason "disk limit", and the cache is cleared |
| Log of one build | 200 MB | The build goes on, and its log is cut off |
| Builds at once | 2 | The others wait |
| Free disk space | 50 GB | While there is less, builds wait |
| All builds together | 13 CPUs and 30 GB | The next build waits |
| Zip of uploaded files | 500 MB | Refused, and never more than this by the client |
| Unpacked files | 2 GB | Refused, and never more than this by the client |
| Processes of one build | 2048 | No more can be started |
| Shared memory (`/dev/shm`) | 1 GB | |
| `/tmp` | 2 GB | The disk is full there |

Builds start strictly in the order in which they came, unless an admin moves one to the front or pauses the
queue. A build that needs much therefore holds up smaller ones behind it. Workspaces are measured about every 5
seconds and package caches about every 30, so a build can go over these limits for a moment. Folders nested so
deeply that their path is longer than 32 KB count as over the limit, so "disk limit" can mean that as well.

A command may have 1,024 arguments and 131,072 bytes in all.

## What is refused, and why

| What | Why |
| --- | --- |
| An image given by name, such as `python:3.13` | A name can mean another image tomorrow. Use the ID |
| An image that is not on the server | LocalMason downloads none: you decide what runs |
| An image that declares a `VOLUME` | Docker would keep that data outside the limits for disk space |
| A project that asks for more CPU or memory than builds may use | It could never start, so the server does not start either |
| `HOME`, `PATH` or the cache settings in `env` | LocalMason sets them. Builds of the project end in error |
| A GitHub repository other than the one in the project's entry | The server's token may be able to read more than you want to build |
| Git submodules and Git LFS | Not supported |
| A single file above 512 MB, or more than 200,000 files and folders | They would take too much of the server's memory |
| A link that leads out of the repository | It would mean something else on the server |

A build cannot ask for an image, a mount, more privileges or higher limits. Only the configuration decides
them.

## What is sent

With `--files`, the client sends what Git would commit if you added everything: tracked files with their
present changes, and untracked files that Git does not ignore. It lists the untracked files first. Your
repository and its index are not changed. An untracked folder that is a Git repository of its own is left out,
and the client says so.

Every extra file changes the fingerprint of the build. If you do not commit that file, `localmason check`
will not find the pass. So leave out what does not belong to the change:

- `--tracked-only` leaves out all untracked files.
- `--exclude PATTERN` leaves out untracked files that match, and can be given several times.

Changes to tracked files are always sent. Patterns work like this:

| Pattern | Leaves out |
| --- | --- |
| `notes.txt` | Every file or folder with this name, anywhere |
| `*.log` | Every file or folder whose name ends in `.log`, anywhere |
| `docs/drafts` | This path from the root of the repository. If it is a folder, all that is in it |
| `docs/*.txt` | Text files directly in `docs`, as `*` does not match `/` |
| `build/` | The folder `build` at the root, with all that is in it. A pattern that ends in `/` matches only folders |

A pattern with a `/` anywhere in it starts at the root, which is not how `.gitignore` treats one that only
ends in `/`. `**` is refused. Upper and lower case differ. Put patterns in quotes, or your shell may replace
the `*`.

**Secrets.** The client stops if an untracked file looks like it holds a secret: `.env`, `.env.*`, `*.pem`,
`*.key`, `*.pfx`, `*.p12`, `*.kdbx`, `id_rsa*`, `id_ed25519*`, `id_ecdsa*`, `.npmrc`, `.netrc`, `_netrc`,
`.pypirc`, `.git-credentials` and `credentials.json`. It goes by the name only, and `.env.example`,
`.env.sample` and `.env.template` are allowed. Leave the file out with `--exclude`, add it to `.gitignore`, or
send it with `--allow-secret PATH`. Tracked files are not checked: an `.npmrc` that belongs to the
project is sent once Git tracks it.

With `--github owner/name@ref`, the server fetches the commit itself, so push it first.

## What does not work

- **Tests that start containers of their own**, such as Testcontainers, and building Docker images. Builds
  cannot reach Docker, because that would make them root on the server.
- **Programs that need a graphics card.**
- **Windows programs.** Builds run in Linux containers.
- **Services started by a setup command.** They end with its container. Start them in the submitted command.
- **Getting files out of a build.** You get the log and the result. Print what you need to know.

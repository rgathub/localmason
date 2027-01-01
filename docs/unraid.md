# Set up the server on Unraid

These steps also work on another Linux machine with Docker: only the folders differ. Run them as root in
Unraid's terminal, unless a step says otherwise.

**Before you begin:** the server gets Docker's socket, and access to that is equal to root on this machine.
Read [the risks](../README.md#risks-that-you-accept) first.

You need:

- Docker with cgroup version 2. `docker info | grep -i cgroup` must say `Cgroup Version: 2`.
- A cache disk or pool with well over 50 GB free, as builds wait below that. The examples use `/mnt/cache`.
  If your pool has another name, change it everywhere.

## 1. Create the folders

```text
mkdir -p /mnt/cache/appdata/localmason/data /mnt/cache/appdata/localmason/config /mnt/cache/appdata/localmason/source
chmod 700 /mnt/cache/appdata/localmason
```

The server runs as root in its container, and only root needs access to these folders. With mode 700 nobody
else can read them, also if `appdata` is shared on the network. Inside `data`, the server itself gives each
build's workspace, and the package caches, to user 64000, which builds run as.

Use the path of the disk, `/mnt/cache/...`, and not `/mnt/user/...`. Do not run Unraid's "New Permissions"
tool on this folder: it would take the package caches away from the builds. If that has happened, delete
the folders in `data/cache` while no build runs.

Nothing may move these files either. In the settings of the `appdata` share, "Primary storage" should be this
pool and "Secondary storage" should be "None", which is Unraid's default for `appdata`. If the mover action
goes from the pool to the array, the mover takes files away from `/mnt/cache/...`, and the server loses them.

## 2. Copy the source to the server

Unraid has no Git. On your PC, in a copy of this repository:

```text
git archive -o localmason.tar HEAD
scp localmason.tar root@server:/mnt/cache/appdata/localmason/
```

Then on the server:

```text
cd /mnt/cache/appdata/localmason
tar -xf localmason.tar -C source
```

## 3. Build the images

```text
cd /mnt/cache/appdata/localmason/source
docker build -t localmason:0.1.0 .
```

Your projects need images too. This repository has one for Java and one for PanelGlide, and official images
often do: see [projects.md](projects.md).

```text
docker build -t localmason-java images/java
docker build -t localmason-panelglide images/panelglide
```

The configuration names them by ID. This prints it:

```text
docker image inspect -f '{{.Id}}' localmason-java
```

Between builds no container uses these images, so Unraid's Docker page lists them as orphan images. Do not
remove them there, nor with `docker image prune -a`.

## 4. Make a network for builds

This step is recommended. On Docker's default network, `bridge`, builds can reach your other containers there
directly, also on ports that you never published. Docker keeps its bridge networks apart, so give builds one
of their own:

```text
docker network create localmason
```

Builds can still reach each other, your home network, the internet, and this machine itself: its web page, shares
and SSH, and the ports that containers publish.

Unraid by default may remove networks that you made yourself when its Docker service starts. Under Settings,
Docker, set "Preserve user defined networks" to "Yes". You can change that only while the
Docker service is stopped, which stops all your containers.

If the network is missing when a build starts, the build ends in error with Docker's message that it was not
found. It never falls back to another network. Create the network again, and send the build again.

## 5. Write the configuration

```text
cd /mnt/cache/appdata/localmason
cp source/examples/localmason.toml config/localmason.toml
chmod 600 config/localmason.toml
nano config/localmason.toml
```

- `host_data_dir` is the data folder as Unraid sees it. It must be the same folder that the run command below
  mounts as `/data`.
- `network` is the network of builds. Set it to `"localmason"` if you made one in step 4.
- `[limits]` says how much LocalMason may use in all. The example has 14 CPUs and 32 GB: change that to what
  your machine can spare.
- `[projects.…]` are your projects. Delete the examples that you do not need. See [projects.md](projects.md).

## 6. A GitHub token, if you need one

The server needs it only to build commits of private repositories. Uploaded files need none, and neither do
public repositories, though GitHub allows fewer requests without a token.

On GitHub, create a **fine-grained personal access token**. Choose "Only select repositories" and pick those
that the server builds. Under the repository permissions, give it **Contents: Read-only** and nothing else.
Then put it into a file of its own:

```text
cd /mnt/cache/appdata/localmason
touch server.env
chmod 600 server.env
nano server.env
```

The file has one line, without quotes:

```text
LOCALMASON_GITHUB_TOKEN=your-token
```

Builds never get the token. Everyone who can use Docker on this machine can read it, with `docker inspect`.

## 7. Start the server

```text
docker run -d --init --name localmason --restart unless-stopped \
  --cpus 1 --memory 2g --memory-swap 2g --stop-timeout 30 \
  -p 8090:8090 \
  --env-file /mnt/cache/appdata/localmason/server.env \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v /mnt/cache/appdata/localmason/data:/data \
  -v /mnt/cache/appdata/localmason/config:/config:ro \
  localmason:0.1.0
```

Leave out the `--env-file` line if you have no token.

If you use Docker Compose, [docker-compose.yml](../docker-compose.yml) does the same: run
`docker compose up -d --build` in the folder `source`, after steps 1 to 6 and after each upgrade of the source. It reads the token from `server.env` if
that file is there.

- `--cpus` and `--memory` must not be more than `server_cpus` and `server_memory` in the configuration. The
  server refuses to start without these limits, because the limit for LocalMason as a whole counts on them.
- `--init` lets the server be stopped at any moment, also while it starts, and clears away processes that Git
  leaves behind.
- `--stop-timeout 30` gives it time to stop cleanly, for which it needs up to about 8 seconds.
- Docker may warn that the kernel does not support swap limits. See [the notes on Unraid](#notes-on-unraid).

Look whether it runs:

```text
docker logs localmason
curl http://localhost:8090/api/v1/health
```

The second command should print `{"status":"ok"}`. `docker ps` shows `healthy` after a minute or so. It shows
`unhealthy` also if the server runs and Docker does not answer it.

## 8. Create a key

Give each PC or person a key of its own, so that you can take back one without the others:

```text
docker exec localmason localmason-admin key create my-pc
```

It is shown only this once. The server keeps no more than a hash of it. To see the names of the keys, and to
stop one from working:

```text
docker exec localmason localmason-admin key list
docker exec localmason localmason-admin key revoke my-pc
```

## 9. Connect your PC

On your PC, set `LOCALMASON_KEY` to the key and `LOCALMASON_URL` to the server's name or IP address on your
network with port 8090, such as `http://server:8090`. On Windows, in PowerShell:

```text
setx LOCALMASON_URL http://server:8090
setx LOCALMASON_KEY your-key
```

Open a new window after that. Then `localmason list` should say that there are no such builds. The
[README](../README.md#quick-start) says how to install the client.

**The server must not be reachable from the internet.** Anyone with a key can run commands on it, and the
key travels unencrypted. Do not forward port 8090 in your router, and do not put it behind a public proxy or
tunnel. To use another port, change the first number: `-p 8095:8090`, and then `http://server:8095`.

## Change the configuration

Edit `config/localmason.toml`, then:

```text
docker restart localmason
docker logs --tail 20 localmason
```

Builds that run go on without the server, and it finds them again. If there is a mistake in the file, the log
says where, and Docker tries again and again until it is corrected. A new token needs a new container, as in
an upgrade.

Change `instance` only while no builds run. The server finds its containers by that name: running
builds would end in error, and their containers would stay and go on outside the limits.

## Upgrade

On your PC, make and copy the new `localmason.tar` as in step 2. Then, on the server, unpack it into an empty
`source` folder and build the image under its new version, here 0.2.0:

```text
rm -rf /mnt/cache/appdata/localmason/source &&
mkdir /mnt/cache/appdata/localmason/source &&
tar -xf /mnt/cache/appdata/localmason/localmason.tar -C /mnt/cache/appdata/localmason/source &&
docker build -t localmason:0.2.0 /mnt/cache/appdata/localmason/source
```

Stop the server, and keep its database, logs and configuration in `before-0.2.0`. Paste the block as a whole:

```text
cd /mnt/cache/appdata/localmason &&
[ ! -e before-0.2.0 ] &&
mkdir copying && mkdir copying/data &&
docker stop localmason &&
cp -a data/localmason.db* data/logs copying/data/ &&
cp -a config copying/ &&
mv copying before-0.2.0 &&
docker rm localmason &&
echo "DONE: start the new version" ||
echo "STOPPED: do not start the new version"
```

It stops at the first thing that fails, and if `before-0.2.0` is there already. After `STOPPED`, the old server
can go on: `docker start localmason`. If the new version runs already, the upgrade is done: leave it. Before you
try again, delete the folder `copying` if it is there. If you upgrade again after going back, first rename
`before-0.2.0` and `after-0.2.0`.

After `DONE`, run the command of step 7 with the new version. Keys, builds and logs are in `data` and stay. Builds
that run go on meanwhile.

Update the client on each PC as well, in the same copy of the repository:

```text
uv tool install --reinstall .
```

`localmason --version` shows the client's version, and `docker exec localmason localmason-admin --version` the
server's. If a newer client asks for something that the server does not know yet, the server refuses the build and
names it.

### Go back

This puts the whole of `data` and `config` aside as `after-0.2.0`, and a copy of `before-0.2.0` in their place.
So no old database file ever gets beside a newer one, which could damage the database. Wait until no build
runs, as the workspaces are moved away too:

```text
cd /mnt/cache/appdata/localmason &&
ls -d before-0.2.0/data/localmason.db before-0.2.0/config/localmason.toml data config &&
[ ! -e after-0.2.0 ] &&
mkdir restoring &&
cp -a before-0.2.0/data before-0.2.0/config restoring/ &&
docker stop localmason && docker rm localmason &&
mkdir after-0.2.0 &&
mv data config after-0.2.0/ &&
mv restoring/data restoring/config . &&
rmdir restoring &&
echo "DONE: start the old version" ||
echo "STOPPED: do not start the old version"
```

It stops at the first thing that fails, and changes nothing if the copy is not there or `after-0.2.0` is. If there
is no container `localmason`, leave out the line that stops it. After `STOPPED`, look for these folders:

- Only `restoring` is there: delete it before you try again.
- Both `restoring` and `after-0.2.0` are there: delete nothing, and do not run the block again. Move `data` and
  `config` to `after-0.2.0`, each only if it is not in there yet. Then move `data` and `config` from `restoring` to
  their place, and start the old version.
- Only `after-0.2.0` is there: it is from an earlier time. Keep it, and rename it if you want to go back again.

After `DONE`, run the command of step 7 with the old version. Then:

- Look at `localmason list` before you send anything again. Of the builds that were queued or running when the
  copy was made, those from GitHub may run by themselves, and uploaded files have to be sent again.
- Do not use any build number that you noted since the copy. The server gives these numbers again, to other builds.
- Builds, keys and changes of the configuration since the copy are only in `after-0.2.0`. Keep it until you need
  nothing from it. It also has the package caches, so the next builds download their packages again.

## Back up

Back up these:

| What | Why |
| --- | --- |
| `config`, `server.env` | Your configuration and the token. Keep the backup as safe as they are |
| `data/localmason.db`, with `localmason.db-wal` and `localmason.db-shm` if they are there | Builds and keys |
| `data/logs` | The logs, if you want to keep them |

Stop the server while you copy the database, so that its files fit together: `docker stop localmason`, copy,
`docker start localmason`. Keep the folders `data` and `config` in the backup.

To restore it, rename `before-0.2.0` and `after-0.2.0` if they are there. Put the backup's `data` and `config` into a
new folder with exactly the name `before-0.2.0`, and follow [Go back](#go-back). Start the version that the backup
was made with. Put `server.env` back separately.

Leave out the rest of `data`. `workspaces` and `cache` can be very large and change all the time. `scratch`,
`uploads` and `trash` are only for the moment, and `server.lock` is empty. If you use a backup tool for
`appdata`, exclude these folders there, and also in `after-0.2.0/data`, or delete them in that one.

The server deletes the records and logs of builds after 30 days (`keep_days`).

## A second server for development

To try a new version beside the real one, give it an instance name, and a folder, container name and port
of its own. In its configuration:

```toml
instance = "dev"
host_data_dir = "/mnt/cache/appdata/localmason-dev/data"

[limits]
total_cpus = 5
total_memory = "12g"

[projects.example]
image = "sha256:0000000000000000000000000000000000000000000000000000000000000000"
cpus = 2
memory = "4g"
```

In the run command, change the name to `--name localmason-dev`, the port to `-p 8091:8090`, and the folders to
those in `/mnt/cache/appdata/localmason-dev`. It has its own keys.

The instance name is part of the name and labels of its build containers, such as
`localmason-build-7-1-dev`, so neither server touches the builds of the other. Never run two servers with the
same instance name, not even with different data folders: each would remove the other's containers. The two
also know nothing of each other's limits, so together they can use the sum of both.

## Remove

```text
docker rm -f localmason
docker ps -a --filter label=localmason.build
```

The second command lists containers of builds that are still there. Names that end in an instance name belong
to another server. Remove yours with `docker rm -f NAME`. Then remove the images with
`docker image rm localmason:0.1.0`, and the same for those of your projects.

If you made a network for builds, remove it with `docker network rm localmason`.

Last, delete the folder `/mnt/cache/appdata/localmason` with your configuration, token, keys, builds and logs.
This cannot be undone. Delete the token on GitHub as well.

## Notes on Unraid

- **Swap.** A build should get no swap beyond its memory. Unraid's kernel cannot limit swap, so this holds only
  because Unraid has none by default. If you add swap, a build can use it on top of its memory limit.
- **Shutdowns.** If the machine or its Docker service shuts down during a build, the build is normally recorded
  as an error with the reason "interrupted by a server restart". But if its command answers the stop signal by
  ending with exit code 0, it can be recorded as passed. If only Docker restarts, it can also be recorded as
  failed. Neither counts: run a build again if the machine or Docker restarted during it.
- **The Docker page.** The container was not made from an Unraid template, so you cannot edit or update it
  there. Starting, stopping and the log work. Once you have stopped it, it stays stopped after a restart of the
  machine until you start it again.

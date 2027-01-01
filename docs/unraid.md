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
directly, also on ports that you never published. They can also reach each other, and builds that run at the
same time may belong to different users. Docker keeps its bridge networks apart, so give builds one of their
own, on which they cannot reach each other:

```text
docker network create -o com.docker.network.bridge.enable_icc=false localmason
```

Builds can still reach your home network, the internet, and this machine itself: its web page, shares and SSH,
and the ports that containers publish. While builds can reach each other, the server writes a warning to its
log, which begins with `builds can reach each other`.

Unraid by default may remove networks that you made yourself when its Docker service starts. Under Settings,
Docker, set "Preserve user defined networks" to "Yes". You can change that only while the
Docker service is stopped, which stops all your containers.

If the network is missing when a build starts, the build ends in error with Docker's message that it was not
found. It never falls back to another network. Create the network again, restart the server with
`docker restart localmason`, so that it learns the network's new addresses, and send the build again.

### Change a network that you already have

This is for a network that was made without the option above, such as one made for a server without accounts. To see how
yours is set:

```text
docker network inspect -f '{{index .Options "com.docker.network.bridge.enable_icc"}}' localmason
```

`false` means that builds cannot reach each other on it. Then there is nothing to do, if your configuration
says `network = "localmason"`. An empty line or `true` means that they can. To change that, remove the network
and make it again. This works only while no build runs. Stop the server first, so that no build starts meanwhile:

```text
docker stop localmason
docker network rm localmason
docker network create -o com.docker.network.bridge.enable_icc=false localmason
docker start localmason
```

If the second command says that the network is in use, a build still runs on it. Nothing has changed then, and
the third command fails too. Run the fourth, wait until the build has finished, and try again. Builds that were
queued wait, and run afterwards.

If your configuration says `network = "bridge"`, builds do not use the network `localmason`. Set
`network = "localmason"` in the configuration and run `docker restart localmason`. If there is no such network
yet, make it first with the command at the top of this step. Change `network` only while no build runs: the server
refuses sign-ins only from the network that is set now, so a build on the former one could try passwords.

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
- `sign_in_from_host` stays `false` on Unraid and on other Linux machines. Docker Desktop and the like need
  `true`, but only after step 8: see [who can sign in](#who-can-sign-in).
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
`docker compose up -d --build` in the folder `source`, after steps 1 to 6. It builds the image under the name in the
line `image:`. For an [upgrade](#upgrade), that name has to be a new one, or the old image loses it. It reads the
token from `server.env` if that file is there.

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

## 8. Secure the admin and create a key

Each person has an account, and each PC or session has a key of its owner's account. A new server starts with
one account, the admin `admin` with the password `localmason`. Everybody knows that password, so it is good only
for choosing another one at the first sign-in. **Until that is done, anybody on your network can do it before you
and take the server over.** So do this now, in a browser on your PC:

1. Open `http://SERVER:8090`, with the server's name or IP address on your network in place of `SERVER`.
2. Sign in as `admin` with the password `localmason`. If the page says that the name or the password is wrong, although
   you typed it right and nobody of yours has changed it, somebody was there before you. Do not reset the password:
   stop and remove the container, empty the folder `data`, and go on from step 7.
3. Choose a password of at least 12 characters. The page is [not encrypted](#the-page), so take one that you use
   nowhere else.
4. Make sure that nobody was there before you, as a new password does not remove what somebody else has made. A new
   server has only the account `admin` under **Users**, and no key. If there is anything else, somebody took the
   server over: do the same as in item 2.
5. Under **Account**, make a key for your PC and copy it. It is shown only this once. Keep it for step 9.

The server keeps no more than a hash of passwords and keys. As long as the default password works, it writes a
warning to its log at each start.

**Without a browser,** or if the server [refuses the sign-in](#who-can-sign-in), as with Docker Desktop, run these on
the server instead:

```text
docker exec localmason localmason-admin user reset admin
docker exec localmason localmason-admin user list
docker exec localmason localmason-admin key list
docker exec localmason localmason-admin key create my-pc --user admin
```

The first prints a new password, which you have to change when you first sign in. The next two show the accounts and
keys to check, and the last prints your key. **If you lose the password** later, run the first one again.

What the words mean:

- A **user** may send builds to the projects that you allow, and sees, follows and cancels only their own
  builds.
- An **admin** may use all projects. Signed in on the page, an admin also sees and cancels the builds of
  everybody, and manages the queue, accounts and keys.
- A **key** always has the rights of a user, also an admin's key. So it sees only the builds of its owner.

What you do with `localmason-admin` on the server is not written to the server's log.

## 9. Connect your PC

On your PC, set `LOCALMASON_KEY` to the key and `LOCALMASON_URL` to the server's name or IP address on your
network with port 8090, such as `http://server:8090`. The page showed the lines for that together with the key. On
Windows, in PowerShell, you can also type:

```text
setx LOCALMASON_URL http://server:8090
setx LOCALMASON_KEY your-key
```

Open a new window after that. Then `localmason list` should say that there are no such builds. The
[README](../README.md#quick-start) says how to install the client.

**The server must not be reachable from the internet.** Anyone with a key can run commands on it, and keys
and passwords travel unencrypted. Do not forward port 8090 in your router, and do not put it behind a public
proxy or tunnel. To use another port, change the first number: `-p 8095:8090`, and then `http://server:8095`.

## The page

Open the server's address in a browser, such as `http://server:8090`. It also works on a phone. What is where:

- **Builds** shows what runs, what waits and the recent builds. Open a build for its command, its result and its
  log, which follows the output. "Cancel" stops a build, after a question, and "Download whole log" saves its log as a
  file. "Start again", for a finished build from GitHub, fills in the form for a new one.
- **New build**, among the builds, starts a command on a branch, tag or commit of the project's GitHub repository.
  "Has it passed?" asks the same as `localmason check`. Files from your PC can only be sent with `localmason run`: for a
  project without a GitHub repository, the form shows the command to copy.
- **Account** has your keys and your password, and "Sign out".
- **Users**, only for admins, has all accounts, and a form for a new one. Open an account to change its role and
  projects, reset its password, disable it, and make, revoke or give away its keys.

Admins also see how much of the server is in use, and can do two things with the queue. "Move to front" lets a
waiting build start before all others. "Pause queue" lets running builds finish and starts no others until an admin
presses "Resume queue", also after a restart of the server. New builds can still be sent, and say
that `the queue is paused`.

A sign-in lasts until you close the tab, and 12 hours at most. With "Remember on this device" it lasts 30 days. Use
that only on a device of your own, and sign out when you no longer need it.

**The page is not encrypted.** Whoever can read the traffic in your network can read names, passwords and keys.
Take a password that you use nowhere else.

### HTTPS with a proxy

You do not need this to use the page. It is for you if others use your network whom you do not trust with your
password. A proxy in front of the page then encrypts it. This example uses [Caddy](https://caddyserver.com/) on
the same machine, with a certificate that it makes itself. Make a folder for it and write its configuration:

```text
mkdir -p /mnt/cache/appdata/localmason/caddy
nano /mnt/cache/appdata/localmason/caddy/Caddyfile
```

The file has these lines. In place of `SERVER`, put the name that you type in the browser for the server, such as
`tower` or `tower.local`. An IP address does not work here:

```text
SERVER {
	tls internal
	reverse_proxy localmason:8090
}
```

Give the proxy and the server a network of their own, and start the proxy:

```text
docker network create localmason-web
docker network connect localmason-web localmason
docker run -d --name localmason-https --restart unless-stopped \
  --network localmason-web -p 8443:443 \
  -v /mnt/cache/appdata/localmason/caddy/Caddyfile:/etc/caddy/Caddyfile:ro \
  -v /mnt/cache/appdata/localmason/caddy/data:/data \
  caddy:2
```

The page is now also at `https://SERVER:8443`, with the same name. Your browser warns until the PC trusts the proxy's
certificate. On Windows, in PowerShell:

```text
scp root@server:/mnt/cache/appdata/localmason/caddy/data/caddy/pki/authorities/local/root.crt .
certutil -user -addstore Root root.crt
```

- On a phone, install the same file `root.crt` as a CA certificate in the settings, or the warning stays. An
  iPhone also needs full trust switched on for it, under Settings, General, About, Certificate Trust Settings.
- From then on, the device trusts whatever is signed with the key in `caddy/data`, for any website. So let nobody read
  that folder.
- Run `docker network connect localmason-web localmason` again each time that you make the server's container anew,
  as in an upgrade. On Unraid, also set "Preserve user defined networks", as
  [step 4](#4-make-a-network-for-builds) says.
- **Keep `http://server:8090` in `LOCALMASON_URL`,** also if the page shows the other address with a new key. The
  client does not accept a certificate that the proxy made itself, so keys and files of the client stay
  unencrypted. It accepts one from a public authority, for a domain of your own.
- **All sign-ins through the proxy come from one address, that of the proxy.** So the wrong passwords of one person
  also make the others wait who sign in with the same name. The server also checks only 3 passwords at a time from one
  address, so somebody who keeps trying can hold up all sign-ins through the proxy. Builds can reach the proxy too
  and try passwords there, which the server otherwise [refuses](#who-can-sign-in). So choose long passwords.
- The proxy must not be reachable from the internet either.

## Users and keys

To let somebody else use the server, make an account for them under **Users** on the page, and choose the projects that
they may send builds to. The page shows a password for their first sign-in, only this once. Give them that and the
server's address. They sign in, choose their own password, make a key under **Account**, and follow step 9. A build can
read everything that its project gives it, such as the code and the package cache, so allow only what they may see.

The same can be done with commands on the server. These make an account and a key:

```text
docker exec localmason localmason-admin user create their-name --project example
docker exec localmason localmason-admin key create their-pc --user their-name
```

After `--project` come the projects from your configuration, one or more. The name of the account comes before it.

The other commands, all of which the page can do as well:

```text
docker exec localmason localmason-admin user list
docker exec localmason localmason-admin user projects their-name example
docker exec localmason localmason-admin user disable their-name
docker exec localmason localmason-admin user enable their-name
docker exec localmason localmason-admin user reset their-name
docker exec localmason localmason-admin user role their-name admin
docker exec localmason localmason-admin key list
docker exec localmason localmason-admin key revoke their-pc --user their-name
docker exec localmason localmason-admin key give their-pc --user other-name --from their-name
```

What they do, also on the page:

- `user projects` sets the whole list, so name every project that they may use. With no project, it takes all
  away. On the page, tick the projects. Queued builds of a project that you take away are cancelled, and its old
  builds are hidden from them until you allow it again. A project that is not in the configuration any more stays on
  the list until you untick it on the page. The command cannot name it, and so takes it away.
- `user disable` stops all keys and sign-ins of the account at once. Its queued builds are cancelled, and its
  running builds finish. `user enable` lets it work again. Accounts are never deleted. The last enabled admin
  cannot be disabled or become a user.
- `user reset` shows a one-time password and ends the account's sign-ins. Its keys go on working.
- `user role their-name user` makes an admin a user again, with only the projects on their list, which may be
  none. At that moment, their queued builds of other projects are cancelled, and old ones are hidden from them.
  So set the list first with `user projects`, which works while the account is still an admin. On the page, choose
  "User" and tick the projects, and save both at once.
- `key revoke` stops a key from working. `--user` is needed only if several people have a key of that name.
- `key give` passes a key to another account, with the builds that were sent with it. Allow the receiver the
  projects first: builds of a project that they may not use are hidden from them, and queued ones are
  cancelled. `--from` is needed only if several people have a key of that name.

A name of an account or a key is up to 64 letters, digits, `.`, `_` and `-`, and begins with a letter or a
digit. Capitals make no difference in the name of an account. Each account can have up to 50 keys.

### Who can sign in

This is about signing in on the page with a name and a password. Keys are not affected by anything here.

Nobody can sign in from the network of builds, so that a build cannot try passwords. A build that goes through
this machine looks to the server like the gateway of the server's own network, so a sign-in from there is
refused too. This also refuses a sign-in from the Docker host itself: use another PC.

With Docker Desktop and the like, every PC looks like that gateway. A sign-in is then refused with a message
that names `sign_in_from_host`. To allow it, set `sign_in_from_host = true` in the configuration. If the line
is not there yet, add it above `[limits]`. Then restart the server. The price is that builds can then try
passwords, and that all PCs that look like the gateway share the waits after wrong passwords. So replace the
default password of `admin` first.

After 5 wrong passwords for one name from one address, the next tries from there have to wait, up to 1 minute
each. Behind [a proxy for HTTPS](#https-with-a-proxy) the server sees only the proxy's address, so it cannot tell
builds from PCs. It then cannot refuse builds, so they can try passwords, and they share these waits with your PCs.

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

If your server has no accounts yet, also read [what is new for you](#from-a-server-without-accounts) before you
begin. `docker exec localmason localmason-admin user list` then ends with an error, or prints nothing.

On your PC, make and copy the new `localmason.tar` as in step 2. Then, on the server, unpack it into an empty
`source` folder and build the image under a name that the old one does not have. Here 0.2.0 stands for the new
version. If its number has not changed, which `pyproject.toml` tells, add the date to it, such as
`0.1.0-2030-01-31`, and use that wherever 0.2.0 stands below:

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

After `DONE`, run the command of step 7 with the new version. With Docker Compose, first put the new name into the
line `image:` of `docker-compose.yml` in the new `source` folder, each time that you upgrade. Keys, builds and logs
are in `data` and stay. Builds that run go on meanwhile. If you have [a proxy for HTTPS](#https-with-a-proxy), connect
its network again.

**A new version can change the database when it first starts,** as this one does for the page and the queue. An older
server then does not start, and its log says `it was made by a newer version of LocalMason`. So the only way back is
the copy in `before-0.2.0`: see [Go back](#go-back).

Update the client on each PC as well, in the same copy of the repository:

```text
uv tool install --reinstall .
```

`localmason --version` shows the client's version, and `docker exec localmason localmason-admin --version` the
server's. If a newer client asks for something that the server does not know yet, the server refuses the build and
names it.

### From a server without accounts

**A server without accounts must not open the changed database.** It is too old to notice the change and to refuse. To
return to it, follow [Go back](#go-back), which puts your copy from before the upgrade in place.

Do these once the new version runs:

- Your keys go on working, and nothing has to change on your PCs. At its first start, the new version makes the
  account `admin`, which gets all keys and builds. From then on, a key sees only its owner's builds.
- Replace the default password of that account at once. **Do not empty the folder `data`, whatever item 2 says:** it
  has your builds and keys. Follow only items 1 to 3 of [step 8](#8-secure-the-admin-and-create-a-key), or use
  `user reset` if the server refuses the sign-in from there. Then look at the accounts and at the keys of
  `admin`. If the default password is wrong, or there is another account or a key that you do not know, somebody was
  there before you. [Go back](#go-back) then, and upgrade again.
- If some keys are used by other people, make an account for each person and give it their keys, under **Users** or
  with these commands. Allow every project that they send builds to. Until you have done this, their key counts as
  yours.

  ```text
  docker exec localmason localmason-admin user create their-name --project example
  docker exec localmason localmason-admin key give their-pc --user their-name
  ```

- Builds on the network that you made before can reach each other. [Change the
  network](#change-a-network-that-you-already-have) when no build runs.

### Go back

An older server cannot use the database of a newer one, so going back needs the copy from before the upgrade.

This puts the whole of `data` and `config` aside as `after-0.2.0`, and a copy of `before-0.2.0` in their place.
So no old database file ever gets beside a newer one, which could damage the database. Wait until no build
runs, as the workspaces are moved away too.

**What changed since the copy is undone, also for accounts and keys:**

- Accounts and keys that were made since then are gone.
- Keys that were revoked since then work again, and so do accounts that were disabled.
- Passwords, roles and allowed projects are as they were then.
- If you go back to a version without accounts, every key sees and can do everything again.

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

After `DONE`, run the command of step 7, but name the old version in its last line, such as `localmason:0.1.0`. The
new version would upgrade the restored database again. With Docker Compose, put the old image into the line `image:`
of `docker-compose.yml`, and run `docker compose up -d --no-build`. For a version without accounts that image is
`localmason`, if Compose built it. Then:

- Revoke again the keys that must not work. If the old version has accounts, also disable again those that must not
  work. Do this before you tell anybody that the server is back. `docker exec localmason localmason-admin key list`
  shows the keys.
- Look at `localmason list` before you send anything again. Of the builds that were queued or running when the
  copy was made, those from GitHub may run by themselves, and uploaded files have to be sent again.
- Do not use any build number that you noted since the copy. The server gives these numbers again, to other builds.
- Builds, accounts, keys and changes of the configuration since the copy are only in `after-0.2.0`. Keep it
  until you need nothing from it. It also has the package caches, so the next builds download their packages again.

## Back up

Back up these:

| What | Why |
| --- | --- |
| `config`, `server.env` | Your configuration and the token. Keep the backup as safe as they are |
| `data/localmason.db`, with `localmason.db-wal` and `localmason.db-shm` if they are there | Builds, accounts and keys |
| `data/logs` | The logs, if you want to keep them |

Stop the server while you copy the database, so that its files fit together: `docker stop localmason`, copy,
`docker start localmason`. Keep the folders `data` and `config` in the backup.

To restore it, rename `before-0.2.0` and `after-0.2.0` if they are there. Put the backup's `data` and `config` into a
new folder with exactly the name `before-0.2.0`, and follow [Go back](#go-back). Start the version that the backup
was made with. Put `server.env` back separately. What [Go back](#go-back) says about accounts and keys applies
to a restored backup too.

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
those in `/mnt/cache/appdata/localmason-dev`. It has its own accounts and keys, and starts with the default password
too: do step 8 for it as well, at `http://SERVER:8091`, or with `docker exec localmason-dev` in place of
`docker exec localmason`. Where step 8 says to remove the container and empty the folder `data`, that means
`localmason-dev` and `/mnt/cache/appdata/localmason-dev/data`, and never those of the real server.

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
`docker image rm localmason:0.1.0`, and the same for other versions and for those of your projects.

If you made a network for builds, remove it with `docker network rm localmason`. If you made a proxy for HTTPS, remove
it with `docker rm -f localmason-https`, and then its network with `docker network rm localmason-web`.
Also delete its certificate from each device that trusts it. On Windows, run `certmgr.msc` and look under "Trusted Root
Certification Authorities" for a name that begins with `Caddy Local Authority`.

Last, delete the folder `/mnt/cache/appdata/localmason` with your configuration, token, accounts, keys, builds
and logs. This cannot be undone. Delete the token on GitHub as well.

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

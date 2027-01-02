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
remove them there, nor with `docker image prune -a`. To delete old ones, see [Clean up](#clean-up).

## 4. Make a network for builds

This step is recommended. The server [keeps builds](#what-builds-can-reach) from each other and from the private
addresses of your home network by itself. A network of their own is a second safeguard, and the only one if you switch
that off: on Docker's default network, `bridge`, builds could then reach each other and your other containers there,
also on ports that you never published. Docker keeps its bridge networks apart. Make one on which containers cannot
reach each other:

```text
docker network create -o com.docker.network.bridge.enable_icc=false localmason
```

If builds can reach each other, the server writes a warning to its log, which begins with
`builds can reach each other`. That needs both `block_home_network = false` and a network without this option.

Unraid by default may remove networks that you made yourself when its Docker service starts. Under Settings,
Docker, set "Preserve user defined networks" to "Yes". You can change that only while the
Docker service is stopped, which stops all your containers.

If the network is missing when a build starts, the build ends in error with Docker's message that it was not
found. It never falls back to another network. Create the network again, restart the server with
`docker restart localmason`, so that it learns the network's new addresses, and send the build again.

### What builds can reach

Builds reach the internet, over IPv4. They reach no private address: not your router or other devices, not this machine
with its web page, shares and SSH, no other container and no other build. Nothing can connect to a build either. They
can still look up names, also those of devices at home. This needs no setting, and your firewall stays as it is.

**Public addresses are not blocked, not even your own.** A build that connects to the public IPv4 address of your home
can reach the ports that your router forwards, and on some routers also the router's own admin page. If this machine or
another device has a public IPv4 address itself, builds can reach it there.

If builds need something at home, such as a database for tests, name its IPv4 address and port in the configuration,
above `[limits]`. This opens it to the builds of all projects:

```text
allow = ["192.0.2.5:5432"]
```

To switch the block off for all builds, set `block_home_network = false` there. They then reach everything that this
machine can reach, also its web page, shares and SSH, and the ports that containers publish. Restart the server after
either change.

For this, each build has one more small container while it runs, such as `localmason-build-7-net`, and for some seconds
a second one, `localmason-build-7-rules`. They come from the server's own image. If the rules cannot be set, the build
ends in error and says why. If it says `cannot tell which image this server runs`, as with a hostname of your own for
the container or the network of another container, set `server_image` to the ID that this prints:

```text
docker inspect -f '{{.Image}}' localmason
```

Then change `server_image` with [each upgrade](#upgrade) too.

### Change a network that you already have

This is for a network that was made without the option above, such as one made for a server without accounts. To see how
yours is set:

```text
docker network inspect -f '{{index .Options "com.docker.network.bridge.enable_icc"}}' localmason
```

`false` means that builds cannot reach each other on it. Then there is nothing to do, if your configuration
says `network = "localmason"`. An empty line or `true` means that they can. To change that, remove the network
and make it again. This works only while no build runs. Stop the server first, so that no build starts meanwhile.
If you use [the package cache](#the-package-cache), its container is on this network too: run
`docker rm -f localmason-packages` after the first command. The server makes it again later.

```text
docker stop localmason
docker network rm localmason
docker network create -o com.docker.network.bridge.enable_icc=false localmason
docker start localmason
```

If `docker network rm` says that the network is in use, a build or the package cache still runs on it. Nothing has
changed then, and the next command fails too. Run the last one, wait until the build has finished, and try again.
Builds that were queued wait, and run afterwards.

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
- `block_home_network` stays `true`, and `allow` stays empty unless builds need something at home: see [what builds can
  reach](#what-builds-can-reach).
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

**With Docker Compose,** [docker-compose.yml](../docker-compose.yml) does the same. Do not change that file: it is in the
folder `source`, which an upgrade deletes. Whatever is your own goes into a second file beside that folder,
`/mnt/cache/appdata/localmason/docker-compose.override.yml`. Make it with this content, which is enough at first:

```yaml
services:
  localmason:
    image: localmason:0.1.0
```

Then run this after steps 1 to 6. Name both files each time, in this order, or your changes do not count:

```text
cd /mnt/cache/appdata/localmason
docker compose -f source/docker-compose.yml -f docker-compose.override.yml up -d --build
```

It builds the image under the name in the second file. It reads the token from `server.env` if that file is there.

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

### Make the container anew

An upgrade, going back, a new token and a folder for files from builds need a new container. What the server stores is
in `data` and `config` and stays. Builds that run go on meanwhile.

**With `docker run`,** remove the old container. Then run the command of step 7 again, with the version that you want in
its last line, and **with every line that you have added or changed**, as Docker keeps none of them. So keep your own
command in a file in `/mnt/cache/appdata/localmason`.

```text
docker stop localmason
docker rm localmason
```

**With Docker Compose,** change `docker-compose.override.yml` if something has to change, and run this. It replaces the
old container:

```text
cd /mnt/cache/appdata/localmason
docker compose -f source/docker-compose.yml -f docker-compose.override.yml up -d
```

Some settings need something of the container too. This shows which of them you have:

```text
grep -E '^ *(artifacts_dir|server_cpus|server_memory|server_image|instance)' /mnt/cache/appdata/localmason/config/localmason.toml
```

| In the configuration | With `docker run` | In `docker-compose.override.yml`, under `localmason:` |
| --- | --- | --- |
| `artifacts_dir` | The line `-v /mnt/user/builds/localmason:/artifacts \`, with [your folder](#files-from-builds) | The same folder under `volumes:` |
| `server_cpus` other than 1 | The same number for `--cpus` | `cpus:` |
| `server_memory` other than `2g` | The same size for `--memory` and `--memory-swap` | `mem_limit:` and `memswap_limit:` |
| `server_image` | Nothing, but it has to be the ID of the image that you start: see [Upgrade](#upgrade) | The same |
| `instance` | The name, port and folders of [that server](#a-second-server-for-development) | The same, with the port as below |

**Another port needs `!override` in the second file,** as Compose otherwise opens both ports, yours and 8090. It also
needs Compose 2.24.4 or later, which `docker compose version` tells:

```yaml
services:
  localmason:
    image: localmason:0.1.0
    ports: !override ["8095:8090"]
```

If you have [a proxy for HTTPS](#https-with-a-proxy), connect its network again afterwards. [The package
cache](#the-package-cache) needs nothing: the server makes its container anew by itself.

Then look at `docker logs localmason`. If a line is missing, the server does not start, and the log names the setting,
such as `artifacts_dir: the folder /artifacts does not exist: is it mounted?`. Nothing is lost then: do the same once
more, with that line.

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
With Compose, see [make the container anew](#make-the-container-anew).

## The page

Open the server's address in a browser, such as `http://server:8090`. It also works on a phone. What is where:

- **Builds** shows what runs, what waits and the recent builds. Open a build for its command, its result and its
  log, which follows the output. "Cancel" stops a build, after a question, and "Download whole log" saves its log as a
  file. "Start again", for a finished build from GitHub, fills in the form for a new one. If a build
  [keeps files](#files-from-builds), "Download the files" gets them in one zip, or the page says why there are none. In
  the list such builds say "has files".
- **New build**, among the builds, starts a command on a branch, tag or commit of the project's GitHub repository.
  "Has it passed?" asks the same as `localmason check`. Files from your PC can only be sent with `localmason run`: for a
  project without a GitHub repository, the form shows the command to copy. "Files to keep" takes the paths of files that
  the build makes and that you want to have, one on each line.
- **Account** has your keys and your password, and "Sign out".
- **Users**, only for admins, has all accounts, and a form for a new one. Open an account to change its role and
  projects, reset its password, disable it, and make, revoke or give away its keys.
- **Storage**, only for admins, shows the package caches with their size, and the images of LocalMason with why one is
  kept. "Clear" and "Delete" ask first. What they do, and what to think of before, is under [Clean up](#clean-up).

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
  address, so somebody who keeps trying can hold up all sign-ins through the proxy. With `block_home_network = false`,
  builds can reach the proxy too and try passwords there, which the server otherwise [refuses](#who-can-sign-in). So
  choose long passwords.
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

Builds [cannot reach the server](#what-builds-can-reach) at a private address, unless you allow it. The server also
looks at where a sign-in comes from, in case they can. Nobody can sign in from the network of builds, so that a build
cannot try passwords. A build that goes through this machine looks to the server like the gateway of the server's own
network, so a sign-in from there is refused too. This also refuses a sign-in from the Docker host itself: use another
PC.

With Docker Desktop and the like, every PC looks like that gateway. A sign-in is then refused with a message
that names `sign_in_from_host`. To allow it, set `sign_in_from_host = true` in the configuration. If the line
is not there yet, add it above `[limits]`. Then restart the server. The price is that all PCs that look like the
gateway share the waits after wrong passwords, and that builds can try passwords if `block_home_network` is `false`. So
replace the default password of `admin` first.

After 5 wrong passwords for one name from one address, the next tries from there have to wait, up to 1 minute
each. Behind [a proxy for HTTPS](#https-with-a-proxy) the server sees only the proxy's address, so it cannot tell
builds from PCs. Builds that can reach the proxy, as with `block_home_network = false`, can then try passwords, and they
share these waits with your PCs.

## The package cache

Each project keeps its own downloads, so two projects that need the same package both download it. The server can keep
one store for all, of what builds download from PyPI, npm and crates.io. It is off until you switch it on, as it needs
disk space. Add this to the configuration, between `[limits]` and the projects, and [restart the
server](#change-the-configuration):

```text
[packages]
enabled = true
limit = "50g"
```

- **A second container,** `localmason-packages`, comes from the server's own image. The server starts it, replaces it
  after an upgrade or a change, and makes a network of the same name for it. Do not stop or change them yourself. If
  the log of the server says `cannot tell which image this server runs`, set `server_image` as
  [above](#what-builds-can-reach).
- **It takes 0.5 CPUs and 512 MB from what builds get.** So builds that just fitted side by side may no longer do so.
  With `total_cpus = 20` and `server_cpus = 1`, two builds with `cpus = 9.5` run at once. With the cache there are
  18.5 CPUs for builds, and the second one waits. Give the project `cpus = 9.25`, and both run again. The same goes
  for memory. If a single project now asks for more than there is, the server does not start and says so.
- **The files** are in `data/packages`, at most as much as `limit` says. What was not used for longest goes first.
- **Builds cannot change what is in it.** They can only ask for packages. A file is stored only if it has the checksum
  that the registry names.
- **Also with `block_home_network = false`,** a build that uses it has the two small containers for its network. Nothing
  can connect to it then, and it uses only IPv4.
- **If it does not work,** builds wait up to a minute for it, and then run without it. Their log says so. To see why,
  run `docker logs localmason-packages`, and look into the log of the server. If it does not work for 5 minutes and no
  running build uses it, the server makes the container anew.
- **Builds know it as** `localmason-package-cache`. Give no container of your own that name.

What changes for a project, and what to do for uv, is in [projects.md](projects.md#the-package-cache).

To switch it off, set `enabled = false` and restart the server. It removes the container and its network once no build
uses them. The files stay until you delete the folder `data/packages`.

## Files from builds

A build can make something that you want to have, such as an app. The server can keep such files for a while after the
build has passed. This is off until you give it a folder for them. That can be on the array, as it may be slow. Here
it is the folder `localmason` in a share with the name `builds`:

1. Make the folder:

   ```text
   mkdir -p /mnt/user/builds/localmason
   ```

2. Add this line to the configuration, above `[limits]`:

   ```text
   artifacts_dir = "/artifacts"
   ```

3. [Make the container anew](#make-the-container-anew) with the folder as one more mount. With `docker run`, that is
   this line after the other `-v` lines:

   ```text
   -v /mnt/user/builds/localmason:/artifacts \
   ```

   With Docker Compose, `docker-compose.override.yml` gets the last two lines of this:

   ```yaml
   services:
     localmason:
       image: localmason:0.1.0
       volumes:
         - /mnt/user/builds/localmason:/artifacts
   ```

**From now on, every new container needs this mount,** also after an upgrade.

The server does not start if the folder is not a mount of its own, cannot be written or does not answer within a
minute, and its log says so. Otherwise the files would fill Docker's own storage. Never use the data folder or a folder
in it.

- **What is kept:** what was asked for when the build was sent, in one zip for each build. Links and special files are
  left out. If a path does not exist, a name has a backslash or a limit is exceeded, nothing is kept, and the build
  says why.
- **The result does not depend on it.** That a build passed is stored before its files are touched. Trouble with the
  folder or a cancel meanwhile costs only the files, and so does a restart of the machine. After a restart of only the
  server they are packed again, twice at most. Packing may take 10 minutes, for two builds at a time. The build shows as
  running until then, but others can already use its CPUs and memory.
- **How long:** 7 days (`artifacts_keep_days`). All zips together may have 20 GB (`artifacts_total`). If a new one needs
  room, the oldest goes first, of the user who has the most. One build may keep 1 GB (`artifact_limit`), before packing.
  `artifacts_total` must be larger than `artifact_limit` by 0.1% and 50 MB, as a zip can be larger than its files.
- **Who can read them:** only the owner of the folder, also over the network, and no build. If that owner is `nobody`,
  as for most folders on Unraid, guests could be meant too. The zips then belong to root, and you get them only through
  LocalMason. To open them in the share, make a user of the share the owner, with
  `chown USER /mnt/user/builds/localmason`. Some network shares have no owners. The server says so once in its log, and
  then the rules of that share decide.
- **What is deleted:** only zips that the server made and knows. Other files in the folder stay. Do not rename the zips.

How to ask for files and get them is in [Files from a build](projects.md#files-from-a-build). At most four downloads run
at once.

To stop keeping files, wait until the last zip has expired, or delete the zips yourself. Then take the line out of the
configuration. Without the folder the server cannot delete them, and the records of their builds stay too.

## Clean up

Package caches and old images take disk space. An admin sees them under **Storage** on [the page](#the-page), and can
clear and delete them there. The same works with commands. This one shows what there is, and why an image is kept:

```text
docker exec localmason localmason-admin storage
```

It measures the caches, which can take a while. These clean up, without a question. Take the ID of an image
from the list:

```text
docker exec localmason localmason-admin storage clear-cache example
docker exec localmason localmason-admin storage clear-packages
docker exec localmason localmason-admin storage delete-image sha256:0000000000000000000000000000000000000000000000000000000000000000
```

- **The package cache of a project** is cleared once no build uses it. A build that runs is never stopped for it. New
  builds of that project wait until then, and those of other projects may pass them. The next build downloads its
  packages again. You can also clear the cache of a project that is no longer in the configuration.
- **By itself** the server clears only one thing: the package cache of a project that no build has used for 60 days
  (`cache_keep_days`, under `[limits]`). After an upgrade from a version that did not note the last use, this counts
  from the first start of the new one.
- **[The package cache of all projects](#the-package-cache)** is cleared once no build uses it. As long as one
  does, new builds run without it.
- **If a disk or folder is mounted** in place of a cache, the server cannot clear it. It says so in its log, and builds
  go on with the cache as it is.
- **Images** are only listed and deleted if they are LocalMason's own, by the label that its Dockerfiles give them or by
  a name that is `localmason` or begins with `localmason-`. An image that also has another name counts as yours, unless
  it is one of the server.
- **An image without any name** counts as LocalMason's if it has that label, and whatever you build `FROM` one of its
  images for builds inherits the label. If a rebuild of such an image of yours takes the name from the old one, the old
  one is listed as well, and can be deleted.
- **These images are kept:** the one that the server runs, the newest other one of the server, as the way back, each one
  that a project in the configuration names, and each one that any container uses, also a stopped one. If a second
  LocalMason server is on the same machine, all are kept, as neither server knows the projects of the other.
- **After a change of the configuration** the command also keeps the images that the running server has loaded, until you
  restart it. And after an upgrade from a version that did not store them, it deletes none before the first start.
- **Before you delete an image for builds,** think of an older configuration that may name it, such as the one in
  `before-0.2.0`: see [Go back](#go-back). And an image that you have just built counts as not needed until a project
  names it and the server was restarted.

LocalMason never touches other images, volumes or Docker's build cache.

## Change the configuration

Edit `config/localmason.toml`, then:

```text
docker restart localmason
docker logs --tail 20 localmason
```

Builds that run go on without the server, and it finds them again. If there is a mistake in the file, the log
says where, and Docker tries again and again until it is corrected.

A new token in `server.env` needs a new container, and so do some settings, which the table there names: [make it
anew](#make-the-container-anew) with the same version, and with the mount for [files from builds](#files-from-builds) if
you have one.

Change `instance` only while no builds run. The server finds its containers by that name: running
builds would end in error, and their containers would stay and go on outside the limits. The container of [the package
cache](#the-package-cache) would stay as well, so switch that off first.

## Upgrade

If your server has no accounts yet, also read [what is new for you](#from-a-server-without-accounts) before you
begin. `docker exec localmason localmason-admin user list` then ends with an error, or prints nothing.

**What changes with this version:** builds no longer reach private addresses, such as your router, this machine or a
database at home. That is so with your existing configuration too. If your builds need such an address, let it through
with `allow`: see [what builds can reach](#what-builds-can-reach). The old server does not know that setting, so add it
only after `DONE` below, before you start the new one.

**If you use Docker Compose,** look first whether your changes are in `docker-compose.override.yml`, outside of `source`,
as [step 7](#7-start-the-server) says. The next commands delete `source`, and with it a `docker-compose.yml` in there that
you have changed. Move each of your changes into the second file now, such as the mount for files from builds. A changed
port [needs `!override` there](#make-the-container-anew). If you have no second file yet, make it now, as in step 7.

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

After `DONE`:

1. If the configuration has `server_image`, put the ID of the new image there, which this prints. With the old one, the
   small containers of each build would still come from the old version:

   ```text
   docker image inspect -f '{{.Id}}' localmason:0.2.0
   ```

2. Start the new version, as in [make the container anew](#make-the-container-anew). The old container is gone already.
   With `docker run`, use your command with `localmason:0.2.0` in its last line. With Docker Compose, put
   `localmason:0.2.0` into the line `image:` of `docker-compose.override.yml`. **If you keep files from builds, the mount
   for `/artifacts` has to be there again,** or the server does not start.
3. If you have [a proxy for HTTPS](#https-with-a-proxy), connect its network again.

Keys, builds and logs are in `data` and stay. Builds that run go on meanwhile.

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

- Containers on the network that you made before can reach each other. The server keeps builds apart by itself. As a
  second safeguard, [change the network](#change-a-network-that-you-already-have) when no build runs.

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

If you use [the package cache](#the-package-cache) and the old version does not have it, also run
`docker rm -f localmason-packages` and `docker network rm localmason-packages`, as nothing else would remove them.

After `DONE`, start the old version, as in [make the container anew](#make-the-container-anew). The new version would
upgrade the restored database again.

- With `docker run`, name the old version in the last line of the command, such as `localmason:0.1.0`.
- With Docker Compose, put the old image into the line `image:` of `docker-compose.override.yml`. For a version without
  accounts that image is `localmason`, if Compose built it. Then run this:

  ```text
  cd /mnt/cache/appdata/localmason
  docker compose -f source/docker-compose.yml -f docker-compose.override.yml up -d --no-build
  ```

- **If the restored configuration has `artifacts_dir`, the mount for `/artifacts` has to be there again,** or the server
  does not start. If it has none, the mount does no harm.
- If you have [a proxy for HTTPS](#https-with-a-proxy), connect its network again.

Then:

- Revoke again the keys that must not work. If the old version has accounts, also disable again those that must not
  work. Do this before you tell anybody that the server is back. `docker exec localmason localmason-admin key list`
  shows the keys.
- Look at `localmason list` before you send anything again. Of the builds that were queued or running when the
  copy was made, those from GitHub may run by themselves, and uploaded files have to be sent again.
- Do not use any build number that you noted since the copy. The server gives these numbers again, to other builds.
- Builds, accounts, keys and changes of the configuration since the copy are only in `after-0.2.0`. Keep it
  until you need nothing from it. It also has the package caches, so the next builds download their packages again.

**[Files from builds](#files-from-builds) that were made since the copy stay in their folder for ever,** as the restored
database does not know them. They also take space on top of `artifacts_total`. Delete them by hand, but not at once: the
folder also has zips that the server still knows. It deletes those itself after 7 days, so what is older than that is
known to nobody. If you have changed `artifacts_keep_days`, now or before, put the largest number in place of 7. Wait
that long and one more day after going back, while the server runs. Then this lists what is left, and deletes nothing:

```text
find /mnt/user/builds/localmason -maxdepth 1 -type f -mtime +7 -regextype posix-extended -regex '.*/\.?localmason-[^/]*-[0-9a-f]{16}\.zip(\.part)?' -print
```

If all of these may go, run it again with `-delete` in place of `-print`. If this server has an `instance`, its zips
begin with that name and not with `localmason`.

## Back up

Back up these:

| What | Why |
| --- | --- |
| `config`, `server.env` | Your configuration and the token. Keep the backup as safe as they are |
| `docker-compose.override.yml`, or the file with your own command | What the container needs, such as its mounts |
| `data/localmason.db`, with `localmason.db-wal` and `localmason.db-shm` if they are there | Builds, accounts and keys |
| `data/logs` | The logs, if you want to keep them |

Stop the server while you copy the database, so that its files fit together: `docker stop localmason`, copy,
`docker start localmason`. Keep the folders `data` and `config` in the backup.

To restore it, rename `before-0.2.0` and `after-0.2.0` if they are there. Put the backup's `data` and `config` into a
new folder with exactly the name `before-0.2.0`, and follow [Go back](#go-back). Start the version that the backup
was made with. Put `server.env`, and `docker-compose.override.yml` or your own command, back separately. What
[Go back](#go-back) says about accounts, keys and files from builds applies to a restored backup too.

Leave out the rest of `data`. `workspaces`, `cache` and `packages` can be very large and change all the time. `scratch`,
`uploads` and `trash` are only for the moment, and `server.lock` is empty. If you use a backup tool for
`appdata`, exclude these folders there, and also in `after-0.2.0/data`, or delete them in that one.

[Files from builds](#files-from-builds) are outside of `data`. They are only kept for some days, so they need no backup.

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
`localmason-dev` and `/mnt/cache/appdata/localmason-dev/data`, and never those of the real server. The same goes for
all commands under [Upgrade](#upgrade) and [Go back](#go-back). Its containers need the same name, port and folders each
time, and the mount if it keeps files from builds. For Docker Compose, this guide has no second server.

The instance name is part of the name and labels of its build containers, such as
`localmason-build-7-1-dev`, and of its zips in the folder for [files](#files-from-builds), so neither
server touches the builds of the other. Never run two servers with the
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

If you used [the package cache](#the-package-cache), remove it with `docker rm -f localmason-packages` and
`docker network rm localmason-packages`.

If you made a network for builds, remove it with `docker network rm localmason`. If you made a proxy for HTTPS, remove
it with `docker rm -f localmason-https`, and then its network with `docker network rm localmason-web`.
Also delete its certificate from each device that trusts it. On Windows, run `certmgr.msc` and look under "Trusted Root
Certification Authorities" for a name that begins with `Caddy Local Authority`.

Last, delete the folder `/mnt/cache/appdata/localmason` with your configuration, token, accounts, keys, builds
and logs, and the folder for [files from builds](#files-from-builds) if you made one. This
cannot be undone. Delete the token on GitHub as well.

## Notes on Unraid

- **Swap.** A build should get no swap beyond its memory. Unraid's kernel cannot limit swap, so this holds only
  because Unraid has none by default. If you add swap, a build can use it on top of its memory limit.
- **Shutdowns.** If the machine or its Docker service shuts down during a build, the build is normally recorded
  as an error with the reason "interrupted by a server restart". But if its command answers the stop signal by
  ending with exit code 0, it can be recorded as passed. If only Docker restarts, it can also be recorded as
  failed. Neither counts: run a build again if the machine or Docker restarted during it.
- **Two small containers for each build** [close off its network](#what-builds-can-reach). They come on top of the
  limits in the configuration: 0.05 CPUs and 32 MB while the build runs, and 0.5 CPUs and 128 MB for some seconds. The
  Docker page shows the first as `localmason-build-7-net`. Do not stop or restart it, or its build loses the network.
- **The package cache,** if you [switch it on](#the-package-cache), shows on the Docker page as
  `localmason-packages`. If you stop it there, the server starts it again.
- **The Docker page.** The container was not made from an Unraid template, so you cannot edit or update it
  there. Starting, stopping and the log work. Once you have stopped it, it stays stopped after a restart of the
  machine until you start it again.

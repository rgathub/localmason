# Users, files from builds, and a web page: design

Three additions to LocalMason, designed together. Decisions marked **(my call)** were
made by the designer and not by the owner.

## Why

- **Users.** Today anybody with a key can see and cancel every build, and only somebody with a shell on the server can
  make a key. People should get their own keys by themselves, and see only what is theirs.
- **Files from builds.** A build makes things that somebody wants to use, such as a web app to run on the PC. Today they
  are deleted with the workspace, so the same work is done again on the PC that LocalMason is meant to relieve.
- **Web page.** Several sessions send builds to one queue. The owner wants to see what runs and what waits, and to step
  in, without a terminal.

## Goals

- Admins manage users. Users make keys for their own PCs and sessions, send builds, and get the files of their builds.
- `run --get PATH` brings files of a passed build back to the same place in the working folder.
- The files are kept on the server for a while, on a Docker mount of their own, which may be a slow array disk.
- A page on the server shows running, queued and recent builds and their logs, and can cancel a build, move one to the
  front, pause the queue, and download files.

## Not goals

- Keeping releases for good, or publishing them.
- Files of failed builds **(my call)**. Their log says what went wrong. This can be added later.
- Changing the settings of projects on the page: they decide what a build may do, and stay in a file on the server.
- Sending uncommitted files from the page. A browser does not know what Git ignores, so it could send secrets.
- Signing up without an admin, sign-in with other services, e-mail, groups, and roles other than the two below.
- Protecting users of one project from each other. They share its package cache, so they have to trust each other.
- Use from the internet. It stays plain HTTP on a trusted network.

## Must not happen

- Trouble with files turns a pass into a fail, or a fail into a pass.
- A build reads or changes the files of another build.
- A user sees or changes anything of another user, or gets the rights of an admin.
- The owner is locked out, or a key that works today stops working because of the upgrade.
- The client overwrites or deletes work of the owner.
- Output of a build runs as code in the owner's browser.

# Part 1: users

## Roles

| | User | Admin |
| --- | --- | --- |
| Send builds | To the projects that an admin allowed | To all projects |
| See, follow and cancel builds, and get their files | Their own | All |
| Make and revoke keys | Their own | Their own, and revoke those of others |
| Move builds to the front, pause the queue | No | Yes |
| Manage users | No | Yes |

- A user sees the place of their builds in the queue and how many are ahead, but not whose or what they are.
- When an admin takes a project away from a user, the user's queued builds of it are cancelled, and its old builds, logs
  and files are hidden from the user until it is allowed again.
- Account and project are checked again at the moment a build is queued, as an upload or GitHub can take a while.
- Builds that run at the same time may belong to different users. So the guide creates the builds' network with traffic
  between containers turned off, and the server warns at its start if it is on.
- Another user's build answers 404, just as one that does not exist. This is true for its log, files and events too.
- Allowing projects for each user is **my call**. A build can read all code, settings and cached packages of its
  project, also of a private repository, so sending builds to a project is the same as reading it.

## Keys and sign-ins

There are two ways in, and they have different rights:

- **A key** is for the client on one PC or for one session. It has the rights of a *user*, also if it belongs to an
  admin: it sends builds to the projects of its owner, and sees its owner's builds **(my call)**. So a Claude session
  with an admin's key cannot pause the queue, see the builds of others or manage users. A key cannot make keys.
- **A sign-in** on the page, with name and password, has the full rights of the account.

A user can have up to 50 keys, each with a name such as `main-pc`. Two users can use the same name. It shows in the
builds sent with it. The page shows a new key once. It lists each key's name, when it was made and when it was last
used, to the day.

## Accounts

- An admin makes an account with a name and a role, and gets a one-time password to pass on. The user must choose a new
  one at the first sign-in, and can do nothing else on the page before. Resetting a forgotten password works the same
  way, and ends all sign-ins of the account. Neither affects its keys.
- A password has at least 12 characters, and no other rules. Only a salted scrypt hash of it is stored.
- A sign-in ends after 12 hours, or after 30 days with "Remember on this device". It ends at once by signing out, by a
  new password (which gives the one who set it a new sign-in), and when the account is disabled. Only a hash of its
  token is stored.
- After 5 wrong passwords for one name from one address, the next tries from there wait, up to 1 minute each. So nobody
  can lock out the owner from another device. Builds cannot sign in: the server refuses it from the builds' network, and
  from its own gateway, as which it sees a build that comes through the Docker host. A setting allows the gateway, for
  systems where every PC looks like it. At most 2 passwords are checked at the same time, as each check needs memory.
  The answer does not tell whether the name exists.
- Accounts are disabled, not deleted, so that old builds keep their owner. Then its keys and sign-ins stop working at
  once, its queued builds are cancelled, and its running ones finish. An admin can enable it again.
- The last enabled admin cannot be disabled or become a user.
- Role, projects and being disabled are read again for each request, and every few seconds for an open WebSocket.

## The first admin, and the upgrade

A server without any account makes one when it starts: the admin `admin` with the password `localmason`. As everybody
knows that password, a sign-in with it can do nothing but choose another one, and the log warns at each start until that
is done. (Decided by the owner on 2027-01-01. Until the password is changed, anybody on the network can take the account
over.) `localmason-admin user create NAME --admin`, run in the server container, makes further admins and prints a
one-time password. The same command is the way back in whatever happened on the page: `user reset`, `user enable`, `user
disable`, `user role`, `user projects` and `user list`. `key create`, `key list` and `key
revoke` get `--user NAME`. Once there is an admin, `key create` needs it, so that no key is without an owner.

Keys and builds from before the upgrade have no owner. Until there is an admin, those keys work with builds as they do
today. The first admin then gets all of them. So PCs and sessions go on with the key they have, and it stays valid
without anything to change on them. From then on it has the rights of a key, as above. A key that is really another
person's can be given to them with `localmason-admin key give NAME --user NAME`, with the builds that it sent.

## What changes for passes

`check` finds the owner's passes only, as another user's result could not be looked at. Repeating a request ID of
another user is refused without saying anything about that build.

## API

| Request | Who | Purpose |
| --- | --- | --- |
| `POST /session`, `DELETE /session`, `GET /session` | Anyone, signed in, either | Sign in, sign out, who am I and what may I do |
| `POST /session/password` | Signed in | Change the password. Needs the old one |
| `GET`, `POST /keys`, `DELETE /keys/{id}` | Signed in | One's own keys |
| `GET`, `POST /users`, `PATCH /users/{name}`, `POST /users/{name}/reset` | Admin, signed in | Accounts, roles, projects |
| `GET /users/{name}/keys`, `DELETE /users/{name}/keys/{id}` | Admin, signed in | Keys of others |

`GET /builds` and `GET /queue` give a user, and any key, only what the table of roles allows: their own builds, whether
the queue is paused, and no names of others.

The rules live in one place that each request passes, with a table of who may do what. A new address without an entry in
it is refused. Each change of an account or key over the API is in the server's log, with who did it, and never with a
secret. Changes by `localmason-admin` are not: they take a shell on the server.

# Part 2: files from builds

## Use

```text
localmason run --project example --files . --get src/app/static -- python tools/test.py
localmason get 42
localmason get 42 --to some/folder
```

- `--get PATH` can be given up to 20 times. A path is a file or folder, relative to the root of the repository. It may
  not be absolute, contain `..`, or be the root itself. There are no patterns such as `*` **(my call)**.
- After a pass, `run` downloads the files and puts them at the same paths. `get` does the same later, for as long as the
  server has them. With `--to`, they go into that folder instead, which needs no Git repository. It must be new or
  empty.
- With `--detach`, the files are only kept on the server.
- The client notes inside the `.git` folder which builds were sent from there. Without `--to`, `get` works only in the
  working folder that sent the build. So the files of one project cannot land in another. `run --github` with `--get`
  needs `--to`, as it has no working folder.
- A request without `--get` is the same as today, so a new client still works with an older server, and a request that
  is repeated after the upgrade is still recognized.

### What the client may replace

It replaces a requested path as a whole, so that no stale files of an earlier build stay. It does so only if the path is
missing, or holds exactly what an earlier `get` put there. The client keeps a list of those files and their checksums in
the `.git` folder.

- If it holds anything else that Git ignores, such as a local build, a database or an `.env`, nothing is changed. The
  client names one such file and suggests `--to`, or `--replace`, which allows it **(my call)**.
- If it holds a tracked file, or an untracked one that Git does not ignore, `--replace` does not help either.
- `run` checks this before it sends the build, and again before it replaces anything.
- Files are unpacked inside the `.git` folder, which no snapshot includes, and then renamed into place. A lost
  connection leaves the old files. If `.git` is on another drive, the client says so and asks for `--to`.
- A path that goes through a link is refused.

### Exit codes

`run --get` and `get` return 0 only when the files are in place. A new reserved code, **125**, means that the build
passed but its files could not be brought back. The last line says so: `Build 42 passed, but its files were not fetched:
...`. A build that did not pass returns what it returns today.

## On the server

### Collecting

1. The build's command ends with code 0, within its time and limits. The server stores at once that the command passed.
   **From then on nothing can change that result**: no limit, no restart, no reboot of the machine and no cancelling.
2. The container is removed, and the build gives back its share of CPU and memory, so that a slow disk holds up nobody.
3. The worker packs the requested paths into one zip. The build still shows as `running`, with the message "collecting
   files". This may take 10 minutes at most **(my call)**. Cancelling ends only the collecting.
4. The zip is written to the artifacts folder under a temporary name, flushed, and renamed. Its size, number of files
   and SHA-256 are stored with the build.
5. The build ends as `passed`.

If a path does not exist, a limit is exceeded, the time is up, or writing fails, the build still ends as `passed`. It
then has a reason for the missing files and no zip: it is all requested paths or nothing **(my call)**.

If the server restarts meanwhile, it finds the stored pass and collects again from the workspace. Writing to a network
share can hang without an error, so it happens in a thread that the build does not wait for after its time is up.

The server reads the workspace as root, and builds write there as they like. So it opens every folder and file without
following links, as `workspace.py` does. Links and special files are left out, and the client is told how many.

### Where

- The configuration gets `artifacts_dir`, such as `"/artifacts"`. Without it, the feature is off, and `--get` is refused
  when the build is submitted. Existing configurations stay valid.
- It is a mount of its own in the server container, and no build ever gets it. The server refuses to start if
  `artifacts_dir` is set and is not a mount point. Otherwise, a forgotten mount would fill Docker's own storage.
- The folder may be on a network share that guests can read. So files get mode 600 and the owner of the folder **(my
  call)**. If that owner is a user of the share, they can open the files, while guests and builds cannot. If it is
  `nobody`, which is also the guest on Unraid, the files belong to root instead and are only available through
  LocalMason.
- A zip is named `INSTANCE-PROJECT-ID-RANDOM.zip`, so that neither a second server nor a restored older database can
  take one build's files for another's. The name is stored with the build.
- The server deletes only zips that its database knows, and its own temporary files. Anything else in the folder is left
  alone. A zip is always deleted before its build is forgotten.

### Limits

All in `[limits]`, and all **(my call)**:

| Setting | Default | Meaning |
| --- | --- | --- |
| `artifact_limit` | `"1g"` | The files of one build, before packing |
| `artifacts_total` | `"20g"` | All zips together. The oldest are deleted to make room, before a new one is written, first those of the user who has the most |
| `artifacts_keep_days` | `7` | Then a zip is deleted. Its build and log stay for `keep_days` |

One build can have at most 50,000 files.

### API

- `POST /builds` takes an optional `artifacts` list. An older server refuses a request with it, as it does any unknown
  field, and the client then says that the server needs an update.
- Build answers get `artifacts` (size, number of files, left-out links, SHA-256, when it will be deleted) or `null`, and
  `artifacts_reason` when files were asked for and are not there.
- `POST /builds/{id}/artifacts/link` gives an address for one download of that zip, valid for 60 seconds. It is for the
  page: a browser cannot send the key with a download, and a large zip does not fit in a page's memory.
- `GET /builds/{id}/artifacts` returns the zip, with its length. 404 if there is none, or 410 if it was deleted. At most
  four downloads run at once.

The client checks the length and the SHA-256 and the names in the zip before it replaces anything. A download that
breaks off is tried again from the start, up to three times.

`check` is unchanged: a pass is a pass with or without files.

# Part 3: the web page

## What it shows

```text
LocalMason            6.5 of 13 CPUs · 15 of 30 GB · 1.4 TB free     [Pause queue]

RUNNING
 #42  example  python tools/test.py server    01:12  main-pc         [Cancel]
QUEUE
 #43  example  python tools/test.py browser   waiting for 1 build    [Move to front] [Cancel]
RECENT                          user: all   project: all   result: all
 #41  example  passed   4 min 22 s                                   [Files]
```

- This is what an admin sees. A user sees only their own builds, and no buttons for the queue.
- **New build**: project, branch, tag or commit on GitHub, and the command. Next to it, "Has it passed?" asks the same
  as `localmason check`.
- **Account**: change one's password, which needs the old one, and sign out. The first sign-in with a one-time or the
  default password shows only the form for a new password.
- **Keys**: one's own keys, with "New key" and "Revoke". A new key is shown with the two lines that set up the client.
- **Users**, for admins: accounts with role, projects and keys, and making, changing, resetting, disabling and enabling
  them. An admin can also make a key for somebody, revoke one, and give one to another account.
- A build opens in a view of its own: command, source, times, step, result and reason, and the log, which follows the
  output while it runs. A link with the build's number opens it directly.
- The log starts with its last 256 KB, and "Download whole log" saves all of it as a text file, as it can have 200 MB.
  Colour codes are removed.
- It works on a phone, with a keyboard and with a screen reader, and follows the system's light or dark setting.
- Recent builds are the last 50, with a filter for project and result, and "Show more" up to 200.

### Every command, and where it is on the page

The owner asked on 2027-01-01 for user management and, where possible, everything that the commands can do.

| Command | On the page |
| --- | --- |
| `run --github`, `--detach` | New build |
| `run --files`, with `--tracked-only`, `--exclude`, `--allow-secret` | Not possible, see "Not goals". The page shows the command to copy |
| `check` | "Has it passed?", for a project with a GitHub repository and a commit that is on GitHub |
| `status`, `watch`, `logs`, `cancel`, `list` | The list of builds and the view of one build |
| `--json` | Nothing: it is for programs |
| `localmason-admin user create`, `list`, `reset`, `enable`, `disable`, `role`, `projects` | Users |
| `localmason-admin key create`, `list`, `revoke`, `give` | Keys, and Users for those of others |

## What it can do

- **Cancel** a running or queued build, after a question.
- **Move to front**, for admins, puts a queued build before all others that wait. It does not stop a running one. It is
  the only exception to the order of arrival.
- **Pause queue**, for admins, lets running builds finish and starts no others. New builds can still be sent. The pause
  survives a restart. Waiting builds say "the queue is paused", so that a session knows why it waits. The page shows who
  paused it and since when.
- **Files** downloads the zip of a build, always as a file and never shown in the browser.

The client gets no commands for moving and pausing **(my call)**, so that an AI session does not take them up by itself.
The server refuses both for a key, whoever owns it.

## Signing in

The page asks for name and password, and gets a token for this browser. It sends the token in the `Authorization`
header, as the client does with its key, and looks for news every 2 seconds, or every 10 seconds when there is nothing
running or queued. It stops while its tab is hidden.

- This needs no cookies **(my call)**. Another website cannot use the sign-in, because a browser never adds the header
  by itself. WebSockets cannot send the header from a browser, so the page does not use them.
- The token stays in the tab until it is closed. With "Remember on this device" it stays in the browser until "Sign
  out".
- A sign-in that ended leads back to this form.
- Names, passwords and keys travel unencrypted in the home network, as keys do today. The page and the guide say so, and
  advise a password that is used nowhere else. The guide shows how to put HTTPS in front for those who want it.

## Safety

- Commands, logs, names and reasons are text from builds. They are only ever inserted as text, never as HTML.
- The page's answers have a strict Content-Security-Policy: scripts, styles and connections from the server itself only,
  no inline scripts, and no framing by other sites. Nothing is loaded from the internet.
- The page comes over plain HTTP, where browsers turn off some functions, such as writing to the clipboard and
  `crypto.randomUUID`. It works without them.
- Only `GET /` and the page's own fixed files and the sign-in are served without a key, and they hold no data. A
  download address works once, for one zip. All else needs a key or a sign-in, and unknown paths still answer 401
  without one.

## How it is made

Plain HTML, CSS and JavaScript modules in `src/localmason/server/page/`, without a framework or a build step **(my
call)**. It is a small page, the image needs no Node, and there are no packages to keep up to date.

### API

| Request | Purpose |
| --- | --- |
| `GET /queue` | Paused or not, by whom and since when. CPUs and memory in use and in all. Free disk space. The server's version |
| `POST /queue/pause`, `POST /queue/resume` | Both can be repeated without harm |
| `POST /builds/{id}/first` | Move a queued build to the front. 409 if it is no longer queued |
| `GET /projects` | The projects that the caller may use, each with its GitHub repository |
| `GET /passes` with `ref` | In place of a tree or a commit: the server asks GitHub for the files of a branch, tag or commit |
| `POST /users/{name}/keys` | Admins only: make a key for an account |
| `POST /users/{name}/keys/{id}/give` | Admins only: give a key, with the builds sent with it, to another account |

CPUs, memory, disk space and who paused the queue are for admins only.

`GET /queue` also has all running and waiting builds in order, and `GET /builds` gets a filter for finished ones, so
that a long queue does not push out the recent builds. The queue is ordered by a new rank and then by number, and
`position` follows that order. The start of each build and each of these actions are in the server's own log, with the
name of the user. The page's regular requests are logged only when they fail, so that they do not push those lines out.

# Both

## Database

New columns and tables for users and sign-ins are added to an existing database, and the table of keys is rebuilt with
the same hashes, as a name is no longer unique there, when the server starts. An older server cannot be relied on to
read it afterwards, so the upgrade guide's copy of the data folder is the way back.

## Setting it up

`docs/unraid.md` gets steps for the first admin and for the artifacts folder and its mount, and a part about the page.
`docker-compose.yml` gets the mount. The upgrade recreates the server container, which the guide already
describes. Queued builds stay, and running ones go on.

The three parts are built and merged in this order: users, page, files (the owner moved the page forward on
2027-01-01). Each works without the next. The page gets its "Files" buttons together with the files.

## Tests

- **Users:** every address with no key, a wrong one, a key, a user, another user and an admin, from the same table as
  the rules. Disabled accounts with open connections, the last admin, one-time passwords, many wrong passwords, and two
  admins changing the same account. Disabling an account or taking away a project while an upload is under way. Two
  builds that try to reach each other. A database from before accounts with keys, queued and running builds.
- **Files:** missing path, limits, links out of the workspace, a folder that is swapped for a link while it is read, a
  full disk, a lost mount, a share that hangs, a restart or reboot while collecting, and cancelling meanwhile. In each,
  the build's result is right.
- **Client:** tracked, untracked and ignored files at the destination, `get` in another project's folder, an older
  server, a broken download, a wrong checksum, harmful names in the zip, and Windows with a file that is in use.
- **Queue:** moving, pausing, restarting while paused, and that order and positions agree.
- **Page:** in a real browser against a real server: sign in, watch, cancel, move, pause, download, a revoked key, and a
  build whose output contains HTML and scripts. CI runs them on Linux. Playwright is a tool for tests only.
- **Trial:** on the owner's server, PanelGlide's web app is built there, fetched with `--get`, and runs on the PC.

## Approaches considered

| Question | Chosen | Instead of |
| --- | --- | --- |
| How people sign in | Name and password, kept by LocalMason | A key as the sign-in: then a lost key could make more keys. Another service: more to install |
| What an admin's key can do | The same as a user's | Everything: simpler, but then each AI session could manage the server |
| Where files live | A mount of its own, on an existing share | The data folder on the cache drive: faster, but the owner wants them on the array |
| How they travel | One zip per build over the API | Reading the share from the PC: needs its password on each PC, and no check of the content |
| Who serves the page | The LocalMason server | A container of its own: one more thing to install and update |
| How the page stays current | Asking every 2 seconds | WebSockets: these need cookies or keys in addresses |

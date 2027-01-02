# Security policy

## Supported versions

Security fixes go into the latest release and `main`. Please update before reporting.

## Reporting a vulnerability

Please don't report security problems in a public issue. Use GitHub's private
vulnerability reporting instead:
[report a vulnerability](https://github.com/rgathub/localmason/security/advisories/new).

Include what you found, how to reproduce it, and what an attacker could do with
it. You'll get a reply as soon as possible, and we'll agree on a disclosure date
once a fix is ready.

## Scope

LocalMason is meant for a trusted home or office network, and for code that you
trust. It speaks plain HTTP. Don't expose it to the internet. Within that, these
are in scope:

- using the API without a valid key or sign-in, or with one that was revoked or ended, or of a disabled account;
- a user or a key that sees or cancels another user's build, or reads its log, through the API;
- a user or a key that fetches files of another user's build, or an address for a
  download that works more than once or after its time;
- a user or a key that sends builds to a project that it is not allowed;
- a user or a key that does what only an admin, or only a sign-in, may do;
- a build that signs in, other than through a proxy or where `sign_in_from_host`
  allows the gateway;
- a client or a build that gets Docker's socket, a mount, a privilege, an image
  or a limit that the configuration does not give it;
- a build that reads the keys, the GitHub token, or the files and logs of other
  builds from the server's data folder;
- a command, log, name or other text that runs as a script in the web page, or makes
  it load something from elsewhere;
- another website that uses somebody's sign-in on the web page;
- uploaded files that are written outside the build's workspace;
- files from a build that make the client write, replace or delete anything outside
  the paths that were asked for, or the folder given with `--to`;
- a build that changes what the package cache of all projects gives to other builds;
- a server that touches containers other than its own;
- a password, key, sign-in or the GitHub token in a log, an error message or a build;
- a build recorded as passed that did not pass, other than in the shutdown case
  that the README describes.

## What users are protected from, and what not

Accounts keep users of one server apart in the API: each sees and cancels only
their own builds, and sends builds only to the projects that an admin allowed.
They do not make it safe to share a project, or the server, with somebody you do
not trust:

- The builds of one project share its package cache, also those of different
  users. One user's build can leave something there that changes another user's
  build, or reads its files.
- A build can read all that its project gives it, such as the code of a private
  repository and the variables in `env`.
- Builds can reach the internet. They cannot reach each other or private addresses,
  but for those in `allow`. Public addresses are open to them, also [your
  own](docs/unraid.md#what-builds-can-reach). With `block_home_network = false` they
  reach your whole network, and also each other unless their network is made as [the
  guide](docs/unraid.md#4-make-a-network-for-builds) says.
- All users share one queue and the machine's limits, so one can make the others
  wait.
- A new server has the admin `admin` with the password `localmason`. Until that is
  changed, whoever can reach the server can take the account over. A new password
  does not remove the accounts and keys that they made, so look at both lists.
- Passwords and keys travel unencrypted, so whoever can read the network traffic
  can use them.
- Whoever can use Docker on the server can see and change everything.

## The web page

- It comes over plain HTTP, like all else. Whoever can read the network traffic can
  read names, passwords, keys and sign-ins, and whoever can change it can change the
  page itself. Use a password that you use nowhere else. The guide shows how to put
  [HTTPS in front](docs/unraid.md#https-with-a-proxy), and what that changes.
- After signing in, the browser keeps a token, and no cookie. It is gone when the tab
  is closed, or with "Remember on this device" stays until you sign out. It is valid
  for 12 hours, or for 30 days if remembered. Whoever can use that browser meanwhile,
  or read its storage, has the rights of the account. Signing out ends the token on
  the server too, and a new password ends all others of the account.
- The files of the page can be read without a key and hold no data. Their
  Content-Security-Policy allows only scripts, styles, images and connections of the
  server itself, and nothing inline. No other site can show the page in a frame. What
  comes from builds is shown as text only.
- Builds cannot reach the page at a private address, unless `allow` names it or
  `block_home_network` is false. If they reach it, nobody can sign in from the
  network of builds, with two exceptions. With `sign_in_from_host = true`, builds
  that come through the Docker host can try passwords. Behind a proxy the server
  cannot tell who is a build, so they can too.

Known limits, which the README lists under *Risks that you accept*, and the ones
above are not vulnerabilities.

Bugs in Docker, Git or other dependencies should be reported to those projects.
Let us know too if LocalMason needs an updated version.

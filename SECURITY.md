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

- using the API without a valid key, or with a revoked one;
- a client or a build that gets Docker's socket, a mount, a privilege, an image
  or a limit that the configuration does not give it;
- a build that reads the keys, the GitHub token, or the files and logs of other
  builds from the server's data folder;
- uploaded files that are written outside the build's workspace;
- a server that touches containers other than its own;
- a key or the GitHub token in a log, an error message or a build;
- a build recorded as passed that did not pass, other than in the shutdown case
  that the README describes.

Known limits, which the README lists under *Risks that you accept*, are not
vulnerabilities: every key can do everything, builds can reach the network, and
builds of one project share a package cache.

Bugs in Docker, Git or other dependencies should be reported to those projects.
Let us know too if LocalMason needs an updated version.

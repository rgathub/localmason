# Changelog

## [Unreleased]

Nothing has been released yet. If you built the server yourself before it had accounts, "Upgrade" in `docs/unraid.md`
says what is new for you.

- A server in one Docker container that queues builds and runs each step in a container of its own, with
  limits on processors, memory, time and disk use for each build and for all together.
- Builds from uploaded files, uncommitted changes included, or from a commit on GitHub.
- An HTTP API with named keys, and a WebSocket for progress and live output.
- Accounts for users and admins: each key belongs to one, and sends builds only to allowed projects and sees only
  its owner's builds. Keys from a server without accounts go on working, and the first admin gets them.
- A new server starts with the admin `admin` and the password `localmason`, which has to be changed at the first
  sign-in. Until then the server warns in its log.
- A web page on the server to sign in, change the password, and make and revoke one's own keys.
- On the page one can watch the queue and the builds with their logs, cancel builds, start them from GitHub and ask
  whether a branch, tag or commit has passed. Admins can pause the queue and move a waiting build to its front there.
- Signed-in admins can pause the queue, also over a restart, and move a waiting build to its front, over the API.
- Signed-in admins can make keys for others and give a key to another account, over the API.
- Over the API one can ask whether a branch, tag or commit on GitHub has passed, also if its files were uploaded.
- The guide makes the network of builds so that builds cannot reach each other, and the server warns if they can.
- A command-line client, `localmason`, also installed as `lmason`: `run`, `status`, `watch`, `logs`, `cancel`,
  `list` and `check`, which tells whether exactly the files of a commit have passed.
- Images for Java and PanelGlide builds, and examples for Python, Node and Java projects.

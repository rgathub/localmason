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
- A web page at the server's address, also for a phone. Watch and cancel builds, read and save their logs, start
  builds from GitHub, ask whether something has passed, change your password, and make and revoke your keys.
- Admins can manage accounts and everybody's keys on the page. They can also pause the queue, also over a restart, and
  move a waiting build to its front. The API can do all that the page does.
- The database changes when this version first starts, and an older server cannot use it afterwards. Keep a copy from
  before, as "Upgrade" in `docs/unraid.md` says.
- Over the API one can ask whether a branch, tag or commit on GitHub has passed, also if its files were uploaded.
- The guide makes the network of builds so that builds cannot reach each other, and the server warns if they can.
- A command-line client, `localmason`, also installed as `lmason`: `run`, `status`, `watch`, `logs`, `cancel`,
  `list` and `check`, which tells whether exactly the files of a commit have passed.
- Images for Java and PanelGlide builds, and examples for Python, Node and Java projects.

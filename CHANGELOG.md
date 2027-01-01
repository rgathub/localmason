# Changelog

## [Unreleased]

The first release. Version 0.1.0 was never released, but some people built it themselves: for them, "Upgrade" in
`docs/unraid.md` says what is new.

- A server in one Docker container that queues builds and runs each step in a container of its own, with
  limits on processors, memory, time and disk use for each build and for all together.
- Builds from uploaded files, uncommitted changes included, or from a commit on GitHub.
- An HTTP API with named keys, and a WebSocket for progress and live output.
- Accounts for users and admins: each key belongs to one, and sends builds only to allowed projects and sees only
  its owner's builds. After an upgrade from 0.1.0, its keys go on working, and the first admin gets them.
- A new server starts with the admin `admin` and the password `localmason`, which has to be changed at the first
  sign-in. Until then the server warns in its log.
- The guide makes the network of builds so that builds cannot reach each other, and the server warns if they can.
- A command-line client, `localmason`, also installed as `lmason`: `run`, `status`, `watch`, `logs`, `cancel`,
  `list` and `check`, which tells whether exactly the files of a commit have passed.
- Images for Java and PanelGlide builds, and examples for Python, Node and Java projects.

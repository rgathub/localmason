# Instructions for Claude Code

Copy the text below into a `CLAUDE.md`. Replace `example` with the name of your project on the server, and
the test command with your own.

---

## Test runs on LocalMason

LocalMason is a build server on the local network. Use it for long or heavy test runs and builds during
development, so that they do not slow this PC down. Run short checks here. It needs `LOCALMASON_URL` and
`LOCALMASON_KEY` in the environment: never print the key.

```text
localmason run --project example --files . -- python -m pytest
localmason run --project example --files . --get dist/app -- python tools/build.py
localmason get 42
localmason status 42
localmason watch 42
localmason logs 42
localmason cancel 42
localmason list --project example
localmason check HEAD --project example -- python -m pytest
```

- The key belongs to an account on the server. `list`, `check`, `status`, `get`, `watch`, `logs` and `cancel` know
  only the builds of that account: the build of another user is like one that does not exist.
- `run --files .` sends the whole Git repository with its uncommitted changes, and waits for the result.
- A build can wait in a queue and then take longer than your own time limit for a command, so start `run`
  in the background. If the client is stopped, the build goes on: follow it with `watch`, and do not send
  it again.
- If it waits because `the queue is paused`, a person has paused the queue on purpose. Keep waiting, or ask the user.
  Do not send the build again: it keeps its place and starts once the queue goes on.
- `--get PATH`, from the root of the repository, brings back a file or folder that the build made, if it passes. Use
  it instead of making the same thing here once more. `localmason get 42` fetches the files later, for a build that
  was sent from this working folder with `--get`. With `--detach` they are not fetched, so use `get`.
- If the client refuses to replace a path, it names a file there that is not from an earlier build. Use
  `--to some/new/folder` instead. Do not use `--replace`, which deletes what is there, unless the user says so.
- The command after `--` runs without a shell. For shell features use `-- sh -c "..."`.
- Git Bash on Windows rewrites arguments that begin with `/`, such as `/work/venv/bin/python`. Put
  `MSYS_NO_PATHCONV=1` before the command to prevent that.

**Read the exit code together with the last line of the output.** Only exit code 0 with the last line
`Build N passed` is a pass.

- `Build N failed: exit code ...` and nothing after the number, with `Step: the command` above it: the
  command itself failed. Only this can be a result of the code, and not if the log shows that it failed for a
  reason outside the code, such as the network. `localmason logs N` prints the whole log. Exit code 137 means
  that the command was killed, and can also be memory that ran out, which Docker rarely fails to tell.
- Any other failure may have nothing to do with the code: "disk limit", which another build of the project can
  cause too, "out of memory", or `Step: setup command ...`, such as a download that failed. Read the reason and
  the log first. Change no code for a network or limit problem. If it happens again, tell the user.
- 120: trouble with the server, or the build could not be run. It says nothing about the code, so do not
  change code because of it. If the last line is `Build N ended in error`, read its reason, which may ask you
  to send the build again. If the connection was lost, use `localmason watch N`. If no build number was printed,
  see `localmason list` before you send it again. If it happens again, tell the user.
- 121: timed out. 122: cancelled. 123: wrong usage, settings or key: read the message. If it says that there is no
  such project or that you may not use it, check the name, then tell the user: an admin has to add or allow it.
- 124, only from `status` and `get`: not finished yet, which is neither a pass nor a failure. Use `watch`.
- 125, with the last line `Build N passed, but its files were not fetched: ...`: the command passed, and only its files
  are missing. Do not send the build again for a problem with this folder or the network: read the reason, and use
  `localmason get N`, with `--to` if need be. If the server has no files of the build, read why before you send it
  again.
- 130 or 143: the client was stopped, and a build that was sent goes on. Use `localmason watch N`. If no build
  number was printed, see `localmason list` first.
- If the machine or Docker restarted during a build, neither a pass nor a failure counts: run it again.

**Stray files.** Untracked files that Git does not ignore are sent as well, and the client lists them. They
can change the result, and they change the fingerprint, so that `check` does not find the pass after the
commit. Leave them out with `--exclude NAME`, or all of them with `--tracked-only`. If a new file belongs to
your change, send it.

If the client refuses a file that looks like a secret, leave it out with `--exclude`. Do not use
`--allow-secret` unless the user says so.

**Before a push to GitHub,** a pass here counts as the test run if `localmason check HEAD` finds it, with the same
project and command, for every command of the full test suite. Otherwise run the tests again after the commit.
Tests that LocalMason cannot run, such as those that need Windows, still run on this PC. Sending code to LocalMason
is not a push.

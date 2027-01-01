# LocalMason: trial on Unraid

Done on 2026-12-31 (already 2027-01-01 in UTC) with a second server for development on the Unraid machine that
LocalMason is meant for. The server ran commit 30edcaf. Docker's storage is on a slow array disk there, by the
owner's choice, so all times include it.

**Result: seven of the eight acceptance checks are met. Check 1 is partly met**, as PanelGlide's server tests have
not passed completely yet.

## Acceptance checks

| # | Check | Result | Evidence |
| --- | --- | --- | --- |
| 1 | PanelGlide's tests pass from both sources, with the count of a known good run | **Partly met** | The counts are the same as on GitHub's CI. Browser tests pass from both sources. Server tests fail from both: see below |
| 2 | A failing test is reported with its details | Met | The `AssertionError`, the step and exit code 1 were shown |
| 3 | `check` finds the pass of uncommitted files after the commit | Met | `check HEAD` gave 0 after the commit, and 1 after one more byte |
| 4 | Two builds run, the third waits, all within 14 CPUs and 32 GB | Met | The third waited. In 7 samples under full load, the server and two builds used at most 13.1 CPUs and 26.2 GiB |
| 5 | The server restarts during a build and the result is right | Met | `docker restart` during two builds: exit codes 0 and 7 as they should be, all 25 lines of each log, and the client connected again |
| 6 | A build sees no Docker socket, token, key or Unraid folder | Met | Only `/work` and `/cache` were mounted. Read-only root, user 64000:64000, no capabilities, no names of keys or tokens among the variables |
| 7 | The other containers keep running | Met | LocalMason stopped or restarted none. One temporary container of another project went away during the trial: that project's own session removed it |
| 8 | A Java project builds with Maven, the second time from the cache | Met | No change to the server was needed. A later build passed with Maven offline, from the cache only |

## Check 1 in detail

PanelGlide 2.1.3, commit f820a541ee, with the same files from both sources. Two builds always ran side by side.

| Tests | GitHub's CI | From GitHub | From uploaded files |
| --- | --- | --- | --- |
| Server (1918) | 1918 passed | 1916 passed, **2 failed** | 1917 passed, **1 failed** |
| Browser (720) | 717 passed, 3 skipped | 717 passed, 3 skipped | 717 passed, 3 skipped |

Both faults are in PanelGlide's tests, not in LocalMason:

- `test_the_highest_of_a_year` takes 732 days for two calendar years, which is wrong around New Year. It failed in
  both builds.
- `test_the_check_up_tells_an_admin_what_they_read_themselves` fails now and then. Times in a ZIP file have steps of
  2 seconds, so two files that should be equal can differ. Made 2.1 seconds apart, they failed 3 times out of 3.
  With a fixed time, they failed 0 times out of 30.

The server tests have to be repeated when PanelGlide's tests are corrected or the date has passed. Until they pass
once, this check stays partly met. The second fault can come back at any date until it is corrected.

## Timings

| Build | Time |
| --- | --- |
| PanelGlide server tests, from GitHub / from files | 4:06 / 3:06 |
| PanelGlide browser tests, from GitHub / from files | 4:14 / 5:19 |
| Java example, first / second build | 21 s (14 s of it on the server) / 17 s |
| Java example, Maven offline | 8 s on the server |

PanelGlide reached its tests after about 1 minute, with five setup commands. In an earlier measurement, a container
that does nothing took 5 to 15 seconds on this disk.

The images have 84 MB (server), 404 MB (Java) and 1.37 GB (PanelGlide).

## Also tried

- The tests that need Docker: 9 of 9 passed, last at commit 2a765d0. The server's code has not changed since.
- Upgrade and "Go back" of the [Unraid guide](../../unraid.md), each run twice. The first runs worked, and the second
  ones stopped without a change. Afterwards the old builds, a log and the key were there as before.

## Not checked

- PanelGlide's server tests without a failure: see check 1.
- That a real GitHub token stays out of builds. None was set, so only the names of the variables were checked.
- Times against the owner's PC. They were not measured.

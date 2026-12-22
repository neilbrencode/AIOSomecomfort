# Self-hosted honeywell override

`honeywell/` is Home Assistant 2026.12.2's built-in `honeywell` integration,
copied from the `ghcr.io/home-assistant/home-assistant:2026.12.2` image (commit
6e4fc81 has it unchanged), with these changes:

- `manifest.json` adds `version` (`0.0.39+builde`) and requires
  `AIOSomecomfort==0.0.39+builde`, the library build this branch carries.
- `__init__.py` starts setup from the saved location list (fork issue #4).
- **Build D** (fork issue #5), a measurement build:
  - `const.py`: `REQUEST_TIMEOUT = 60` and `POLL_INTERVAL = 90`.
  - `__init__.py` and `config_flow.py`: the client gets `timeout=REQUEST_TIMEOUT`.
  - `climate.py`: polls every `POLL_INTERVAL` seconds, and writes one DEBUG line
    per update on `custom_components.honeywell.timing`, for example
    `climate update: live, relogin no, 42.3 s`. The line has no IDs, names or
    messages.
- **Build D.1** (fork issue #5): build D, plus `__init__.py` keeps the timing
  lines in their own file, because Home Assistant's log keeps only one earlier
  run and restarts were losing the measurement.
  - The file is `/config/honeywell-timing.log`, rotated at 2 MB with 5 copies
    (`.log.1` newest). A restart appends to it.
  - It gets only `somecomfort.timing`, `custom_components.honeywell.timing`,
    and Home Assistant's late-update warning for the honeywell climate
    platform. Never the library's other loggers, whose debug lines can carry
    the auth cookie and response bodies, and nothing with an exception or a
    stack attached.
  - Each Home Assistant start writes `timing file: started`, and each clean
    stop `timing file: stopped`. A crash can leave a last line with no
    newline; the next start adds one, so its marker is on its own line.
  - Writes happen on a listener thread, never in the event loop. If the file
    can't be opened, or its writer thread can't start, Home Assistant's log
    gets one warning and setup carries on without it. If a write fails later, it gets one warning until a write
    succeeds again. A file that can't be closed at shutdown gets a warning,
    and the shutdown carries on.

It is for self-hosting only and is never proposed upstream from this
repository. An upstream integration change would be its own
home-assistant/core pull request.

## Test

The two runners run in a throwaway 2026.12.2 container and share
`ha-test-env.sh`, which mounts:

- core's tests at tag 2026.12.2 as `/core`: a sparse checkout of
  `tests/components/honeywell`, `tests/testing_config` and
  `packages/pytest-homeassistant`;
- this folder as `/selfhost`;
- the build C wheel as `/wheel`.

The scripts:

- `run-ha-tests.sh` runs core's honeywell tests plus `tests/ha_location_cache.py`,
  `tests/ha_build_d.py` and `tests/ha_timing_file.py`. Every file in `overlay.txt` is copied over the
  built-in one, and the precondition test checks each of them by hash.
- `run-ha-smoke.sh` cold-starts this folder as a custom integration, with the
  real library against a fake portal, including one climate update read back
  from the timing file. It copies nothing over the built-in
  integration, and `check-pristine.sh` refuses to run unless every file in
  `overlay.txt` matches `pristine.sha256`.
- `test-check-pristine.sh DIR` runs contaminated fixtures for that check, given
  a folder of the pristine files. It needs only a POSIX shell and
  `sha256sum`, not the container.

`analysis/analyze_timing.py` applies the measurement rules from fork issue #5's
plan to the collected lines. `analysis/test_analyze_timing.py` tests it against
a synthetic log with known answers. Run it on every timing file, in any order:

```sh
python analyze_timing.py --history states.json honeywell-timing.log*
```

It lists each Home Assistant run and each gap over 6 minutes, saying whether
a restart lies inside it. The verdict's rules aren't changed by the runs: a
restart gap over 6 minutes still fails the gap check, so read the list and
check each run's start marker against Home Assistant's logbook.

- **Build E** (fork issue #7): build D.1 with the library rebuilt as
  `0.0.39+builde`, which adds `fix/log-secrets`: no log line formats a cookie,
  a response object or a redirect's headers any more. The override's files are
  D.1's apart from the two version strings in `manifest.json`; the timing file
  and its lines are unchanged.

## Install, measure and roll back

**Build E:** install the `0.0.39+builde` wheel and copy `honeywell/` as below,
then restart. Leave `honeywell-timing.log*` in place: the fork #5 measurement
carries on across this restart. To roll back to D.1, restore the
`0.0.39+buildc` wheel and the D.1 override (manifest `0.0.39+buildd.1`,
files matching `selfhost/honeywell` at 8007004), then restart; that brings back
the cookie and redirect lines this build removes.


Install as for build C: copy `honeywell/` to
`/config/custom_components/honeywell` and restart. The wheel stays
`0.0.39+buildc`. Before the first D.1 start, check `/config` has no
`honeywell-timing.log*`. A new measurement starts with no file, so move any
old one aside first. Then make sure this line is under `logger: logs:`:

```yaml
custom_components.honeywell.timing: debug
```

`somecomfort.timing: debug` stays. The parents stay at `default: warning`.

To roll back to build D, restore the override from the backup taken before
deploying (its manifest says `0.0.39+buildd`, and its files match
`selfhost/honeywell` at 3dfd4d4), then restart. The timing files stay in
`/config` until deleted; move them aside before any later D.1 measurement.

To roll back to build C:

1. Restore its override from the backup taken before deploying. Its manifest
   says `0.0.39+buildc`, and its file hashes match `selfhost/honeywell` at
   d268ede.
2. Remove the logger line added above.
3. Restart.

The saved location list needs nothing.

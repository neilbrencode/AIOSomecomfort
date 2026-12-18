# Self-hosted honeywell override

`honeywell/` is Home Assistant 2026.12.2's built-in `honeywell` integration,
copied from the `ghcr.io/home-assistant/home-assistant:2026.12.2` image (commit
6e4fc81 has it unchanged), with these changes:

- `manifest.json` adds `version` (`0.0.39+buildd`) and requires
  `AIOSomecomfort==0.0.39+buildc`, the library build this branch carries.
- `__init__.py` starts setup from the saved location list (fork issue #4).
- **Build D** (fork issue #5), a measurement build:
  - `const.py`: `REQUEST_TIMEOUT = 60` and `POLL_INTERVAL = 90`.
  - `__init__.py` and `config_flow.py`: the client gets `timeout=REQUEST_TIMEOUT`.
  - `climate.py`: polls every `POLL_INTERVAL` seconds, and writes one DEBUG line
    per update on `custom_components.honeywell.timing`, for example
    `climate update: live, relogin no, 42.3 s`. The line has no IDs, names or
    messages.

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

- `run-ha-tests.sh` runs core's honeywell tests plus `tests/ha_location_cache.py`
  and `tests/ha_build_d.py`. Every file in `overlay.txt` is copied over the
  built-in one, and the precondition test checks each of them by hash.
- `run-ha-smoke.sh` cold-starts this folder as a custom integration, with the
  real library against a fake portal. It copies nothing over the built-in
  integration, and `check-pristine.sh` refuses to run unless every file in
  `overlay.txt` matches `pristine.sha256`.
- `test-check-pristine.sh DIR` runs contaminated fixtures for that check, given
  a folder of the pristine files. It needs only a POSIX shell and
  `sha256sum`, not the container.

`analysis/analyze_timing.py` applies the measurement rules from fork issue #5's
plan to the collected lines. `analysis/test_analyze_timing.py` tests it against
a synthetic log with known answers.

## Install, measure and roll back

Install as for build C (homeassistant-config issue #37): copy `honeywell/` to
`/config/custom_components/honeywell` and restart. The wheel stays
`0.0.39+buildc`. Then add exactly one line under `logger: logs:`:

```yaml
custom_components.honeywell.timing: debug
```

`somecomfort.timing: debug` stays. The parents stay at `default: warning`.

To roll back to build C:

1. Restore its override from the backup taken before deploying. Its manifest
   says `0.0.39+buildc`, and its file hashes match `selfhost/honeywell` at
   d268ede.
2. Remove the logger line added above.
3. Restart.

The saved location list needs nothing.

# Self-hosted honeywell override

`honeywell/` is Home Assistant 2026.12.2's built-in `honeywell` integration,
copied from the `ghcr.io/home-assistant/home-assistant:2026.12.2` image (commit
6e4fc81 has it unchanged), with two changes:

- `manifest.json` adds `version` and requires `AIOSomecomfort==0.0.39+buildc`,
  the library build on this branch.
- `__init__.py` starts setup from the saved location list (fork issue #4).

It is for self-hosting only and is never proposed upstream from this
repository. An upstream integration change would be its own
home-assistant/core pull request.

## Test

Both scripts run in a throwaway 2026.12.2 container, with mounts for core's
tests at tag 2026.12.2 (`/core`, a sparse checkout of
`tests/components/honeywell`, `tests/testing_config` and
`packages/pytest-homeassistant`), this folder (`/selfhost`) and the build C
wheel (`/wheel`).

- `run-ha-tests.sh`: core's honeywell tests plus `tests/test_location_cache_ha.py`,
  with this `__init__.py` copied over the built-in one.
- `run-ha-smoke.sh`: a cold start of this folder as a custom integration, with
  the real library against a fake portal.

## Install and roll back

See the plan on homeassistant-config issue #37: install the wheel in the
container, copy `honeywell/` to `/config/custom_components/honeywell`, and
restart. To roll back to build B, reinstall its wheel and override, then delete
`/config/.storage/honeywell.locations.<entry_id>`.

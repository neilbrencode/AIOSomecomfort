#!/bin/sh
# Cold-start smoke test of the deployed override (custom_components/honeywell)
# with the real AIOSomecomfort wheel, in a throwaway
# ghcr.io/home-assistant/home-assistant:2026.12.2 container. The built-in
# honeywell integration is left as shipped. Mounts as in run-ha-tests.sh.
set -e
sed -e '/^python3 -m pytest/d' -e '/^cp \/selfhost\/honeywell\/__init__.py/d' \
  -e '/^cp \/selfhost\/tests\/ha_location_cache/d' /selfhost/run-ha-tests.sh > /tmp/setup.sh
. /tmp/setup.sh
sha256sum "$HW/__init__.py"
# Outside tests/components/honeywell: its conftest replaces the client with a mock.
mkdir -p tests/components/honeywell_smoke
touch tests/components/honeywell_smoke/__init__.py
cp /selfhost/tests/smoke_custom_override.py tests/components/honeywell_smoke/test_smoke.py
SELFHOST_DIR=/selfhost python3 -m pytest tests/components/honeywell_smoke \
  -q -p no:cacheprovider -p no:sugar "$@"

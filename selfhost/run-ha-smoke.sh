#!/bin/sh
# Cold-start smoke test of the deployed override (custom_components/honeywell)
# with the real AIOSomecomfort wheel, in a throwaway
# ghcr.io/home-assistant/home-assistant:2026.12.2 container. Nothing is copied
# over the built-in integration, and check-pristine.sh refuses to run if any
# file in overlay.txt differs from 2026.12.2's. Mounts as in ha-test-env.sh.
set -e
. /selfhost/ha-test-env.sh
sh /selfhost/check-pristine.sh "$HW" /selfhost/overlay.txt /selfhost/pristine.sha256
# Outside tests/components/honeywell: its conftest replaces the client with a mock.
mkdir -p tests/components/honeywell_smoke
touch tests/components/honeywell_smoke/__init__.py
cp /selfhost/tests/smoke_custom_override.py tests/components/honeywell_smoke/test_smoke.py
SELFHOST_DIR=/selfhost python3 -m pytest tests/components/honeywell_smoke \
  -q -p no:cacheprovider -p no:sugar "$@"

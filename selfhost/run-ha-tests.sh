#!/bin/sh
# Run Home Assistant core's honeywell tests, plus this override's own, inside a
# throwaway ghcr.io/home-assistant/home-assistant:2026.12.2 container, with
# every file in overlay.txt copied over the built-in integration. Mounts as in
# ha-test-env.sh. Extra arguments go to pytest.
set -e
. /selfhost/ha-test-env.sh
OVERLAY_SHA256=""
while read -r name; do
  cp "/selfhost/honeywell/$name" "$HW/$name"
  OVERLAY_SHA256="$OVERLAY_SHA256$name=$(sha256sum "/selfhost/honeywell/$name" | cut -d' ' -f1);"
done < /selfhost/overlay.txt
rm -rf "$HW/__pycache__"
export OVERLAY_SHA256
echo "overlay: $OVERLAY_SHA256"
# Named so a plain pytest run of this repository doesn't collect them.
cp /selfhost/tests/ha_location_cache.py tests/components/honeywell/test_location_cache_ha.py
cp /selfhost/tests/ha_build_d.py tests/components/honeywell/test_build_d_ha.py
cp /selfhost/tests/ha_timing_file.py tests/components/honeywell/test_timing_file_ha.py
python3 -m pytest tests/components/honeywell -q -p no:cacheprovider -p no:sugar "$@"

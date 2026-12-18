#!/bin/sh
# Shared environment for run-ha-tests.sh and run-ha-smoke.sh, sourced by both,
# inside a throwaway ghcr.io/home-assistant/home-assistant:2026.12.2 container.
#
#   /core      sparse checkout of home-assistant/core at tag 2026.12.2, with
#              tests/components/honeywell, tests/testing_config and
#              packages/pytest-homeassistant
#   /selfhost  this folder
#   /wheel     the AIOSomecomfort wheel to install
#
# It installs the test packages and the wheel, and sets HW to the built-in
# honeywell integration. It changes no integration file. Test-only packages
# come from PyPI: the image's own wheel index doesn't carry the pinned
# pytest versions.
set -e
cp -r /core /work && cd /work
uv pip install --system -q --no-deps ./packages/pytest-homeassistant
env -u UV_EXTRA_INDEX_URL -u PIP_EXTRA_INDEX_URL uv pip install --system -q \
  --index-url https://pypi.org/simple \
  "bleak-retry-connector==4.7.1" "freezegun==1.5.5" "paho-mqtt==2.1.0" \
  "pytest==9.2.0" "pytest-aiohttp==1.1.1" "pytest-asyncio==1.5.0" \
  "pytest-freezer==0.4.9" "pytest-socket==0.8.1" "pytest-xdist==3.8.0" \
  "requests-mock==1.12.1" "respx==0.23.1" "syrupy==7.0.2" \
  "pytest-unordered==0.8.0" "pytest-timeout==2.4.0"
uv pip install --system -q --no-deps /wheel/*.whl
HW=/usr/src/homeassistant/homeassistant/components/honeywell
python3 -c "import importlib.metadata as m; print('AIOSomecomfort', m.version('AIOSomecomfort'))"

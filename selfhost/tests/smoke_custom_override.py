"""Cold-start smoke test of the deployed override, with the real library.

Home Assistant loads selfhost/honeywell/ through the custom-component loader
(the built-in honeywell is left as shipped), and AIOSomecomfort build C talks
to a fake portal on 127.0.0.1. Run with selfhost/run-ha-smoke.sh.
"""

import importlib.metadata
import logging
import os
from pathlib import Path
import shutil
import sys
from unittest.mock import patch

from aiohttp import web
import aiosomecomfort
import pytest
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.loader import async_get_integration
from homeassistant.setup import async_setup_component

# The analyzer's own line grammar (run-ha-smoke.sh mounts /selfhost).
sys.path.insert(0, str(Path(os.environ["SELFHOST_DIR"]) / "analysis"))
import analyze_timing  # noqa: E402

TIMING_LOGGERS = ("somecomfort.timing", "custom_components.honeywell.timing")


def _reply(live=True):
    """A CheckDataSession reply with every field the library and entities read."""
    ui = {
        "DispTemperature": 68,
        "DisplayUnits": "F",
        "SystemSwitchPosition": 1,
        "HeatSetpoint": 66,
        "CoolSetpoint": 76,
        "HeatLowerSetptLimit": 40,
        "HeatUpperSetptLimit": 90,
        "CoolLowerSetptLimit": 50,
        "CoolUpperSetptLimit": 99,
        "Deadband": 3,
        "StatusHeat": 0,
        "StatusCool": 0,
        "HeatNextPeriod": 0,
        "CoolNextPeriod": 0,
        "EquipmentOutputStatus": 0,
        "IndoorHumidity": 40,
        "IndoorHumiditySensorAvailable": True,
        "IndoorHumiditySensorNotFault": True,
        "OutdoorHumidity": 50,
        "OutdoorHumidityAvailable": False,
        "OutdoorTemperature": 40,
        "OutdoorTemperatureAvailable": False,
        "SwitchOffAllowed": True,
        "SwitchAutoAllowed": False,
        "SwitchCoolAllowed": True,
        "SwitchHeatAllowed": True,
    }
    return {
        "success": live,
        "deviceLive": True,
        "communicationLost": False,
        "latestData": {
            "uiData": ui,
            "hasFan": False,
            "canControlHumidification": False,
            "drData": {},
            "fanData": {},
        },
    }


class FakePortal:
    """Location pages, login and device replies, with a request log."""

    def __init__(self):
        self.locations = [
            {
                "LocationID": 1,
                "Devices": [{"DeviceID": 1001, "Name": "Hall", "MacID": "A"}],
            },
            {
                "LocationID": 2,
                "Devices": [{"DeviceID": 2002, "Name": "Den", "MacID": "B"}],
            },
        ]
        self.removed = set()
        self.log = []

    async def login(self, request):
        return web.Response(text="ok", content_type="text/html")

    async def page(self, request):
        page = int(request.query["page"])
        self.log.append(("page", page))
        return web.json_response(self.locations if page == 1 else [])

    async def thermostat(self, request):
        device = int(request.match_info["device"])
        self.log.append(("device", device))
        return web.json_response(_reply(live=device not in self.removed))

    async def gdata(self, request):
        return web.json_response({})

    def app(self):
        app = web.Application()
        app.router.add_post("/portal", self.login)
        app.router.add_get("/portal", self.login)
        app.router.add_post("/portal/Location/GetLocationListData/", self.page)
        app.router.add_get("/portal/Device/CheckDataSession/{device}", self.thermostat)
        app.router.add_post("/portal/Device/Menu/GetData", self.gdata)
        return app


@pytest.fixture
def custom_integrations_enabled() -> bool:
    """Load custom integrations: the override is one (core's conftest says no)."""
    return True


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir: str) -> str:
    """A config folder whose custom_components holds the deployed override."""
    source = Path(os.environ["SELFHOST_DIR"]) / "honeywell"
    shutil.copytree(
        source, Path(hass_tmp_config_dir) / "custom_components" / "honeywell"
    )
    return hass_tmp_config_dir


@pytest.fixture
async def portal(aiohttp_server):
    fake = FakePortal()
    server = await aiohttp_server(fake.app())
    base = f"http://127.0.0.1:{server.port}"
    real_init = aiosomecomfort.AIOSomeComfort.__init__

    def init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        self._baseurl = base

    with patch.object(aiosomecomfort.AIOSomeComfort, "__init__", init):
        yield fake


async def test_cold_start_then_saved_list_then_fallback(
    hass: HomeAssistant, enable_custom_integrations, socket_enabled, portal
) -> None:
    """Fresh start saves; the next start uses the list; a removed thermostat falls back."""
    integration = await async_get_integration(hass, "honeywell")
    assert not integration.is_built_in
    assert integration.requirements == ["AIOSomecomfort==0.0.39+buildc"]
    assert importlib.metadata.version("AIOSomecomfort") == "0.0.39+buildc"
    assert hasattr(aiosomecomfort.AIOSomeComfort, "get_location_list")

    entry = MockConfigEntry(
        domain="honeywell", data={"username": "u", "password": "p"}, options={}
    )
    entry.add_to_hass(hass)

    # 1. No saved list: portal discovery (2 pages), both thermostats, saved.
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.LOADED
    assert sorted(entry.runtime_data.devices) == [1001, 2002]
    assert [r for r in portal.log if r[0] == "page"] == [("page", 1), ("page", 2)]
    # Build D's values, from the custom integration that actually loaded.
    custom_climate = sys.modules["custom_components.honeywell.climate"]
    assert custom_climate.SCAN_INTERVAL.total_seconds() == 90
    assert entry.runtime_data.client._timeout == 60

    # 2. Reload: from the saved list; the only page requests are the check's.
    portal.log.clear()
    await hass.config_entries.async_reload(entry.entry_id)
    first_page = portal.log.index(("page", 1)) if ("page", 1) in portal.log else None
    devices_before_pages = [r for r in portal.log[:first_page] if r[0] == "device"]
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.LOADED
    assert sorted(entry.runtime_data.devices) == [1001, 2002]
    assert {d for _, d in devices_before_pages} == {1001, 2002}
    assert [r for r in portal.log if r[0] == "page"] == [("page", 1), ("page", 2)]

    # 3. Thermostat 1001 removed: it no longer answers, and its location is
    #    gone from the portal. The start falls back to the portal in the same
    #    attempt, and the running devices are exactly the portal's.
    portal.removed.add(1001)
    portal.locations = portal.locations[1:]
    portal.log.clear()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.LOADED
    assert sorted(entry.runtime_data.devices) == [2002]
    assert ("page", 1) in portal.log

    # 4. Build D.1: one climate update on its own, with both timing loggers
    #    at debug, lands in the timing file with its own request, under the
    #    deployed logger name. (Entities aren't updated when added, so setup
    #    alone writes no update line.)
    assert await async_setup_component(hass, "homeassistant", {})
    levels = {name: logging.getLogger(name).level for name in TIMING_LOGGERS}
    for name in TIMING_LOGGERS:
        logging.getLogger(name).setLevel(logging.DEBUG)
    try:
        (climate_entity,) = hass.states.async_entity_ids("climate")
        await hass.services.async_call(
            "homeassistant",
            "update_entity",
            {"entity_id": climate_entity},
            blocking=True,
        )
    finally:
        for name, level in levels.items():
            logging.getLogger(name).setLevel(level)
    custom = sys.modules["custom_components.honeywell"]
    await custom._async_stop_timing_file(hass)  # drains and closes the file
    lines = (
        Path(hass.config.path(custom.TIMING_FILE)).read_text(encoding="utf-8")
    ).splitlines()
    report = analyze_timing.parse(lines)
    (update,) = report.updates
    assert update.outcome == "live"
    assert update.request is not None
    assert update.request.stage is None  # a polling request, not discovery's
    assert any(
        "[custom_components.honeywell.timing] climate update: live" in line
        for line in lines
    )
    assert [kind for _, kind in report.markers] == ["started", "stopped"]

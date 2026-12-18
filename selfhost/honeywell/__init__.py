"""Support for Honeywell (US) Total Connect Comfort climate systems."""

import asyncio
from dataclasses import dataclass
import hashlib
import logging

from aiohttp.client_exceptions import ClientConnectionError, ClientError
import aiosomecomfort

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .const import (
    CONF_COOL_AWAY_TEMPERATURE,
    CONF_HEAT_AWAY_TEMPERATURE,
    DOMAIN,
    REQUEST_TIMEOUT,
)
from .services import async_setup_services

UPDATE_LOOP_SLEEP_TIME = 5
_LOGGER = logging.getLogger(__name__)

# Self-hosted change (AIOSomecomfort fork issue #4): start from the location
# list saved by the last successful start, so setup doesn't wait on the
# portal's location requests, then check the list in the background.
STORE_VERSION = 1
LOCATION_CACHE = f"{DOMAIN}_location_cache"
# A start from the saved list passes a failed sign-in and rate limiting
# through, as setup handles them today. A slow or unreachable portal passes
# through too (setup is retried later, from the saved list again), since a
# portal discovery would make the same slow requests and more; but only
# SLOW_PORTAL_RETRIES times in a row, so nothing can retry a stale list
# forever. Any other failure may mean the saved list is out of date (a
# thermostat the account no longer has can answer with an error page, a 500
# or a malformed reply), so the same attempt falls back to a portal discovery.
SAVED_LIST_PASS_THROUGH = (aiosomecomfort.AuthError, aiosomecomfort.APIRateLimited)
SLOW_PORTAL_RETRIES = 2
PLATFORMS = [Platform.CLIMATE, Platform.HUMIDIFIER, Platform.SENSOR, Platform.SWITCH]

MIGRATE_OPTIONS_KEYS = {CONF_COOL_AWAY_TEMPERATURE, CONF_HEAT_AWAY_TEMPERATURE}

type HoneywellConfigEntry = ConfigEntry[HoneywellData]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


@dataclass
class _LocationCache:
    """Per-entry state that outlives reloads: the store and the reload bound."""

    store: Store
    reloads: int = 0
    pending_store_op: asyncio.Task | None = None  # a check's save or removal
    slow_starts: int = 0  # slow-portal failures in a row from the saved list


def _new_location_cache(hass: HomeAssistant, entry_id: str) -> _LocationCache:
    return _LocationCache(Store(hass, STORE_VERSION, f"{DOMAIN}.locations.{entry_id}"))


def _location_cache(hass: HomeAssistant, entry_id: str) -> _LocationCache:
    """Return the entry's state, creating it with its one Store instance."""
    caches = hass.data.setdefault(LOCATION_CACHE, {})
    if entry_id not in caches:
        caches[entry_id] = _new_location_cache(hass, entry_id)
    return caches[entry_id]


def _devices(client: aiosomecomfort.AIOSomeComfort) -> dict:
    """The client's devices by ID, across its locations."""
    return {
        device.deviceid: device
        for location in client.locations_by_id.values()
        for device in location.devices_by_id.values()
    }


def _account(username: str) -> str:
    """Tie a saved list to an account without storing the username again."""
    return hashlib.sha256(username.encode()).hexdigest()


def _has_devices(entries: list[dict]) -> bool:
    return any(location["Devices"] for location in entries)


async def _async_load_saved(cache: _LocationCache, account: str) -> list | None:
    """Load the saved list for this account; None if there is no usable one."""
    try:
        data = await cache.store.async_load()
    except Exception as ex:  # noqa: BLE001 - the cache is best effort
        _LOGGER.warning("Saved location list unreadable (%s)", type(ex).__name__)
        return None
    if data is None:
        return None
    if not isinstance(data, dict) or data.get("account") != account:
        _LOGGER.warning("Saved location list is for another account; not used")
        return None
    entries, complete = aiosomecomfort.normalize_location_list(data.get("locations"))
    if not complete or not _has_devices(entries):
        _LOGGER.warning("Saved location list is incomplete or empty; not used")
        return None
    return entries


async def _async_save(cache: _LocationCache, account: str, entries: list) -> bool:
    """Save the list; a failure only costs the next start its shortcut."""
    try:
        await cache.store.async_save({"account": account, "locations": entries})
    except Exception as ex:  # noqa: BLE001 - the cache is best effort
        _LOGGER.warning("Couldn't save the location list (%s)", type(ex).__name__)
        return False
    return True


async def _async_wait_pending_store_op(cache: _LocationCache) -> None:
    """Let an earlier check's save or removal finish before reading or removing."""
    if cache.pending_store_op is not None:
        await asyncio.gather(cache.pending_store_op, return_exceptions=True)
        cache.pending_store_op = None


async def _async_store_op(hass: HomeAssistant, cache: _LocationCache, coro):
    """Run a check's save or removal so cancelling the check can't interrupt it.

    It goes on holding the store's write lock until done; setup and removal
    wait for it.
    """
    cache.pending_store_op = hass.async_create_task(coro)
    return await asyncio.shield(cache.pending_store_op)


def _slow_portal(ex: BaseException) -> bool:
    """Whether a failure is the portal being slow or unreachable.

    The library's ConnectionError counts only when it wraps a transport error
    (from _convert_errors): it also stands for a 500 or a redirect to an error
    page, which a removed thermostat can cause.
    """
    if isinstance(
        ex, (TimeoutError, aiosomecomfort.ConnectionTimeout, ClientConnectionError)
    ):
        return True
    return isinstance(ex, aiosomecomfort.ConnectionError) and isinstance(
        ex.__cause__, ClientError
    )


async def _async_remove_saved(cache: _LocationCache) -> None:
    try:
        await cache.store.async_remove()
    except Exception as ex:  # noqa: BLE001 - the cache is best effort
        _LOGGER.warning("Couldn't remove the location list (%s)", type(ex).__name__)


async def _async_discover_saved(
    cache: _LocationCache, client: aiosomecomfort.AIOSomeComfort, saved: list
) -> bool:
    """Discover from the saved list; False if the portal should be asked."""
    try:
        await client.discover(location_list=saved, replace=True)
    except SAVED_LIST_PASS_THROUGH:
        raise
    except Exception as ex:  # noqa: BLE001 - the portal discovery decides
        if _slow_portal(ex) and cache.slow_starts < SLOW_PORTAL_RETRIES:
            cache.slow_starts += 1
            raise
        _LOGGER.warning(
            "Starting from the saved location list failed (%s); asking the portal",
            type(ex).__name__,
        )
        return False
    devices = _devices(client).values()
    if devices and all(device.has_live_data for device in devices):
        return True
    _LOGGER.warning(
        "A thermostat in the saved location list didn't answer; asking the portal"
    )
    return False


async def _async_check_locations(
    hass: HomeAssistant,
    entry_id: str,
    cache: _LocationCache,
    account: str,
    client: aiosomecomfort.AIOSomeComfort,
    saved: list,
) -> None:
    """After a start from the saved list, reload once if the account changed."""
    try:
        current = await client.get_location_list()
    except aiosomecomfort.IncompleteLocationList:
        # A malformed or possibly truncated list (e.g. a fifth page), which
        # asking again won't fix: drop the shortcut, so the next start
        # discovers from the portal and saves only a complete answer.
        _LOGGER.warning(
            "Location check got an incomplete answer; next start asks the portal"
        )
        await _async_store_op(hass, cache, _async_remove_saved(cache))
        return
    except Exception as ex:  # noqa: BLE001 - keep the saved list on any failure
        _LOGGER.warning(
            "Location check failed (%s); keeping the saved list", type(ex).__name__
        )
        return
    canonical = aiosomecomfort.canonical_location_list
    if canonical(current) == canonical(saved):
        return
    if not _has_devices(current):
        _LOGGER.warning("Location check found no thermostats; keeping the saved list")
        return
    if not await _async_store_op(hass, cache, _async_save(cache, account, current)):
        return
    if cache.reloads >= 1:
        _LOGGER.warning(
            "Thermostats changed again; saved, and a reload or restart will use them"
        )
        return
    cache.reloads += 1
    hass.config_entries.async_schedule_reload(entry_id)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Honeywell integration."""
    async_setup_services(hass)
    return True


@callback
def _async_migrate_data_to_options(
    hass: HomeAssistant, config_entry: HoneywellConfigEntry
) -> None:
    if not MIGRATE_OPTIONS_KEYS.intersection(config_entry.data):
        return
    hass.config_entries.async_update_entry(
        config_entry,
        data={
            k: v for k, v in config_entry.data.items() if k not in MIGRATE_OPTIONS_KEYS
        },
        options={
            **config_entry.options,
            **{k: config_entry.data.get(k) for k in MIGRATE_OPTIONS_KEYS},
        },
    )


async def async_setup_entry(
    hass: HomeAssistant, config_entry: HoneywellConfigEntry
) -> None:
    """Set up the Honeywell thermostat."""
    _async_migrate_data_to_options(hass, config_entry)

    username = config_entry.data[CONF_USERNAME]
    password = config_entry.data[CONF_PASSWORD]

    cache = _location_cache(hass, config_entry.entry_id)
    await _async_wait_pending_store_op(cache)  # e.g. a reload during a check
    account = _account(username)
    saved = await _async_load_saved(cache, account)

    # Always create a new session for Honeywell to prevent cookie injection
    # issues. Even with response_url handling in aiosomecomfort 0.0.33+,
    # cookies can still leak into other integrations when using the shared
    # session. See issue #147395.
    session = async_create_clientsession(hass)
    client = aiosomecomfort.AIOSomeComfort(
        username, password, timeout=REQUEST_TIMEOUT, session=session
    )
    used_saved = False
    try:
        await client.login()
        if saved is not None:
            used_saved = await _async_discover_saved(cache, client, saved)
        if not used_saved:
            await client.discover(replace=True)

    except aiosomecomfort.device.AuthError as ex:
        raise ConfigEntryAuthFailed("Incorrect Password") from ex

    except (
        aiosomecomfort.device.ConnectionError,
        aiosomecomfort.device.ConnectionTimeout,
        aiosomecomfort.device.SomeComfortError,
        ClientConnectionError,
        TimeoutError,
    ) as ex:
        raise ConfigEntryNotReady(
            "Failed to initialize the Honeywell client: Connection error"
        ) from ex

    devices = _devices(client)
    cache.slow_starts = 0  # discovery succeeded

    if not used_saved:
        found = client.location_list  # None if the portal's answer was incomplete
        if found is not None and devices:
            await _async_save(cache, account, found)
        elif found is not None:
            # A complete answer with no thermostats: keep nothing stale.
            await _async_remove_saved(cache)

    if len(devices) == 0:
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="no_devices_found",
        )
    config_entry.runtime_data = HoneywellData(config_entry.entry_id, client, devices)
    await hass.config_entries.async_forward_entry_setups(config_entry, PLATFORMS)

    if used_saved:
        config_entry.async_create_background_task(
            hass,
            _async_check_locations(
                hass, config_entry.entry_id, cache, account, client, saved
            ),
            name="honeywell location check",
        )


async def async_unload_entry(
    hass: HomeAssistant, config_entry: HoneywellConfigEntry
) -> None:
    """Unload the config and platforms."""
    await hass.config_entries.async_unload_platforms_or_raise(config_entry, PLATFORMS)


async def async_remove_entry(
    hass: HomeAssistant, config_entry: HoneywellConfigEntry
) -> None:
    """Remove the saved location list, after any save still in progress."""
    cache = hass.data.get(LOCATION_CACHE, {}).pop(config_entry.entry_id, None)
    if cache is None:
        cache = _new_location_cache(hass, config_entry.entry_id)
    await _async_wait_pending_store_op(cache)
    await _async_remove_saved(cache)


@dataclass
class HoneywellData:
    """Shared data for Honeywell."""

    entry_id: str
    client: aiosomecomfort.AIOSomeComfort
    devices: dict[str, aiosomecomfort.device.Device]

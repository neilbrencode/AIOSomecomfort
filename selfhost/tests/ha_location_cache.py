"""Tests for the self-hosted honeywell override's saved location list.

Run inside Home Assistant core's tests/components/honeywell at tag 2026.12.2,
with the override's __init__.py copied over the built-in one; see
selfhost/run-ha-tests.sh. Uses core's fixtures (a mocked AIOSomeComfort).
"""

import asyncio
import hashlib
import importlib.metadata
import logging
import os
from pathlib import Path
from unittest.mock import patch

from aiohttp.client_exceptions import ClientConnectionError, ClientError
import aiosomecomfort
import pytest
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.components import honeywell
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

# "name=sha256;" for each file run-ha-tests.sh copied over the built-in one.
OVERLAY_SHA256 = dict(
    item.split("=", 1) for item in os.environ["OVERLAY_SHA256"].split(";") if item
)
SAVED = [{"LocationID": 1, "Devices": [{"DeviceID": 1234567, "Name": "device1"}]}]
OTHER = [{"LocationID": 1, "Devices": [{"DeviceID": 7654321, "Name": "device2"}]}]
NEWER = [{"LocationID": 1, "Devices": [{"DeviceID": 1111111, "Name": "device3"}]}]


def _transport_error() -> aiosomecomfort.ConnectionError:
    """The library's ConnectionError as _convert_errors raises it for aiohttp errors."""
    try:
        raise aiosomecomfort.ConnectionError("Connection Timeout") from ClientError("x")
    except aiosomecomfort.ConnectionError as ex:
        return ex


def _key(entry: MockConfigEntry) -> str:
    return f"honeywell.locations.{entry.entry_id}"


def _account(entry: MockConfigEntry) -> str:
    return hashlib.sha256(entry.data["username"].encode()).hexdigest()


def _store(hass_storage, entry, locations, account=None, version=1) -> None:
    hass_storage[_key(entry)] = {
        "version": version,
        "minor_version": 1,
        "key": _key(entry),
        "data": {"account": account or _account(entry), "locations": locations},
    }


def _saved(hass_storage, entry):
    return hass_storage.get(_key(entry), {}).get("data")


def test_preconditions() -> None:
    """Every overlaid file, and build C's library, are what's under test."""
    folder = Path(honeywell.__file__).parent
    assert sorted(OVERLAY_SHA256) == [
        "__init__.py",
        "climate.py",
        "config_flow.py",
        "const.py",
    ]
    for name, expected in OVERLAY_SHA256.items():
        actual = hashlib.sha256((folder / name).read_bytes()).hexdigest()
        assert actual == expected, name
    assert importlib.metadata.version("AIOSomecomfort") == "0.0.39+builde"


@pytest.fixture(autouse=True)
def live_device(client, device):
    """A thermostat that answered its first refresh, and a complete portal list."""
    device.has_live_data = True
    client.location_list = SAVED
    client.get_location_list.return_value = SAVED
    return device


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_no_store_discovers_from_the_portal_and_saves(
    hass: HomeAssistant, config_entry, client, hass_storage
) -> None:
    """First start: portal discovery, then the list is saved with the account hash."""
    await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    client.discover.assert_awaited_once_with(replace=True)
    assert _saved(hass_storage, config_entry) == {
        "account": _account(config_entry),
        "locations": SAVED,
    }
    client.get_location_list.assert_not_called()


@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_a_saved_list_skips_portal_discovery_and_checks_once(
    hass: HomeAssistant, config_entry, client, hass_storage
) -> None:
    """Saved list: discovery from it only; entities; one background check."""
    _store(hass_storage, config_entry, SAVED)
    await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    client.discover.assert_awaited_once_with(location_list=SAVED, replace=True)
    assert hass.states.async_entity_ids_count() > 0
    client.get_location_list.assert_awaited_once()


@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_another_accounts_list_is_not_used(
    hass: HomeAssistant, config_entry, client, hass_storage
) -> None:
    """A list saved for another username is a miss, and is replaced."""
    _store(hass_storage, config_entry, OTHER, account="0" * 64)
    await _setup(hass, config_entry)
    client.discover.assert_awaited_once_with(replace=True)
    assert _saved(hass_storage, config_entry)["account"] == _account(config_entry)
    assert _saved(hass_storage, config_entry)["locations"] == SAVED


@pytest.mark.parametrize(
    "locations",
    [
        [],
        [{"LocationID": 1, "Devices": []}],
        [{"LocationID": 1, "Devices": None}],
        [{"LocationID": "1/2", "Devices": [{"DeviceID": 1}]}],
        "not a list",
    ],
)
@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_an_unusable_saved_list_is_a_miss(
    hass: HomeAssistant, config_entry, client, hass_storage, locations, caplog
) -> None:
    """Empty, device-less, malformed or unsafe lists are never used."""
    _store(hass_storage, config_entry, locations)
    await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    client.discover.assert_awaited_once_with(replace=True)
    assert "Saved location list is incomplete or empty" in caplog.text


@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_storage_failures_are_best_effort(
    hass: HomeAssistant, config_entry, client, caplog
) -> None:
    """A failed load and a failed save are warnings; setup still succeeds."""
    with (
        patch.object(honeywell.Store, "async_load", side_effect=OSError("disk")),
        patch.object(honeywell.Store, "async_save", side_effect=OSError("disk")),
    ):
        await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    assert "Saved location list unreadable (OSError)" in caplog.text
    assert "Couldn't save the location list (OSError)" in caplog.text
    assert "disk" not in caplog.text


@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_an_unsupported_store_version_is_a_miss(
    hass: HomeAssistant, config_entry, client, hass_storage, caplog
) -> None:
    """A store from a newer major version is ignored with a warning."""
    _store(hass_storage, config_entry, SAVED, version=2)
    await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    client.discover.assert_awaited_once_with(replace=True)
    assert "Saved location list unreadable" in caplog.text


@pytest.mark.parametrize(
    "failure",
    [
        aiosomecomfort.UnexpectedResponse("x"),
        aiosomecomfort.UnauthorizedError("x"),
        # A 500 or a redirect to an error page: not a slow portal.
        aiosomecomfort.ConnectionError("Service Unavailable 500."),
        AttributeError("'list' object has no attribute 'get'"),  # a [] reply
        None,  # discovery succeeds, but the thermostat didn't answer with data
    ],
)
@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_a_failed_start_from_the_saved_list_falls_back_once(
    hass: HomeAssistant, config_entry, client, device, hass_storage, failure
) -> None:
    """One portal discovery in the same attempt, and its list is saved."""
    _store(hass_storage, config_entry, OTHER)

    async def discover(location_list=None, replace=False):
        if location_list is not None:
            if failure is not None:
                raise failure
            device.has_live_data = False
        else:
            device.has_live_data = True

    client.discover.side_effect = discover
    await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    assert [c.kwargs for c in client.discover.await_args_list] == [
        {"location_list": OTHER, "replace": True},
        {"replace": True},
    ]
    assert _saved(hass_storage, config_entry)["locations"] == SAVED
    client.get_location_list.assert_not_called()


@pytest.mark.parametrize(
    "failure",
    [
        TimeoutError(),
        _transport_error(),
        aiosomecomfort.ConnectionTimeout("x"),
        ClientConnectionError("x"),
    ],
)
@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_a_slow_portal_retries_setup_from_the_saved_list(
    hass: HomeAssistant, config_entry, client, hass_storage, failure
) -> None:
    """A timeout or connection error isn't a stale list: retry later, no portal discovery."""
    _store(hass_storage, config_entry, SAVED)
    client.discover.side_effect = failure
    await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert [c.kwargs for c in client.discover.await_args_list] == [
        {"location_list": SAVED, "replace": True}
    ]
    assert _saved(hass_storage, config_entry)["locations"] == SAVED


@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_a_third_slow_start_in_a_row_asks_the_portal(
    hass: HomeAssistant, config_entry, client, hass_storage
) -> None:
    """Two slow-portal retries from the saved list, then a portal discovery."""
    _store(hass_storage, config_entry, SAVED)

    async def discover(location_list=None, replace=False):
        if location_list is not None:
            raise TimeoutError

    client.discover.side_effect = discover
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    for _ in range(2):
        await hass.config_entries.async_reload(config_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert config_entry.state is ConfigEntryState.LOADED
    assert [c.kwargs for c in client.discover.await_args_list] == [
        {"location_list": SAVED, "replace": True},
        {"location_list": SAVED, "replace": True},
        {"location_list": SAVED, "replace": True},
        {"replace": True},
    ]
    cache = hass.data[honeywell.LOCATION_CACHE][config_entry.entry_id]
    assert cache.slow_starts == 0  # reset by the successful setup


@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_a_successful_setup_resets_the_slow_start_count(
    hass: HomeAssistant, config_entry, client, hass_storage
) -> None:
    """A slow start, then a good one: the next slow start retries again."""
    _store(hass_storage, config_entry, SAVED)
    client.discover.side_effect = [TimeoutError(), None]
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    cache = hass.data[honeywell.LOCATION_CACHE][config_entry.entry_id]
    assert cache.slow_starts == 1
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert config_entry.state is ConfigEntryState.LOADED
    assert cache.slow_starts == 0


@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_auth_failure_with_a_saved_list_asks_to_reauthenticate(
    hass: HomeAssistant, config_entry, client, hass_storage
) -> None:
    """AuthError still means re-authenticate; there's no fallback discovery."""
    _store(hass_storage, config_entry, SAVED)
    client.discover.side_effect = aiosomecomfort.AuthError("x")
    await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    assert any(config_entry.async_get_active_flows(hass, {"reauth"}))
    assert client.discover.await_count == 1


@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_a_complete_empty_account_removes_the_saved_list(
    hass: HomeAssistant, config_entry, client, hass_storage
) -> None:
    """No thermostats on a complete answer: no-devices error, and no stale list."""
    _store(hass_storage, config_entry, SAVED)
    client.locations_by_id = {}
    client.location_list = []

    async def discover(location_list=None, replace=False):
        if location_list is not None:
            raise aiosomecomfort.UnexpectedResponse("removed")

    client.discover.side_effect = discover
    await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    assert _key(config_entry) not in hass_storage


@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_an_incomplete_portal_answer_keeps_the_saved_list(
    hass: HomeAssistant, config_entry, client, hass_storage
) -> None:
    """location_list None (a skipped page): nothing saved over the good list."""
    _store(hass_storage, config_entry, OTHER)
    client.location_list = None

    async def discover(location_list=None, replace=False):
        if location_list is not None:
            raise aiosomecomfort.UnexpectedResponse("x")

    client.discover.side_effect = discover
    await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    assert _saved(hass_storage, config_entry)["locations"] == OTHER


@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_check_equal_does_not_reload(
    hass: HomeAssistant, config_entry, client, hass_storage
) -> None:
    """The check finds the same thermostats in a different order: no reload."""
    two = [
        {"LocationID": 1, "Devices": [{"DeviceID": 11}, {"DeviceID": 12}]},
        {"LocationID": 2, "Devices": [{"DeviceID": 21}]},
    ]
    _store(hass_storage, config_entry, two)
    client.get_location_list.return_value = [
        {"LocationID": 2, "Devices": [{"DeviceID": 21}]},
        {"LocationID": 1, "Devices": [{"DeviceID": 12}, {"DeviceID": 11}]},
    ]
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await _setup(hass, config_entry)
    client.get_location_list.assert_awaited_once()
    reload.assert_not_called()
    assert _saved(hass_storage, config_entry)["locations"] == two


@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_check_different_saves_and_reloads_once_then_converges(
    hass: HomeAssistant, config_entry, client, hass_storage
) -> None:
    """A changed account: saved, one reload, and the reloaded check is equal."""
    _store(hass_storage, config_entry, SAVED)
    client.get_location_list.return_value = OTHER
    await _setup(hass, config_entry)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _saved(hass_storage, config_entry)["locations"] == OTHER
    assert [c.kwargs for c in client.discover.await_args_list] == [
        {"location_list": SAVED, "replace": True},
        {"location_list": OTHER, "replace": True},
    ]
    assert client.get_location_list.await_count == 2
    assert config_entry.state is ConfigEntryState.LOADED


@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_check_different_again_saves_without_a_second_reload(
    hass: HomeAssistant, config_entry, client, hass_storage, caplog
) -> None:
    """A second change in the same run is saved, not reloaded, with a warning."""
    _store(hass_storage, config_entry, SAVED)
    client.get_location_list.side_effect = [OTHER, NEWER]
    await _setup(hass, config_entry)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert client.discover.await_count == 2  # one reload only
    assert _saved(hass_storage, config_entry)["locations"] == NEWER
    assert "Thermostats changed again" in caplog.text
    cache = hass.data[honeywell.LOCATION_CACHE][config_entry.entry_id]
    assert cache.reloads == 1


@pytest.mark.parametrize(
    ("result", "message"),
    [
        ([], "found no thermostats"),
        ([{"LocationID": 1, "Devices": []}], "found no thermostats"),
        (TimeoutError(), "Location check failed (TimeoutError)"),
        (
            aiosomecomfort.ConnectionError("x"),
            "Location check failed (ConnectionError)",
        ),
        (
            aiosomecomfort.UnexpectedResponse("504"),
            "Location check failed (UnexpectedResponse)",
        ),
    ],
)
@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_check_failures_keep_the_saved_list(
    hass: HomeAssistant, config_entry, client, hass_storage, caplog, result, message
) -> None:
    """Empty or failed checks never replace the list or reload."""
    _store(hass_storage, config_entry, SAVED)
    if isinstance(result, BaseException):
        client.get_location_list.side_effect = result
    else:
        client.get_location_list.return_value = result
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await _setup(hass, config_entry)
    reload.assert_not_called()
    assert _saved(hass_storage, config_entry)["locations"] == SAVED
    assert message in caplog.text


@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_an_incomplete_check_answer_drops_the_saved_list(
    hass: HomeAssistant, config_entry, client, hass_storage, caplog
) -> None:
    """A malformed or truncated list (a fifth page): next start asks the portal."""
    _store(hass_storage, config_entry, SAVED)
    client.get_location_list.side_effect = aiosomecomfort.IncompleteLocationList("x")
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await _setup(hass, config_entry)
    reload.assert_not_called()
    assert _key(config_entry) not in hass_storage
    assert "incomplete answer" in caplog.text


@pytest.mark.parametrize("trigger", ["incomplete check", "entry removal"])
@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_a_failed_removal_is_best_effort(
    hass: HomeAssistant, config_entry, client, hass_storage, caplog, trigger
) -> None:
    """Removal errors are a warning naming the type; setup and removal carry on."""
    _store(hass_storage, config_entry, SAVED)
    if trigger == "incomplete check":
        client.get_location_list.side_effect = aiosomecomfort.IncompleteLocationList(
            "x"
        )
    with patch.object(
        honeywell.Store, "async_remove", side_effect=OSError("SECRET-disk")
    ):
        await _setup(hass, config_entry)
        assert config_entry.state is ConfigEntryState.LOADED
        if trigger == "entry removal":
            await hass.config_entries.async_remove(config_entry.entry_id)
            await hass.async_block_till_done(wait_background_tasks=True)
    assert "Couldn't remove the location list (OSError)" in caplog.text
    assert "SECRET-disk" not in caplog.text


@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_rate_limiting_with_a_saved_list_retries_without_the_portal(
    hass: HomeAssistant, config_entry, client, hass_storage
) -> None:
    """APIRateLimited passes through: setup retries later, no fallback discovery."""
    _store(hass_storage, config_entry, SAVED)
    client.discover.side_effect = aiosomecomfort.APIRateLimited("x")
    await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert client.discover.await_count == 1


@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_a_failed_check_save_does_not_reload(
    hass: HomeAssistant, config_entry, client, hass_storage
) -> None:
    """The changed list's save is attempted; it fails, so no reload."""
    _store(hass_storage, config_entry, SAVED)
    client.get_location_list.return_value = OTHER
    with (
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
        patch.object(
            honeywell.Store, "async_save", autospec=True, side_effect=OSError("disk")
        ) as save,
    ):
        await _setup(hass, config_entry)
    saved_data = [call.args[1] for call in save.await_args_list]
    assert {"account": _account(config_entry), "locations": OTHER} in saved_data
    reload.assert_not_called()


@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_the_reload_bound_is_per_entry_and_survives_reloads(
    hass: HomeAssistant, config_entry, config_entry2, client, hass_storage
) -> None:
    """Each entry has its own counter, kept across reloads, dropped on removal."""
    _store(hass_storage, config_entry, SAVED)
    _store(hass_storage, config_entry2, SAVED)
    client.get_location_list.return_value = SAVED
    await _setup(hass, config_entry)
    await _setup(hass, config_entry2)
    caches = hass.data[honeywell.LOCATION_CACHE]
    caches[config_entry.entry_id].reloads = 1
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert caches[config_entry.entry_id].reloads == 1
    assert caches[config_entry2.entry_id].reloads == 0
    await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert config_entry.entry_id not in caches


@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_unloading_during_the_check_saves_and_reloads_nothing(
    hass: HomeAssistant, config_entry, client, hass_storage
) -> None:
    """The check is cancelled with the entry; nothing happens after."""
    _store(hass_storage, config_entry, SAVED)
    started = asyncio.Event()
    release = asyncio.Event()

    async def blocked_check():
        started.set()
        await release.wait()
        return OTHER

    client.get_location_list.side_effect = blocked_check
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        entry = config_entry
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await asyncio.wait_for(started.wait(), 5)
        await hass.config_entries.async_unload(entry.entry_id)
        release.set()
        await hass.async_block_till_done(wait_background_tasks=True)
    reload.assert_not_called()
    assert _saved(hass_storage, config_entry)["locations"] == SAVED


@pytest.mark.parametrize("block_at", ["before the lock", "mid-write"])
@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_removing_during_a_save_leaves_no_file(
    hass: HomeAssistant, config_entry, client, hass_storage, block_at
) -> None:
    """Removal waits for an in-progress save, then deletes the list."""
    _store(hass_storage, config_entry, SAVED)
    client.get_location_list.return_value = OTHER
    saving = asyncio.Event()
    release = asyncio.Event()
    real_save = honeywell.Store.async_save
    real_write = honeywell.Store._async_write_data

    async def save_blocked_before_lock(store, data):
        saving.set()
        await release.wait()
        return await real_save(store, data)

    async def write_blocked(store, data):
        saving.set()
        await release.wait()
        return await real_write(store, data)

    target = (
        ("async_save", save_blocked_before_lock)
        if block_at == "before the lock"
        else ("_async_write_data", write_blocked)
    )
    with (
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
        patch.object(honeywell.Store, target[0], target[1]),
    ):
        config_entry.add_to_hass(hass)
        await hass.config_entries.async_setup(config_entry.entry_id)
        await asyncio.wait_for(saving.wait(), 5)
        removal = hass.async_create_task(
            hass.config_entries.async_remove(config_entry.entry_id)
        )
        await asyncio.sleep(0.05)
        assert not removal.done()  # waiting for the save
        release.set()
        await removal
        await hass.async_block_till_done(wait_background_tasks=True)
    assert _key(config_entry) not in hass_storage
    reload.assert_not_called()


@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_a_reload_during_a_save_waits_for_it(
    hass: HomeAssistant, config_entry, client, hass_storage
) -> None:
    """A reload while a check saves reads the saved result; removal leaves no file."""
    _store(hass_storage, config_entry, SAVED)
    client.get_location_list.side_effect = [OTHER, OTHER]
    saving = asyncio.Event()
    release = asyncio.Event()
    real_save = honeywell.Store.async_save
    calls = 0

    async def first_save_blocked(store, data):
        nonlocal calls
        calls += 1
        if calls == 1:
            saving.set()
            await release.wait()
        return await real_save(store, data)

    with (
        patch.object(hass.config_entries, "async_schedule_reload"),
        patch.object(honeywell.Store, "async_save", first_save_blocked),
    ):
        config_entry.add_to_hass(hass)
        await hass.config_entries.async_setup(config_entry.entry_id)
        await asyncio.wait_for(saving.wait(), 5)
        reload = hass.async_create_task(
            hass.config_entries.async_reload(config_entry.entry_id)
        )
        await asyncio.sleep(0.05)
        assert not reload.done()  # setup is waiting for the save
        release.set()
        await reload
        await hass.async_block_till_done(wait_background_tasks=True)
        # The reloaded setup started from the list the check saved.
        assert client.discover.await_args_list[-1].kwargs == {
            "location_list": OTHER,
            "replace": True,
        }
        await hass.config_entries.async_remove(config_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert _key(config_entry) not in hass_storage


@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_a_reload_during_the_checks_removal_waits_for_it(
    hass: HomeAssistant, config_entry, client, hass_storage
) -> None:
    """An incomplete check's removal finishes before the reloaded setup reads."""
    _store(hass_storage, config_entry, SAVED)
    client.get_location_list.side_effect = aiosomecomfort.IncompleteLocationList("x")
    removing = asyncio.Event()
    release = asyncio.Event()
    real_remove = honeywell.Store.async_remove

    async def blocked_remove(store):
        removing.set()
        await release.wait()
        return await real_remove(store)

    with patch.object(honeywell.Store, "async_remove", blocked_remove):
        config_entry.add_to_hass(hass)
        await hass.config_entries.async_setup(config_entry.entry_id)
        await asyncio.wait_for(removing.wait(), 5)
        reload = hass.async_create_task(
            hass.config_entries.async_reload(config_entry.entry_id)
        )
        await asyncio.sleep(0.05)
        assert not reload.done()  # setup is waiting for the removal
        release.set()
        await reload
        await hass.async_block_till_done(wait_background_tasks=True)
    # The reloaded setup found no saved list, so it asked the portal.
    assert client.discover.await_args_list[-1].kwargs == {"replace": True}


@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_removing_an_entry_that_was_never_loaded_deletes_the_list(
    hass: HomeAssistant, config_entry, hass_storage
) -> None:
    """A list left from an earlier run is removed even if the entry didn't load."""
    _store(hass_storage, config_entry, SAVED)
    config_entry.add_to_hass(hass)
    assert honeywell.LOCATION_CACHE not in hass.data
    await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _key(config_entry) not in hass_storage


@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_removing_the_entry_deletes_the_list(
    hass: HomeAssistant, config_entry, client, hass_storage
) -> None:
    """No saved list is left behind after the entry is removed."""
    await _setup(hass, config_entry)
    assert _key(config_entry) in hass_storage
    await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _key(config_entry) not in hass_storage


def _honeywell_warnings(caplog) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name.startswith("homeassistant.components.honeywell")
        and r.levelno >= logging.WARNING
    ]


SECRETS = ("SECRET-7654321", "7654321", "1234567", "device1", "device2", "fake")


@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_fallback_warning_names_no_identifiers(
    hass: HomeAssistant, config_entry, client, hass_storage, caplog
) -> None:
    """A failed start from the saved list logs the type, never the message."""
    _store(hass_storage, config_entry, OTHER)
    client.discover.side_effect = [
        aiosomecomfort.UnexpectedResponse("SECRET-7654321 device2"),
        None,
    ]
    await _setup(hass, config_entry)
    lines = _honeywell_warnings(caplog)
    assert any("UnexpectedResponse" in line for line in lines), lines
    for line in lines:
        for secret in SECRETS:
            assert secret not in line, line


@patch("homeassistant.components.honeywell.UPDATE_LOOP_SLEEP_TIME", 0)
async def test_check_warning_names_no_identifiers(
    hass: HomeAssistant, config_entry, client, hass_storage, caplog
) -> None:
    """A failed background check logs the type, never the message."""
    _store(hass_storage, config_entry, SAVED)
    client.get_location_list.side_effect = aiosomecomfort.ConnectionError(
        "SECRET-7654321 device2"
    )
    await _setup(hass, config_entry)
    lines = _honeywell_warnings(caplog)
    assert any("Location check failed (ConnectionError)" in line for line in lines)
    for line in lines:
        for secret in SECRETS:
            assert secret not in line, line

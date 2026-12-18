"""Tests for build D: a 60 s request timeout, a 90 s poll, and update timing.

Run inside Home Assistant core's tests/components/honeywell at tag 2026.12.2,
with the override's files copied over the built-in ones; see
selfhost/run-ha-tests.sh. Uses core's fixtures (a mocked AIOSomeComfort).
"""

import asyncio
import datetime as dt
import logging
import sys
from unittest.mock import patch

import aiosomecomfort
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from homeassistant.components.honeywell import climate, const
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util.dt import utcnow

# The analyzer's own line grammar, so the emitted line and the analysis
# can't drift apart (/selfhost is mounted by run-ha-tests.sh).
sys.path.insert(0, "/selfhost/analysis")
import analyze_timing  # noqa: E402

TIMING_LOGGER = "homeassistant.components.honeywell.timing"
CLIENT_CLASS = "homeassistant.components.honeywell.aiosomecomfort.AIOSomeComfort"
# The exact warning the analyzer counts, so this also checks Home Assistant
# 2026.12.2 still words it that way.
LATE = analyze_timing.LATE
SECRETS = ("1234567", "device1", "fake", "SECRET-MESSAGE")


@pytest.fixture(autouse=True)
def live_device(client, device):
    """A thermostat that answers with data, and a complete location list."""
    device.has_live_data = True
    client.location_list = [
        {"LocationID": 1, "Devices": [{"DeviceID": 1234567, "Name": "device1"}]}
    ]
    client.get_location_list.return_value = client.location_list
    return device


def _timing_lines(caplog) -> list[str]:
    """Every update timing line, after checking its privacy rules."""
    lines = []
    for record in caplog.records:
        if record.name != TIMING_LOGGER:
            continue
        line = record.getMessage()
        assert record.levelno == logging.DEBUG, line
        assert record.exc_info is None, line
        for secret in SECRETS:
            assert secret not in line, line
        lines.append(line)
    return lines


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


def test_constants() -> None:
    """60 s requests, a 90 s poll, and the poll longer than the timeout."""
    assert const.REQUEST_TIMEOUT == 60
    assert const.POLL_INTERVAL == 90
    assert climate.SCAN_INTERVAL == dt.timedelta(seconds=90)
    assert climate.SCAN_INTERVAL.total_seconds() > const.REQUEST_TIMEOUT


async def test_setup_builds_the_client_with_the_timeout(
    hass: HomeAssistant, config_entry, client
) -> None:
    """Setup's client gets timeout=60."""
    with patch(CLIENT_CLASS, return_value=client) as client_class:
        await _setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    assert client_class.call_args.kwargs["timeout"] == 60


async def test_the_user_step_builds_its_client_with_the_timeout(
    hass: HomeAssistant, client
) -> None:
    """The credential check when adding the integration gets timeout=60."""
    with patch(CLIENT_CLASS, return_value=client) as client_class:
        result = await hass.config_entries.flow.async_init(
            const.DOMAIN, context={"source": "user"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_USERNAME: "fake", CONF_PASSWORD: "user"}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # The first client is the flow's own credential check; creating the entry
    # then sets it up with another.
    assert client_class.call_args_list[0].kwargs["timeout"] == 60
    assert all(c.kwargs["timeout"] == 60 for c in client_class.call_args_list)


async def test_the_reauth_step_builds_its_client_with_the_timeout(
    hass: HomeAssistant, config_entry, client
) -> None:
    """The credential check when re-authenticating gets timeout=60."""
    config_entry.add_to_hass(hass)
    with patch(CLIENT_CLASS, return_value=client) as client_class:
        result = await config_entry.start_reauth_flow(hass)
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_USERNAME: "fake", CONF_PASSWORD: "user"}
        )
    # The first client is the flow's own credential check (the entry isn't
    # set up before it); the reload that follows builds another.
    assert client_class.call_args_list[0].kwargs["timeout"] == 60
    assert all(c.kwargs["timeout"] == 60 for c in client_class.call_args_list)


async def _blocked_poll(hass, config_entry, device, interval, caplog):
    """Set up with this poll interval, then hold the next refresh pending.

    Returns the time the poll began and the event that releases the refresh.
    The harness schedules the next poll one interval after the real time the
    poll began, so "N seconds into the poll" is start + N.
    """
    with patch.object(climate, "SCAN_INTERVAL", dt.timedelta(seconds=interval)):
        await _setup(hass, config_entry)
    release = asyncio.Event()
    started = asyncio.Event()

    async def refresh():
        started.set()
        await release.wait()
        device.current_temperature = 23

    device.refresh.side_effect = refresh
    device.refresh.reset_mock()
    caplog.clear()
    start = utcnow()
    async_fire_time_changed(hass, start + dt.timedelta(seconds=interval))
    await asyncio.wait_for(started.wait(), 5)
    return start, release


async def test_a_61_second_poll_runs_late_with_a_60_second_interval(
    hass: HomeAssistant, config_entry, device, caplog
) -> None:
    """Negative control: a 60 s interval logs a late update for a 61 s refresh."""
    caplog.set_level(logging.WARNING)
    start, release = await _blocked_poll(hass, config_entry, device, 60, caplog)
    # 61 s into the poll the refresh is still running, and the 60 s interval
    # has already called the next poll.
    async_fire_time_changed(hass, start + dt.timedelta(seconds=61))
    await hass.async_block_till_done()
    assert LATE in caplog.text
    assert device.refresh.await_count == 1  # the second poll was skipped
    release.set()
    await hass.async_block_till_done()


async def test_a_61_second_poll_fits_a_90_second_interval(
    hass: HomeAssistant, config_entry, device, caplog
) -> None:
    """The 90 s interval: no late update, and the new state is published."""
    caplog.set_level(logging.WARNING)
    start, release = await _blocked_poll(hass, config_entry, device, 90, caplog)
    # 61 s into the poll the refresh is still running; the next poll isn't due.
    async_fire_time_changed(hass, start + dt.timedelta(seconds=61))
    await hass.async_block_till_done()
    assert LATE not in caplog.text
    assert device.refresh.await_count == 1
    release.set()  # the refresh finishes at 61 s, before the next poll
    await hass.async_block_till_done()
    entity_id = next(iter(hass.states.async_entity_ids("climate")))
    assert hass.states.get(entity_id).attributes["current_temperature"] == 23
    async_fire_time_changed(hass, start + dt.timedelta(seconds=91))
    await hass.async_block_till_done()
    assert LATE not in caplog.text
    assert device.refresh.await_count == 2


async def test_a_relogin_update_can_still_run_late(
    hass: HomeAssistant, config_entry, client, device, caplog
) -> None:
    """The documented limit: a 401, a 50 s login and a 50 s refresh pass 90 s.

    The first refresh's CheckDataSession answers 401 at once; the login's
    POST takes 50 s (its GET answers at once); the second refresh's
    CheckDataSession takes 50 s. Every request uses the one client.
    """
    caplog.set_level(logging.WARNING)
    await _setup(hass, config_entry)
    login_done = asyncio.Event()
    in_second_refresh = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def refresh():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise aiosomecomfort.UnauthorizedError("401")
        if calls == 2:
            in_second_refresh.set()
            await release.wait()  # still running at the next poll

    async def login():
        login_done.set()

    device.refresh.side_effect = refresh
    client.login.side_effect = login
    start = utcnow()
    async_fire_time_changed(hass, start + climate.SCAN_INTERVAL)
    await asyncio.wait_for(in_second_refresh.wait(), 5)
    # 90 s after the poll began: 50 s of login plus 40 s of the second refresh.
    async_fire_time_changed(hass, start + 2 * climate.SCAN_INTERVAL)
    await hass.async_block_till_done()
    assert login_done.is_set()
    assert LATE in caplog.text
    # Once the update finishes, polling resumes as normal.
    release.set()
    await hass.async_block_till_done()
    async_fire_time_changed(hass, start + 3 * climate.SCAN_INTERVAL)
    await hass.async_block_till_done()
    assert calls == 3


@pytest.mark.parametrize(
    ("refreshes", "login", "has_live_data", "expected"),
    [
        ([None], None, True, "climate update: live, relogin no, "),
        ([None], None, False, "climate update: no live data, relogin no, "),
        ([TimeoutError()], None, True, "climate update: TimeoutError, relogin no, "),
        (
            [aiosomecomfort.UnexpectedResponse("SECRET-MESSAGE")],
            None,
            True,
            "climate update: unexpected reply, relogin no, ",
        ),
        (
            [aiosomecomfort.UnauthorizedError("x")],
            TimeoutError(),
            True,
            "climate update: TimeoutError, relogin yes, ",
        ),
        (
            [aiosomecomfort.UnauthorizedError("x"), TimeoutError()],
            None,
            True,
            "climate update: TimeoutError, relogin yes, ",
        ),
        (
            [aiosomecomfort.UnauthorizedError("x"), None],
            None,
            True,
            "climate update: live, relogin yes, ",
        ),
        (
            [
                aiosomecomfort.UnauthorizedError("x"),
                aiosomecomfort.UnexpectedResponse("SECRET-MESSAGE"),
            ],
            None,
            True,
            "climate update: UnexpectedResponse, relogin yes, ",
        ),
    ],
    ids=[
        "live",
        "no live data",
        "timeout",
        "unexpected reply",
        "relogin login times out",
        "relogin refresh fails",
        "relogin recovers",
        "relogin unexpected reply propagates",
    ],
)
async def test_each_update_logs_one_timing_line(
    hass: HomeAssistant,
    config_entry,
    client,
    device,
    caplog,
    refreshes,
    login,
    has_live_data,
    expected,
) -> None:
    """Exactly one privacy-safe line per update, with the right outcome."""
    await _setup(hass, config_entry)
    caplog.set_level(logging.DEBUG, logger=TIMING_LOGGER)
    caplog.clear()
    device.refresh.side_effect = refreshes
    device.has_live_data = has_live_data
    client.login.side_effect = login
    async_fire_time_changed(hass, utcnow() + climate.SCAN_INTERVAL)
    await hass.async_block_till_done()
    lines = _timing_lines(caplog)
    assert len(lines) == 1, lines
    assert lines[0].startswith(expected), lines[0]
    assert analyze_timing.UPDATE.match(lines[0]), lines[0]


async def test_the_timing_line_reports_the_measured_time(
    hass: HomeAssistant, config_entry, device, caplog
) -> None:
    """The elapsed time is the update's own, from the monotonic clock."""
    await _setup(hass, config_entry)
    caplog.set_level(logging.DEBUG, logger=TIMING_LOGGER)
    caplog.clear()
    clock = iter([1000.0, 1042.3])
    with patch.object(climate, "_monotonic", lambda: next(clock)):
        async_fire_time_changed(hass, utcnow() + climate.SCAN_INTERVAL)
        await hass.async_block_till_done()
    (line,) = _timing_lines(caplog)
    assert line == "climate update: live, relogin no, 42.3 s"


async def test_an_unexpected_reply_in_a_relogin_still_propagates(
    hass: HomeAssistant, config_entry, client, device, caplog
) -> None:
    """The re-login's UnexpectedResponse isn't caught there, as before."""
    await _setup(hass, config_entry)
    caplog.set_level(logging.DEBUG)
    caplog.clear()
    device.refresh.side_effect = [
        aiosomecomfort.UnauthorizedError("x"),
        aiosomecomfort.UnexpectedResponse("x"),
    ]
    async_fire_time_changed(hass, utcnow() + climate.SCAN_INTERVAL)
    await hass.async_block_till_done()
    # Home Assistant logs the update's exception, as it did before build D.
    assert any(
        r.exc_info and r.exc_info[0] is aiosomecomfort.UnexpectedResponse
        for r in caplog.records
    )

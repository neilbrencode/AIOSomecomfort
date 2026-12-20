"""Tests for build D.1: the timing lines kept in their own file.

Run inside Home Assistant core's tests/components/honeywell at tag 2026.12.2,
with the override's files copied over the built-in ones; see
selfhost/run-ha-tests.sh. Uses core's fixtures (a mocked AIOSomeComfort).
"""

import asyncio
import datetime as dt
import logging
import logging.handlers
import pathlib
import sys
import threading
from typing import Self
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import async_fire_time_changed

from homeassistant.components import honeywell as integration
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_CLOSE
from homeassistant.core import HomeAssistant
from homeassistant.util.dt import utcnow

# The analyzer's own line grammar, so the file and the analysis can't drift
# apart (/selfhost is mounted by run-ha-tests.sh).
sys.path.insert(0, "/selfhost/analysis")
import analyze_timing  # noqa: E402

# Written out, not taken from the code under test, so a wrong name there
# fails here. In this harness the integration is homeassistant.components.
LIBRARY = "somecomfort.timing"
COMPONENT = "homeassistant.components.honeywell.timing"
CLIMATE = "homeassistant.components.climate"
LATE = "Updating %s %s took longer than the scheduled update interval %s"
REQUEST = "GET /portal/Device/CheckDataSession/{id} -> 200 application/json, 0.5 s"
UPDATE = "climate update: live, relogin no, 0.5 s"
SENTINEL = "SENTINEL-ASPXAUTH-COOKIE"
WAIT = 5.0  # seconds; a deadline for the listener thread, never a sleep


@pytest.fixture(autouse=True)
def timing_dir(hass: HomeAssistant, tmp_path: pathlib.Path) -> pathlib.Path:
    """Each test's own config folder, and the loggers at debug, put back after."""
    hass.config.config_dir = str(tmp_path)
    names = (LIBRARY, COMPONENT, CLIMATE, "somecomfort", f"{LIBRARY}.x")
    levels = {name: logging.getLogger(name).level for name in names}
    for name in names:
        logging.getLogger(name).setLevel(logging.DEBUG)
    yield tmp_path
    for name, level in levels.items():
        logging.getLogger(name).setLevel(level)


def _ours(name: str) -> list[logging.Handler]:
    """The timing file's queue handlers on a logger."""
    return [
        h
        for h in logging.getLogger(name).handlers
        if isinstance(h, logging.handlers.QueueHandler)
        and integration._timing_record in h.filters
    ]


def _text(folder: pathlib.Path) -> str:
    """Every timing file's text, oldest rotated copy first."""
    files = sorted(
        folder.glob(f"{integration.TIMING_FILE}*"),
        key=lambda p: -int(p.suffix[1:]) if p.suffix[1:].isdigit() else 0,
    )
    return "".join(p.read_text(encoding="utf-8") for p in files)


async def _start(hass: HomeAssistant) -> integration._TimingFile:
    await integration._async_start_timing_file(hass)
    return hass.data[integration.TIMING_FILE_KEY]


async def _close(hass: HomeAssistant) -> None:
    """Home Assistant's close event, as at shutdown."""
    hass.bus.async_fire(EVENT_HOMEASSISTANT_CLOSE)
    await hass.async_block_till_done()


class _Writes:
    """Counts the file's writes (the start marker is the first), by thread.

    Patches the handler class before the file starts, so no write is missed;
    a test waits on the count instead of sleeping.
    """

    def __init__(self) -> None:
        self.count = 0
        self.threads: set[int] = set()
        self._done = threading.Condition()
        real = integration._TimingFileHandler.emit

        def emit(handler, record):
            real(handler, record)
            with self._done:
                self.count += 1
                self.threads.add(threading.get_ident())
                self._done.notify_all()

        self._patch = patch.object(integration._TimingFileHandler, "emit", emit)

    def __enter__(self) -> Self:
        self._patch.start()
        return self

    def __exit__(self, *exc) -> None:
        self._patch.stop()

    def wait(self, count: int) -> None:
        with self._done:
            assert self._done.wait_for(lambda: self.count >= count, WAIT), self.count


async def test_setup_writes_both_timing_streams_in_home_assistant_format(
    hass: HomeAssistant, config_entry, timing_dir
) -> None:
    """Setup starts the file; the analyzer reads and matches its lines."""
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert config_entry.state is ConfigEntryState.LOADED
    assert integration.TIMING_FILE_KEY in hass.data
    logging.getLogger(LIBRARY).debug(REQUEST)
    logging.getLogger(COMPONENT).debug(UPDATE)
    await _close(hass)

    lines = _text(timing_dir).splitlines()
    assert lines[0].endswith(f"[{COMPONENT}] timing file: started")
    assert lines[-1].endswith(f"[{COMPONENT}] timing file: stopped")
    for line in lines:
        stamp = analyze_timing.LINE.match(line).group(1)
        assert stamp[-6] in "+-" and stamp[-3] == ":", line  # the zone offset
    report = analyze_timing.parse(lines)
    assert len(report.requests) == 1
    assert len(report.updates) == 1
    assert report.updates[0].request is report.requests[0]
    assert [kind for _, kind in report.markers] == ["started", "stopped"]


async def test_only_this_platforms_late_warning_is_kept(
    hass: HomeAssistant, timing_dir
) -> None:
    """The honeywell climate warning lands; any other climate record doesn't."""
    await _start(hass)
    climate = logging.getLogger(CLIMATE)
    interval = dt.timedelta(seconds=90)
    climate.warning(LATE, "honeywell", "climate", interval)
    climate.warning(LATE, "other", "climate", interval)
    climate.warning(LATE, "honeywell", "sensor", interval)
    climate.warning("Something else about %s", "honeywell")
    await _close(hass)

    text = _text(timing_dir)
    assert text.count("took longer than the scheduled update interval") == 1
    assert analyze_timing.LATE in text
    assert "other climate" not in text
    assert "honeywell sensor" not in text
    assert "Something else" not in text


async def test_home_assistants_own_late_warning_lands(
    hass: HomeAssistant, config_entry, device, timing_dir
) -> None:
    """A poll still running when the next is due: Home Assistant's real warning."""
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    release = asyncio.Event()
    started = asyncio.Event()

    async def refresh():
        started.set()
        await release.wait()

    device.refresh.side_effect = refresh
    start = utcnow()
    async_fire_time_changed(hass, start + dt.timedelta(seconds=90))
    await asyncio.wait_for(started.wait(), 5)
    async_fire_time_changed(hass, start + dt.timedelta(seconds=181))
    await hass.async_block_till_done()
    release.set()
    await hass.async_block_till_done()
    await _close(hass)

    text = _text(timing_dir)
    assert (
        "[homeassistant.components.climate] Updating honeywell climate took longer"
        " than the scheduled update interval 0:01:30"
    ) in text
    assert analyze_timing.parse(text.splitlines()).late == 1


async def test_a_partial_last_line_keeps_the_start_marker_on_its_own(
    hass: HomeAssistant, timing_dir
) -> None:
    """After a crash mid-write, the next run's start marker is still found."""
    partial = (
        "2026-12-19 16:26:47.534-08:00 DEBUG (MainThread) [somecomfort.timing] GET"
    )
    (timing_dir / integration.TIMING_FILE).write_text(partial, encoding="utf-8")
    await _start(hass)
    await _close(hass)

    lines = _text(timing_dir).splitlines()
    assert lines[0] == partial
    assert lines[1].endswith(f"[{COMPONENT}] timing file: started")
    report = analyze_timing.parse(lines)
    assert [kind for _, kind in report.markers] == ["started", "stopped"]


@pytest.mark.parametrize(
    "args",
    [(), None, ("honeywell",), ("honeywell", "climate", "0:01:30"), {"a": 1}],
)
def test_an_odd_late_warning_shape_is_dropped(args) -> None:
    """The filter refuses, and doesn't raise on, any other argument shape."""
    record = logging.LogRecord(CLIMATE, logging.WARNING, __file__, 0, LATE, None, None)
    record.args = args
    assert integration._timing_record(record) is False


async def test_nothing_else_reaches_the_file(hass: HomeAssistant, timing_dir) -> None:
    """Library debug, descendants, exceptions and stacks never land."""
    await _start(hass)
    logging.getLogger("somecomfort").debug("cookie %s", SENTINEL)
    logging.getLogger(f"{LIBRARY}.x").debug("child %s", SENTINEL)
    try:
        raise ValueError(SENTINEL)
    except ValueError:
        logging.getLogger(LIBRARY).debug("with exc_info", exc_info=True)
    logging.getLogger(COMPONENT).debug("with a stack %s", SENTINEL, stack_info=True)
    record = logging.LogRecord(COMPONENT, logging.DEBUG, __file__, 0, "x", None, None)
    record.exc_text = SENTINEL
    logging.getLogger(COMPONENT).handle(record)
    # A positive record, so a writer that wrote nothing can't pass.
    logging.getLogger(LIBRARY).debug(REQUEST)
    await _close(hass)

    text = _text(timing_dir)
    assert REQUEST in text
    assert SENTINEL not in text
    assert "with exc_info" not in text
    assert "with a stack" not in text


async def test_a_restart_appends(hass: HomeAssistant, timing_dir) -> None:
    """A second run keeps the first run's lines: two starts and two stops."""
    await _start(hass)
    logging.getLogger(LIBRARY).debug("first run")
    await integration._async_stop_timing_file(hass)
    await _start(hass)
    logging.getLogger(LIBRARY).debug("second run")
    await _close(hass)

    markers = [
        line.rsplit("] ", 1)[1]
        for line in _text(timing_dir).splitlines()
        if "timing file:" in line or " run" in line
    ]
    assert markers == [
        "timing file: started",
        "first run",
        "timing file: stopped",
        "timing file: started",
        "second run",
        "timing file: stopped",
    ]


async def test_close_detaches_stops_the_thread_and_closes_the_file(
    hass: HomeAssistant, timing_dir
) -> None:
    """After Home Assistant's close event nothing of the timing file is left."""
    timing = await _start(hass)
    assert all(_ours(name) for name in (LIBRARY, COMPONENT, CLIMATE))
    await _close(hass)

    assert integration.TIMING_FILE_KEY not in hass.data
    assert not any(_ours(name) for name in (LIBRARY, COMPONENT, CLIMATE))
    assert timing.listener._thread is None
    assert timing.handler.stream is None
    # A record after close goes nowhere near the file.
    logging.getLogger(LIBRARY).debug("after close")
    assert "after close" not in _text(timing_dir)


async def test_starting_twice_attaches_once(hass: HomeAssistant, timing_dir) -> None:
    """The start helper is once per Home Assistant run."""
    first = await _start(hass)
    second = await _start(hass)
    assert second is first
    for name in (LIBRARY, COMPONENT, CLIMATE):
        assert _ours(name) == [first.queue_handler]
    logging.getLogger(LIBRARY).debug(REQUEST)
    await _close(hass)
    assert _text(timing_dir).count(REQUEST) == 1


async def test_the_event_loop_never_writes_the_file(
    hass: HomeAssistant, timing_dir
) -> None:
    """Every write happens on the listener thread."""
    loop_thread = threading.get_ident()
    with _Writes() as writes:
        await _start(hass)
        logging.getLogger(LIBRARY).debug(REQUEST)
        await _close(hass)
    assert writes.count == 3  # start marker, the request, stop marker
    assert loop_thread not in writes.threads


async def test_rotation_keeps_every_record_and_the_last_one_once(
    hass: HomeAssistant, timing_dir
) -> None:
    """Records span a rollover; the record just before close is written once."""
    with patch.object(integration, "TIMING_FILE_MAX_BYTES", 1000):
        await _start(hass)
    for i in range(20):
        logging.getLogger(LIBRARY).debug("record %02d", i)
    logging.getLogger(LIBRARY).debug("final record")
    await _close(hass)

    assert len(list(timing_dir.glob(f"{integration.TIMING_FILE}*"))) > 1
    text = _text(timing_dir)
    assert [f"record {i:02d}" in text for i in range(20)] == [True] * 20
    assert text.count("final record") == 1
    assert text.splitlines()[-1].endswith("timing file: stopped")


async def test_rotation_keeps_five_copies_and_drops_the_oldest(
    hass: HomeAssistant, timing_dir
) -> None:
    """Past five rollovers the oldest copy goes; the newest records stay."""
    with patch.object(integration, "TIMING_FILE_MAX_BYTES", 400):
        await _start(hass)
    for i in range(80):
        logging.getLogger(LIBRARY).debug("record %02d", i)
    await _close(hass)

    names = sorted(p.name for p in timing_dir.glob(f"{integration.TIMING_FILE}*"))
    base = integration.TIMING_FILE
    assert names == sorted([base] + [f"{base}.{n}" for n in range(1, 6)])
    text = _text(timing_dir)
    assert "record 00" not in text  # evicted
    assert "record 79" in text
    assert text.splitlines()[-1].endswith("timing file: stopped")


async def test_a_listener_that_cant_start_is_skipped(
    hass: HomeAssistant, config_entry, timing_dir, caplog
) -> None:
    """No thread to write with: one warning, the file closed, setup goes on."""
    closed = []
    real_close = integration._TimingFileHandler.close

    def close(handler):
        closed.append(handler)
        real_close(handler)

    with (
        patch.object(
            logging.handlers.QueueListener,
            "start",
            side_effect=RuntimeError("can't start new thread"),
        ),
        patch.object(integration._TimingFileHandler, "close", close),
    ):
        config_entry.add_to_hass(hass)
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert config_entry.state is ConfigEntryState.LOADED
    assert integration.TIMING_FILE_KEY not in hass.data
    assert not any(_ours(name) for name in (LIBRARY, COMPONENT, CLIMATE))
    assert len(closed) == 1 and closed[0].stream is None
    assert any(
        "Couldn't start the Honeywell timing file" in r.getMessage()
        for r in caplog.records
    )


class _FailingStream:
    """The file's stream, with write failing while `fail` is set."""

    def __init__(self, stream) -> None:
        self._stream = stream
        self.fail = False

    def write(self, text):
        if self.fail:
            raise OSError(28, "No space left on device")
        return self._stream.write(text)

    def flush(self):
        if self.fail:
            raise OSError(28, "No space left on device")
        return self._stream.flush()

    def close(self):
        self._stream.close()
        if self.fail:
            raise OSError(28, "No space left on device")

    def __getattr__(self, name):
        return getattr(self._stream, name)


def _warnings(caplog) -> int:
    return sum(
        1
        for r in caplog.records
        if r.name == "homeassistant.components.honeywell"
        and "Couldn't write the Honeywell timing file" in r.getMessage()
    )


async def test_a_failing_write_warns_once_until_a_write_succeeds(
    hass: HomeAssistant, timing_dir, caplog
) -> None:
    """Two failures, one warning; a good write; then a new failure warns again."""
    log = logging.getLogger(LIBRARY)
    with _Writes() as writes:
        timing = await _start(hass)
        writes.wait(1)  # the start marker
        stream = _FailingStream(timing.handler.stream)
        timing.handler.stream = stream

        stream.fail = True
        log.debug("lost one")
        log.debug("lost two")
        writes.wait(3)
        assert _warnings(caplog) == 1
        stream.fail = False
        log.debug("kept three")
        writes.wait(4)
        stream.fail = True
        log.debug("lost four")
        writes.wait(5)
        assert _warnings(caplog) == 2
        stream.fail = False
        log.debug("kept five")
        writes.wait(6)
        assert timing.listener._thread.is_alive()
        await _close(hass)

    text = _text(timing_dir)
    assert "kept three" in text and "kept five" in text
    assert "lost" not in text
    # The warning never carries the record it couldn't write.
    for record in caplog.records:
        if record.name == "homeassistant.components.honeywell":
            assert "lost one" not in record.getMessage()
            assert "lost four" not in record.getMessage()


async def test_a_disk_still_full_at_shutdown_doesnt_break_it(
    hass: HomeAssistant, timing_dir, caplog
) -> None:
    """A close that fails warns, and the shutdown still detaches everything."""
    with _Writes() as writes:
        timing = await _start(hass)
        writes.wait(1)  # the start marker
        stream = _FailingStream(timing.handler.stream)
        timing.handler.stream = stream
        stream.fail = True
        logging.getLogger(LIBRARY).debug("lost")
        await _close(hass)

    assert integration.TIMING_FILE_KEY not in hass.data
    assert not any(_ours(name) for name in (LIBRARY, COMPONENT, CLIMATE))
    assert timing.listener._thread is None
    closing = [
        r
        for r in caplog.records
        if "Couldn't close the Honeywell timing file" in r.getMessage()
    ]
    assert len(closing) == 1
    assert closing[0].levelno == logging.WARNING


async def test_a_failing_rollover_warns_once_and_recovers(
    hass: HomeAssistant, timing_dir, caplog
) -> None:
    """A rollover that raises is reported like a failed write."""
    log = logging.getLogger(LIBRARY)
    with _Writes() as writes:
        timing = await _start(hass)
        writes.wait(1)  # the start marker
        with (
            patch.object(timing.handler, "shouldRollover", return_value=True),
            patch.object(
                timing.handler, "doRollover", side_effect=OSError(13, "denied")
            ),
        ):
            log.debug("lost one")
            log.debug("lost two")
            writes.wait(3)
        assert _warnings(caplog) == 1
        log.debug("kept three")
        writes.wait(4)
        await _close(hass)
    text = _text(timing_dir)
    assert "kept three" in text
    assert "lost" not in text


async def test_a_newline_that_cant_be_written_closes_the_file(
    hass: HomeAssistant, timing_dir, caplog
) -> None:
    """A full disk on the newline repair: the file is closed and skipped."""
    (timing_dir / integration.TIMING_FILE).write_text("partial", encoding="utf-8")
    closed = []
    real_close = integration._TimingFileHandler.close

    def close(handler):
        closed.append(handler)
        real_close(handler)

    real_open = integration._TimingFileHandler._open

    def failing_open(handler):
        stream = _FailingStream(real_open(handler))
        stream.fail = True
        return stream

    with (
        patch.object(integration._TimingFileHandler, "close", close),
        patch.object(integration._TimingFileHandler, "_open", failing_open),
    ):
        await integration._async_start_timing_file(hass)
    assert integration.TIMING_FILE_KEY not in hass.data
    assert len(closed) == 1
    assert closed[0].stream is None
    assert any(
        "Couldn't open the Honeywell timing file" in r.getMessage()
        for r in caplog.records
    )


async def test_a_file_that_cant_be_opened_is_skipped(
    hass: HomeAssistant, config_entry, timing_dir, caplog
) -> None:
    """A directory where the file should be: one warning, nothing attached."""
    (timing_dir / integration.TIMING_FILE).mkdir()
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert config_entry.state is ConfigEntryState.LOADED
    assert integration.TIMING_FILE_KEY not in hass.data
    assert not any(_ours(name) for name in (LIBRARY, COMPONENT, CLIMATE))
    opened = [
        r
        for r in caplog.records
        if "Couldn't open the Honeywell timing file" in r.getMessage()
    ]
    assert len(opened) == 1
    assert opened[0].levelno == logging.WARNING
